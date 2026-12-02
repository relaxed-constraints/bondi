"""Replayable, single-reply MongoDB CRUD commands."""

import hashlib
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, ClassVar, Self

from bondi.mongodb._serialization import _check_canonical_payload, _dump_envelope, _load_envelope
from bondi.mongodb.collection import MongoCollectionRef

_COMMAND_NAMES = {"count", "distinct", "insert", "update", "delete", "findAndModify"}
_BATCH_FIELDS = {"insert": "documents", "update": "updates", "delete": "deletes"}


@dataclass
class MongoCommandQuery:
    """Describe one native MongoDB command for execution or workload persistence.

    During replay, all commands use the database's BSON codec options. Count and
    distinct use its read preference and inherit its read concern when omitted.

    Args:
        database: Logical database name.
        command: Ordered BSON document beginning with the command name and target collection.
            Supports count, distinct, insert, update, delete and findAndModify. The constructor
            deep-copies the document. Subsequent edits are validated at BONDI checkpoints.

    Examples:
        >>> query = MongoCommandQuery("shop", {"distinct": "items", "key": "sku"})
        >>> MongoCommandQuery.from_json(query.to_json()) == query
        True
    """

    backend: ClassVar[str] = "mongodb"
    database: str
    command: dict[str, Any]

    def __post_init__(self) -> None:
        self.validate()
        self.command = deepcopy(self.command)

    def validate(self) -> None:
        """Check the target, command name, batch structure and acknowledged-write policy.

        MongoDB validates individual statements, operators and server-specific options.
        """
        if not isinstance(self.command, dict):
            raise TypeError("command must be a dictionary")
        name = next(iter(self.command), None)
        if name not in _COMMAND_NAMES:
            raise ValueError(f"Unsupported MongoDB command {name!r} as first key")
        MongoCollectionRef(self.database, self.command[name])
        if "$db" in self.command:
            raise ValueError("Specify the target database through database")
        if name in _BATCH_FIELDS:
            field = _BATCH_FIELDS[name]
            batch = self.command.get(field)
            if not isinstance(batch, list) or not batch:
                raise ValueError(f"{name} requires a nonempty {field} list")
        concern = self.command.get("writeConcern", {})
        if not isinstance(concern, dict):
            raise TypeError("writeConcern must be a document")
        if concern.get("w") == 0:
            raise ValueError("MongoCommandQuery requires acknowledged writes")

    def to_json(self) -> str:
        """Serialize a version-1 envelope with an ordered Canonical Extended JSON command."""
        self.validate()
        return _dump_envelope(
            {
                "format_version": 1,
                "query_kind": "mongodb.command",
                "target": {"database": self.database},
                "command": self.command,
            },
            ("command",),
        )

    @classmethod
    def from_json(cls, text: str) -> Self:
        """Restore a validated command from a canonical version-1 query envelope."""
        raw, data = _load_envelope(
            text, "mongodb.command", {"command"}, ("command",), target_fields=("database",)
        )
        query = cls(data["target"]["database"], data["command"])
        _check_canonical_payload(raw, query.to_json(), ("command",))
        return query

    def fingerprint(self) -> str:
        """Return the SHA-256 digest of the current serialized representation."""
        return hashlib.sha256(self.to_json().encode("utf-8")).hexdigest()
