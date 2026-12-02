"""Opt-in real-server checks using only a uniquely named disposable database.

Set BONDI_LIVE=1; the shared fixture owns its BONDI deployment.
"""

import asyncio
from uuid import uuid4

import pytest
from pymongo import AsyncMongoClient
from pymongo.errors import WriteError

from bondi.mongodb import (
    AsyncMongoExecutor,
    MongoAggregateQuery,
    MongoCollectionRef,
    MongoFindQuery,
    summarize,
)
from bondi.workload import Workload, WorkloadEntry

pytestmark = pytest.mark.live


def test_executor_against_mongodb(live_mongodb):
    uri = live_mongodb.uri

    async def scenario():
        client = AsyncMongoClient(uri, serverSelectionTimeoutMS=3000)
        database = f"bondi_test_{uuid4().hex}"
        try:
            collection = client[database]["items"]
            await collection.insert_many([{"x": i} for i in range(25)])
            target = MongoCollectionRef(database, "items")
            executor = AsyncMongoExecutor(
                client, concurrency=2, timeout_seconds=10, continue_on_error=True
            )
            find = MongoFindQuery(
                target, {"x": {"$gte": 5}}, {"x": 1, "_id": 0}, (("x", -1),), 2, 5
            )
            result = await executor.run(find, collect_results=True, query_kwargs={"batch_size": 2})
            assert result.documents == [{"x": i} for i in range(22, 17, -1)]
            assert result.row_count == 5
            aggregate = MongoAggregateQuery(target, [{"$match": {"x": {"$gte": 5}}}])
            result = await executor.run(aggregate, query_kwargs={"batchSize": 2})
            assert result.row_count == 20 and result.documents is None
            work = Workload([WorkloadEntry(find), WorkloadEntry(aggregate)])
            results = await executor.run_workload(work)
            assert [r.row_count for r in results] == [5, 20]
            explains = await executor.profile_workload(
                work, verbosity="executionStats", command_kwargs={"maxTimeMS": 5000}
            )
            assert all(r.status == "success" and r.raw["ok"] == 1 for r in explains)
            assert [summarize(r.raw).rows_returned for r in explains] == [5, 20]
            plans = await executor.explain_workload(work)
            assert all("executionStats" not in r.raw for r in plans)
            assert all(summarize(r.raw).rows_returned is None for r in plans)
            bad = MongoFindQuery(target, {"$invalidOperator": 1})
            results = await executor.run_workload(
                Workload([WorkloadEntry(bad), WorkloadEntry(find)])
            )
            assert results[0].status == "error"
            assert results[1].row_count == 5
            await executor.close()
            await client.admin.command("ping")  # Borrowed client remains usable.
        finally:
            await client.drop_database(database)
            await client.close()

    asyncio.run(scenario())


def test_command_workload_against_mongodb(live_mongodb):
    from bondi.load import Sequential
    from bondi.mongodb import MongoCommandQuery, MongoExecutor

    database = f"bondi_test_{uuid4().hex}"

    def query(command):
        return MongoCommandQuery(database, command)

    insert = query({"insert": "items", "documents": [{"_id": 1, "x": "a"}, {"_id": 2, "x": "b"}]})
    commands = [
        query({"count": "items"}),
        query({"distinct": "items", "key": "x"}),
        query(
            {"update": "items", "updates": [{"q": {}, "u": {"$set": {"x": "z"}}, "multi": True}]}
        ),
        query({"findAndModify": "items", "query": {"_id": 1}, "remove": True}),
        query({"delete": "items", "deletes": [{"q": {}, "limit": 0}]}),
    ]
    work = Workload([WorkloadEntry(q) for q in commands])
    with MongoExecutor.from_connection(live_mongodb.connection) as executor:
        assert executor.run(insert).raw["n"] == 2
        for diagnose in (executor.explain_workload, executor.profile_workload):
            diagnostics = diagnose(work)
            assert all(r.error is None and "queryPlanner" in r.raw for r in diagnostics)
            assert all(r.documents is r.row_count is None for r in diagnostics)
            assert all(summarize(r.raw).rows_returned is None for r in diagnostics)
        count, distinct, update, removed, delete = executor.run_workload(work, collect_results=True)
        assert count.documents == [2]
        assert set(distinct.documents) == {"a", "b"}
        assert update.raw["nModified"] == 2
        assert removed.documents == [{"_id": 1, "x": "z"}]
        assert delete.raw["n"] == 1

        # The first document is committed before the second hits its duplicate key.
        duplicate = query({"insert": "items", "documents": [{"_id": 3}, {"_id": 3}]})
        with pytest.raises(WriteError) as failure:
            executor.run(duplicate)
        assert failure.value.details["n"] == 1
        assert failure.value.details["writeErrors"][0]["index"] == 1

        observations = executor.generate_load(
            Workload([WorkloadEntry(commands[0])]),
            selection=Sequential(),
            measurement_seconds=0.1,
            drain_timeout_seconds=5,
        )
        assert observations and all(o.result.raw["n"] == 1 for o in observations)
