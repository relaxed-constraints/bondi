"""Results of individual database operations."""

from dataclasses import dataclass
from typing import Any, Literal

from pymongo.errors import PyMongoError


class DatabaseUnavailableError(RuntimeError):
    """A probe failed or a workload observed a connection/service availability failure.

    This means unavailable or unresponsive, not proof of a crashed process.
    The original driver exception is retained as __cause__ when available.
    """


@dataclass
class ExecutionResult:
    """Record one successful operation or a captured workload failure.

    Args:
        elapsed_ms: Client-observed monotonic elapsed time, not server execution time.
        row_count: Fully consumed output-row count for a successful run or Couchbase
            profile; otherwise None.
        documents: Collected output rows when requested; otherwise None. Rows may be
            documents, scalars or arrays, depending on the backend.
        raw: Backend-native diagnostic response or execution metadata when available.
            MongoCommandQuery retains the full reply unless collection is disabled
            for distinct or findAndModify.
            Parsing is explicit; this result does not contain a QuerySummary.
        warnings: Nonfatal operation warnings; empty when none were reported.
        health_check_elapsed_ms: Preflight duration, excluded from elapsed_ms; zero if disabled.
        error: Exception for a failed workload entry; otherwise None. Enabled health
            checks wrap availability failures in DatabaseUnavailableError with the
            original exception as its cause.

    Partial documents and counts are discarded on failure. Exception objects are
    retained for inspection; this class does not provide persistence.
    """

    elapsed_ms: float
    row_count: int | None = None
    documents: list[Any] | None = None
    raw: dict[str, Any] | None = None
    warnings: tuple[str, ...] = ()
    error: Exception | None = None
    health_check_elapsed_ms: float = 0.0

    @property
    def status(self) -> Literal["success", "timeout", "error"]:
        """Derive status from built-in, PyMongo and optional Couchbase timeout exceptions."""
        if self.error is None:
            return "success"
        if isinstance(self.error, TimeoutError) or (
            isinstance(self.error, PyMongoError) and self.error.timeout
        ):
            return "timeout"
        try:
            from couchbase.exceptions import (
                AmbiguousTimeoutException,
                TimeoutException,
                UnAmbiguousTimeoutException,
            )
        except ImportError:
            pass  # Couchbase execution is optional.
        else:
            if isinstance(
                self.error,
                (TimeoutException, AmbiguousTimeoutException, UnAmbiguousTimeoutException),
            ):
                return "timeout"
        return "error"
