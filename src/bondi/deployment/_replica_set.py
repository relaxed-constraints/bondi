"""Initialise a local single-member replica set and check primary readiness."""

import time

import pymongo
from pymongo.errors import AutoReconnect, OperationFailure, PyMongoError


def _primary(client: pymongo.MongoClient, name: str) -> bool:
    hello = client.admin.command("hello")
    return hello.get("setName") == name and hello.get("isWritablePrimary") is True


def ready(port: int, name: str) -> bool:
    """Observe readiness without initiating or reconfiguring the server."""
    try:
        with (
            pymongo.timeout(2),
            pymongo.MongoClient("127.0.0.1", port, directConnection=True) as client,
        ):
            return _primary(client, name)
    except PyMongoError:
        return False


def initialize(port: int, name: str, *, deadline: float) -> None:
    """Only initiate an unconfigured server. Retain the saved member on restart."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise RuntimeError(f"Startup timed out before initializing replica set {name!r}")
    try:
        # Bootstrap directly, before the server can advertise a replica set name.
        with (
            pymongo.timeout(remaining),
            pymongo.MongoClient("127.0.0.1", port, directConnection=True) as client,
        ):
            try:
                status = client.admin.command("replSetGetStatus")
            except OperationFailure as exc:
                if exc.code != 94:  # NotYetInitialized
                    raise
                config = {"_id": name, "members": [{"_id": 0, "host": "localhost:27017"}]}
                client.admin.command("replSetInitiate", config)
            else:
                if status.get("set") != name:
                    raise RuntimeError(
                        f"Expected replica set {name!r}, found {status.get('set')!r}"
                    )

            while time.monotonic() < deadline:
                try:
                    if _primary(client, name):
                        return
                except AutoReconnect:
                    # Election can briefly interrupt the bootstrap connection.
                    pass
                time.sleep(min(0.1, max(0, deadline - time.monotonic())))
    except PyMongoError as exc:
        raise RuntimeError(f"Could not start MongoDB replica set {name!r}: {exc}") from exc
    raise RuntimeError(f"Timed out waiting for a writable primary in replica set {name!r}")
