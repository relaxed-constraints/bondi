"""Single-reply command persistence, result retention and diagnostic eligibility."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from bson import Int64, ObjectId
from bson.codec_options import CodecOptions
from pymongo import ReadPreference
from pymongo.errors import WriteConcernError, WriteError
from pymongo.read_concern import ReadConcern
from pymongo.write_concern import WriteConcern

from bondi.load import Sequential
from bondi.mongodb import AsyncMongoExecutor, MongoCollectionRef, MongoCommandQuery, MongoFindQuery
from bondi.workload import Workload, WorkloadEntry


def driver(reply, **executor_options):
    client = MagicMock()
    db = client["shop"]
    db.command = AsyncMock(return_value=reply)
    db.codec_options = CodecOptions(tz_aware=True)
    db.read_preference = ReadPreference.SECONDARY
    db.read_concern = ReadConcern("majority")
    db.write_concern = WriteConcern()
    return AsyncMongoExecutor(client, **executor_options), db


def test_command_workload_round_trip(tmp_path):
    doc = {"_id": ObjectId(), "x": Int64(2)}
    command = {"insert": "items", "documents": [doc]}
    query = MongoCommandQuery("shop", command)
    work = Workload(
        [
            WorkloadEntry(MongoFindQuery(MongoCollectionRef("shop", "items"), {})),
            WorkloadEntry(query, 42),
        ]
    )
    del doc["x"]
    path = tmp_path / "workload.jsonl"
    work.save(path)
    restored = Workload.load(path)
    assert restored == work
    actual = restored[1].query
    assert actual.fingerprint() == query.fingerprint()
    assert type(actual.command["documents"][0]["x"]) is Int64
    assert list(actual.command) == ["insert", "documents"]
    assert list(actual.command["documents"][0]) == ["_id", "x"]
    query.command["documents"].clear()
    with pytest.raises(ValueError, match="documents"):
        query.fingerprint()


@pytest.mark.parametrize(
    "command",
    [
        {},
        {"find": "items"},
        {"query": {}, "count": "items"},
        {"count": 1},
        {"count": ""},
        {"delete": "items", "deletes": []},
        {"count": "items", "$db": "other"},
        {"insert": "items", "documents": [{}], "writeConcern": {"w": 0}},
    ],
)
def test_invalid_command(command):
    with pytest.raises((TypeError, ValueError)):
        MongoCommandQuery("shop", command)


def test_reject_noncanonical_command():
    envelope = json.loads(MongoCommandQuery("shop", {"count": "items", "limit": 1}).to_json())
    envelope["command"]["limit"] = 1
    with pytest.raises(ValueError, match="Canonical"):
        MongoCommandQuery.from_json(json.dumps(envelope))


@pytest.mark.parametrize("collect", [True, False])
@pytest.mark.parametrize(
    ("command", "fields", "rows", "discard_raw"),
    [
        ({"count": "items"}, {"n": 0}, [0], False),
        ({"distinct": "items", "key": "x"}, {"values": [1, [2]]}, [1, [2]], True),
        ({"distinct": "items", "key": "x"}, {"values": []}, [], True),
        ({"insert": "items", "documents": [{}]}, {"n": 1}, [], False),
        (
            {"update": "items", "updates": [{"q": {}, "u": {"$inc": {"x": 1}}}]},
            {"n": 3, "nModified": 1},
            [],
            False,
        ),
        ({"delete": "items", "deletes": [{"q": {}, "limit": 0}]}, {"n": 3}, [], False),
        ({"findAndModify": "items", "remove": True}, {"value": {}}, [{}], True),
        ({"findAndModify": "items", "remove": True}, {"value": None}, [], True),
    ],
)
def test_result_retention(command, fields, rows, discard_raw, collect):
    reply = {"ok": 1, **fields, "operationTime": 23}
    executor, db = driver(reply)
    query = MongoCommandQuery("shop", command)
    result = asyncio.run(
        executor.run(query, collect_results=collect, query_kwargs={"comment": "r"})
    )
    expected = {**command, "comment": "r"}
    driver_options = {"codec_options": db.codec_options}
    if next(iter(command)) in ("count", "distinct"):
        expected["readConcern"] = {"level": "majority"}
        driver_options["read_preference"] = ReadPreference.SECONDARY
    db.command.assert_awaited_once_with(expected, **driver_options)
    assert query.command == command
    assert result.row_count == len(rows)
    assert result.documents == (rows if collect else None)
    assert result.raw == (None if discard_raw and not collect else reply)
    assert result.error is None and result.warnings == ()
    assert result.elapsed_ms >= 0 and result.health_check_elapsed_ms == 0


@pytest.mark.parametrize(
    ("error_fields", "exception"),
    [
        ({"writeErrors": [{"index": 1, "code": 11000, "errmsg": "duplicate key"}]}, WriteError),
        (
            {"writeConcernError": {"code": 64, "errmsg": "acknowledgement failed"}},
            WriteConcernError,
        ),
    ],
)
def test_partial_failure(error_fields, exception):
    reply = {"ok": 1, "n": 1, **error_fields}
    executor, _ = driver(reply)
    query = MongoCommandQuery("shop", {"insert": "items", "documents": [{}, {}]})
    with pytest.raises(exception) as caught:
        asyncio.run(executor.run(query))
    assert caught.value.details == reply
    first, second = asyncio.run(executor.run_workload(Workload([WorkloadEntry(query)] * 2)))
    assert isinstance(first.error, exception) and first.error.details == reply
    assert first.row_count is first.documents is first.raw is second is None


def test_write_concern_inheritance_and_override():
    executor, db = driver({"ok": 1, "n": 1})
    command = {"insert": "items", "documents": [{}]}
    query = MongoCommandQuery("shop", command)
    db.write_concern = WriteConcern(w="majority")
    asyncio.run(executor.run(query))
    db.command.assert_awaited_once_with(
        {**command, "writeConcern": {"w": "majority"}}, codec_options=db.codec_options
    )
    assert query.command == command
    db.write_concern = WriteConcern(w=0)
    with pytest.raises(ValueError, match="acknowledged"):
        asyncio.run(executor.run(query))
    explicit = MongoCommandQuery("shop", {**command, "writeConcern": {"w": 1}})
    asyncio.run(executor.run(explicit))
    assert db.command.call_args.args[0] == explicit.command


@pytest.mark.parametrize("method", ["explain_workload", "profile_workload"])
@pytest.mark.parametrize(
    "invalid",
    [
        {"insert": "items", "documents": [{}]},
        {"update": "items", "updates": [{"q": {}, "u": {}}] * 2},
        {"delete": "items", "deletes": [{"q": {}, "limit": 0}] * 2},
    ],
)
def test_diagnostic_workload_rejects_before_io(method, invalid):
    executor, db = driver({}, concurrency=3, continue_on_error=True, health_check_timeout_seconds=1)
    executor.ping = AsyncMock()
    queries = [MongoCommandQuery("shop", command) for command in ({"count": "items"}, invalid)]
    workload = Workload([WorkloadEntry(query) for query in queries])
    callback = AsyncMock()
    with pytest.raises(ValueError, match=f"entry 1: .*{next(iter(invalid))}"):
        asyncio.run(getattr(executor, method)(workload, on_result=callback))
    executor.ping.assert_not_awaited()
    db.command.assert_not_awaited()
    callback.assert_not_awaited()


def test_options_cannot_override_persisted_command():
    executor, db = driver({})
    query = MongoCommandQuery("shop", {"count": "items", "query": {"x": 1}})
    for method in (executor.run, executor.explain, executor.profile):
        with pytest.raises(ValueError, match="query_kwargs"):
            asyncio.run(method(query, query_kwargs={"query": {}}))
    db.command.assert_not_awaited()


def test_explicit_read_concern_takes_precedence():
    executor, db = driver({"n": 1})
    query = MongoCommandQuery("shop", {"count": "items", "readConcern": {"level": "local"}})
    asyncio.run(executor.run(query))
    assert db.command.await_args.args[0] == query.command


def test_generate_load_rejects_later_conflict_before_write():
    executor, db = driver({"ok": 1, "n": 1})
    workload = Workload(
        [
            WorkloadEntry(MongoCommandQuery("shop", {"insert": "items", "documents": [{}]})),
            WorkloadEntry(MongoCommandQuery("shop", {"count": "items", "comment": "saved"})),
        ]
    )
    with pytest.raises(ValueError, match="entry 1: .*comment"):
        asyncio.run(
            executor.generate_load(
                workload,
                selection=Sequential(),
                measurement_seconds=1,
                drain_timeout_seconds=1,
                query_kwargs={"comment": "trial"},
            )
        )
    db.command.assert_not_awaited()
