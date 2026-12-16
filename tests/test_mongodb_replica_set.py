"""Single-node replica set configuration and bootstrap without Docker."""

import json
import time
from unittest.mock import call, patch

import pytest
from pymongo.errors import AutoReconnect, OperationFailure

from bondi._cli import main
from bondi.deployment import _replica_set as rs
from bondi.deployment import deploy_mongodb, get_deployment


@pytest.fixture
def docker(tmp_path, monkeypatch):
    monkeypatch.setenv("BONDI_DEPLOYMENT_DIR", str(tmp_path))
    with (
        patch("bondi.deployment._deployment._check_port"),
        patch("bondi.deployment._deployment.subprocess.run") as run,
        patch.object(rs, "initialize"),
    ):
        run.return_value.stdout = '{"State":"running","Health":"healthy"}'
        yield run


@pytest.mark.parametrize("name", ["", "-bad", "x y", "rs&foo", "a/b", "$set", "a" * 65, 1, True])
def test_invalid_set_name_before_docker(docker, tmp_path, name):
    with pytest.raises(ValueError, match="replica_set"):
        deploy_mongodb(replica_set=name)
    docker.assert_not_called()
    assert not list(tmp_path.iterdir())


def test_reuse_and_conflict(docker, capsys):
    db = deploy_mongodb(port=27123, replica_set="rs_0-dev")
    assert get_deployment(db.name) == db
    assert (
        db.connection.uri == "mongodb://127.0.0.1:27123/?replicaSet=rs_0-dev&directConnection=true"
    )
    service = json.loads((db._path / "compose.json").read_text())["services"]["mongodb"]
    assert service["command"] == ["mongod", "--bind_ip_all", "--replSet", "rs_0-dev"]
    assert deploy_mongodb(port=27123) == db
    assert deploy_mongodb(port=27123, replica_set=db.replica_set) == db
    with patch.object(rs, "ready", return_value=False):
        assert db.status() == "starting"
    with patch.object(rs, "ready", return_value=True):
        assert main(["deployment", "status", db.name]) == 0
        assert "Saved replica set: rs_0-dev" in capsys.readouterr().out
    docker.reset_mock()
    with pytest.raises(ValueError, match="replica_set"):
        deploy_mongodb(port=27123, replica_set="other")
    docker.assert_not_called()


def test_legacy_standalone_is_preserved(docker):
    db = deploy_mongodb()
    metadata = db._path / "deployment.json"
    config = json.loads(metadata.read_text())
    config.pop("replica_set", None)
    metadata.write_text(json.dumps(config))
    assert deploy_mongodb().replica_set is None
    assert db.uri == "mongodb://127.0.0.1:27017/"
    docker.reset_mock()
    with pytest.raises(ValueError, match="replica_set"):
        deploy_mongodb(replica_set="rs0")
    docker.assert_not_called()


@pytest.fixture
def command():
    with patch.object(rs.pymongo, "MongoClient") as client:
        yield client.return_value.__enter__.return_value.admin.command


def test_initialize_waits_for_primary(command):
    command.side_effect = [
        OperationFailure("unconfigured", code=94),
        {"ok": 1},
        AutoReconnect("election"),
        {"setName": "rs0", "isWritablePrimary": False},
        {"setName": "rs0", "isWritablePrimary": True},
    ]
    rs.initialize(27123, "rs0", deadline=time.monotonic() + 5)
    assert command.call_args_list == [
        call("replSetGetStatus"),
        call("replSetInitiate", {"_id": "rs0", "members": [{"_id": 0, "host": "localhost:27017"}]}),
        call("hello"),
        call("hello"),
        call("hello"),
    ]


def test_restart_and_status_never_reconfigure(command):
    primary = {"setName": "rs0", "isWritablePrimary": True}
    command.side_effect = [{"set": "rs0"}, primary, primary, AutoReconnect("unavailable")]
    rs.initialize(27123, "rs0", deadline=time.monotonic() + 5)
    assert not rs.ready(27123, "other")
    assert not rs.ready(27123, "rs0")
    assert command.call_args_list == [
        call("replSetGetStatus"),
        call("hello"),
        call("hello"),
        call("hello"),
    ]


@pytest.mark.parametrize("response", [{"set": "other"}, OperationFailure("denied", code=13)])
def test_unexpected_configuration_is_not_overwritten(command, response):
    command.side_effect = [response]
    with pytest.raises(RuntimeError):
        rs.initialize(27123, "rs0", deadline=time.monotonic() + 5)
    command.assert_called_once_with("replSetGetStatus")


def test_timeout_includes_compose_startup(command):
    with pytest.raises(RuntimeError, match="timed out"):
        rs.initialize(27123, "rs0", deadline=time.monotonic() - 1)
    command.assert_not_called()
