"""Persistent local deployment configuration and a small Compose adapter."""

import hashlib
import json
import math
import os
import re
import shutil
import socket
import subprocess
import time
import warnings
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path
from typing import Literal, Self
from urllib.parse import quote

from bondi.connection import CouchbaseConnection, MongoConnection, PostgresConnection

from ._couchbase import DEFAULT_DATA_MEMORY_MB, DEFAULT_INDEX_MEMORY_MB

_COUCHBASE_QUOTA_KEYS = ("data_memory_mb", "index_memory_mb", "bucket_memory_mb")

Status = Literal["running", "starting", "unhealthy", "stopped", "removed"]


def _directory(name: str) -> Path:
    if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", name):
        raise ValueError(
            "name must start with a lowercase letter; use 1–48 lowercase letters/digits/hyphens"
        )
    root = Path(os.environ.get("BONDI_DEPLOYMENT_DIR", Path.home() / ".bondi" / "deployments"))
    return root.expanduser().resolve() / name


def _check_port(port: int) -> None:
    # Advisory only: another process can acquire the port before Docker binds it.
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            # Windows address reuse can allow binding over an active listener.
            # On POSIX, reuse permits rebinding after TIME_WAIT.
            exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
            bind_option = socket.SO_REUSEADDR if exclusive is None else exclusive
            sock.setsockopt(socket.SOL_SOCKET, bind_option, 1)
            sock.bind(("127.0.0.1", port))
    except OSError as exc:
        raise RuntimeError(
            f"Cannot bind localhost port {port}: {exc.strerror or exc}. "
            "Choose another --port (or port= in Python). No deployment was created."
        ) from exc


def _timeout(timeout: float) -> None:
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise ValueError("timeout must be a positive finite number of seconds")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be a positive finite number of seconds")


@dataclass(frozen=True)
class Deployment:
    """A saved database deployment; obtaining a handle does not start Docker.

    Use deploy_mongodb(), deploy_postgresql(), deploy_couchbase(), or get_deployment().
    Connections use localhost, so Python and Docker must run on the same machine. Lifecycle
    methods never stop or remove unrelated Compose projects.

    Attributes:
        name: User-chosen deployment name.
        port: MongoDB or PostgreSQL port, or Couchbase management port.
        backend: mongodb, couchbase or postgresql.
        database: Initial PostgreSQL database.
        query_port: Couchbase SQL++ port; None for other backends.
        kv_port: Couchbase key/value port; None for other backends.
        username: Couchbase administrator or PostgreSQL login role.
        password: Database password, excluded from repr.
        bucket: Default Couchbase bucket.
        edition: Couchbase community or enterprise.
        image: Pinned database Docker image.
        created_at: UTC time when BONDI first saved the deployment; None for older deployments.
        memory_limit_mb: Saved container limit in MiB, or None if not explicitly saved.
        wiredtiger_cache_size_gb: Saved MongoDB cache size in GiB, or None.
        replica_set: Single-node MongoDB replica set name, or None for standalone deployments.
        data_memory_mb: Saved Couchbase Data Service quota in MiB, or None.
        index_memory_mb: Saved Couchbase Index Service quota in MiB, or None.
        bucket_memory_mb: Saved Couchbase bucket quota in MiB, or None.
    """

    name: str
    port: int
    image: str
    _path: Path
    _project: str
    backend: str = "mongodb"
    query_port: int | None = None
    kv_port: int | None = None
    username: str | None = None
    password: str | None = field(default=None, repr=False)
    bucket: str | None = None
    edition: str | None = None
    memory_limit_mb: int | None = None
    wiredtiger_cache_size_gb: float | None = None
    data_memory_mb: int | None = None
    index_memory_mb: int | None = None
    bucket_memory_mb: int | None = None
    created_at: datetime | None = None
    database: str | None = None
    replica_set: str | None = None

    @property
    def uri(self) -> str:
        """Local URI without credentials. Replica sets use a direct connection to the host port."""
        if self.backend == "couchbase":
            return f"couchbase://127.0.0.1:{self.kv_port}?network=external"
        if self.backend == "postgresql":
            return f"postgresql://127.0.0.1:{self.port}/{quote(self.database, safe='')}"
        uri = f"mongodb://127.0.0.1:{self.port}/"
        if self.replica_set is not None:
            # The member advertises its container port, which may differ from the host port.
            return f"{uri}?replicaSet={self.replica_set}&directConnection=true"
        return uri

    @property
    def connection(self) -> MongoConnection | CouchbaseConnection | PostgresConnection:
        """Connection settings, without Docker access or a readiness check.

        Available for stopped deployments too. The returned settings do not own
        a client and do not track subsequent deployment configuration changes.
        """
        if self.backend == "mongodb":
            return MongoConnection(self.uri, self.username, self.password)
        if self.backend == "couchbase":
            return CouchbaseConnection(self.uri, self.username, self.password)
        if self.backend == "postgresql":
            return PostgresConnection(self.uri, self.username, self.password)
        raise ValueError(f"Unsupported deployment backend: {self.backend}")

    @property
    def console_url(self) -> str | None:
        """Couchbase browser console URL, or None for other backends."""
        return f"http://127.0.0.1:{self.port}/" if self.backend == "couchbase" else None

    def _run(self, *arguments: str, timeout: float = 120) -> str:
        _timeout(timeout)
        if not (self._path / "deployment.json").exists():
            raise RuntimeError("Deployment was deleted; deploy it again")
        command = [
            "docker",
            "compose",
            "--project-name",
            self._project,
            "--file",
            str(self._path / "compose.json"),
            *arguments,
        ]
        try:
            result = subprocess.run(
                command, capture_output=True, text=True, check=True, timeout=timeout
            )
        except FileNotFoundError as exc:
            raise RuntimeError("Docker was not found. Install Docker with Compose v2.") from exc
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"Docker operation timed out after {timeout}s.") from exc
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or exc.stdout or "").strip()
            raise RuntimeError(
                f"Docker Compose failed for image {self.image!r}: {detail}\n"
                "Check the image tag exists for your platform, Docker is running, Compose v2 is "
                "installed, and the configured port is free. Inspect logs() for startup failures."
            ) from exc
        return result.stdout

    def start(self, *, timeout: float = 120) -> Self:
        """Create/start the container, initialize it and wait for database readiness.

        Args:
            timeout: Maximum seconds for startup, including image download.
                Increase this for a first deployment on a slow connection.

        Returns:
            This deployment after readiness succeeds.
        """
        _timeout(timeout)
        deadline = time.monotonic() + timeout
        self._run(
            "up",
            "-d",
            "--wait",
            "--wait-timeout",
            str(math.ceil(timeout)),
            self.backend,
            timeout=timeout,
        )
        if self.backend == "couchbase":
            from ._couchbase import initialize

            initialize(self, deadline=deadline)
        elif self.replica_set is not None:
            from ._replica_set import initialize

            initialize(self.port, self.replica_set, deadline=deadline)
        return self

    def stop(self, *, timeout: float = 120) -> Self:
        """Stop the database, retaining its container, configuration and data volume.

        Returns:
            This deployment after stopping succeeds.
        """
        self._run("stop", self.backend, timeout=timeout)
        return self

    def status(self) -> Status:
        """Return observed container state; Docker access errors raise RuntimeError.

        Returns:
            running, starting, unhealthy, stopped, or removed. Removed means
            no container exists; a retained data volume may still exist.
            A healthy replica set container reports starting until its named
            member is a writable primary.
        """
        output = self._run("ps", "--all", "--format", "json", self.backend)
        # Compose versions emit either a JSON array or newline-delimited objects.
        if not output.strip():
            return "removed"
        rows = (
            json.loads(output)
            if output.lstrip().startswith("[")
            else [json.loads(line) for line in output.splitlines() if line.strip()]
        )
        if not rows:
            return "removed"
        row = rows[0]
        if row.get("State") != "running":
            return "stopped"
        if row.get("Health") == "unhealthy":
            return "unhealthy"
        if row.get("Health") != "healthy":
            return "starting"
        if self.backend == "couchbase":
            from ._couchbase import ready

            try:
                ready(self)
            except (RuntimeError, ValueError):
                return "starting"
        elif self.replica_set is not None:
            from ._replica_set import ready

            if not ready(self.port, self.replica_set):
                return "starting"
        return "running"

    def _data_volume_exists(self) -> bool:
        """Check for the Compose-managed data volume, including after removal."""
        command = [
            "docker",
            "volume",
            "ls",
            "--quiet",
            "--filter",
            f"label=com.docker.compose.project={self._project}",
            "--filter",
            f"label=com.docker.compose.volume={self.backend}-data",
        ]
        try:
            result = subprocess.run(command, capture_output=True, text=True, check=True, timeout=10)
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError(
                "Could not check the retained data volume. Check Docker is available."
            ) from exc
        return bool(result.stdout.strip())

    def logs(self, *, tail: int = 50) -> str:
        """Return recent database logs to help diagnose startup failures.

        Returns:
            Recent database container logs as plain text.
        """
        if type(tail) is not int or tail < 1:
            raise ValueError("tail must be a positive integer")
        return self._run("logs", "--no-color", "--tail", str(tail), self.backend)

    def remove(self, *, keep_data: bool = False, timeout: float = 120) -> None:
        """Remove the container, network, data volume and saved configuration.

        Args:
            keep_data: Retain the data volume and saved configuration when True.
                Then start() can recreate the container with the retained data.
            timeout: Maximum seconds for the Docker operation.

        After default removal, discard this handle. Deploy again to create a
        fresh database. This method does not ask for confirmation.
        """
        if type(keep_data) is not bool:
            raise ValueError("keep_data must be a boolean")
        args = ("down",) if keep_data else ("down", "--volumes")
        self._run(*args, timeout=timeout)
        if not keep_data:
            shutil.rmtree(self._path)


def get_deployment(name: str) -> Deployment:
    """Load a saved deployment by name without contacting Docker.

    Returns:
        The handle reconstructed from the saved configuration.

    Raises:
        FileNotFoundError: No configuration exists for this name.
        ValueError: Configuration is incompatible or malformed.
    """
    path = _directory(name)
    config = json.loads((path / "deployment.json").read_text())
    if config.get("format_version") != 1 or config.get("backend") not in {
        "mongodb",
        "couchbase",
        "postgresql",
    }:
        raise ValueError("Unsupported deployment configuration")
    extra = {
        key: config[key]
        for key in (
            "backend",
            "query_port",
            "kv_port",
            "username",
            "password",
            "bucket",
            "edition",
            "database",
        )
        if key in config
    }
    extra["created_at"] = (
        datetime.fromisoformat(config["created_at"]) if config.get("created_at") else None
    )
    if config["backend"] == "mongodb":
        extra["replica_set"] = _replica_set_name(config.get("replica_set"))
    if config["backend"] == "couchbase":
        # Version-1 deployments predating this option used a 4 GiB template.
        extra["memory_limit_mb"] = config.get("memory_limit_mb", 4096)
        extra.update({key: config.get(key) for key in _COUCHBASE_QUOTA_KEYS})
    else:
        extra["memory_limit_mb"] = config.get("memory_limit_mb")
        extra["wiredtiger_cache_size_gb"] = config.get("wiredtiger_cache_size_gb")
    return Deployment(name, config["port"], config["image"], path, config["project"], **extra)


def list_deployments() -> list[Deployment]:
    """List saved deployment handles (including stopped/removed containers).

    Returns:
        Saved handles in name order, including deployments without a running container.
    """
    root = _directory("mongodb").parent
    return [get_deployment(path.parent.name) for path in sorted(root.glob("*/deployment.json"))]


def _replica_set_name(value: str | None) -> str | None:
    if value is not None and (
        not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", value)
    ):
        raise ValueError(
            "replica_set must start with a letter or digit and contain 1–64 ASCII letters, "
            "digits, underscores or hyphens"
        )
    return value


def deploy_mongodb(
    name: str = "mongodb",
    *,
    port: int = 27017,
    memory_limit_mb: int | None = None,
    wiredtiger_cache_size_gb: float | None = None,
    replica_set: str | None = None,
    version: str | None = None,
    timeout: float = 120,
) -> Deployment:
    """Create and start a named local MongoDB database, or reuse a matching one.

    Args:
        name: Deployment identity, default mongodb.
        port: Localhost port (1–65535); each simultaneous deployment needs its own.
        version: Numeric major.minor.patch version. None reuses a saved image or
            selects 8.0.16 for a new deployment. Explicit conflicts are rejected.
        replica_set: Start a single-node replica set and wait for a writable primary.
            Use 1–64 ASCII letters, digits, underscores or hyphens, starting with a
            letter or digit. None creates a standalone server or reuses the saved
            topology. An explicit name must match an existing deployment.
        memory_limit_mb: Positive integer container cap in MiB. None leaves new
            deployments uncapped or reuses an existing value.
        wiredtiger_cache_size_gb: Finite number from 0.25 to 10000 in GiB
            (MongoDB calls this GB). None uses automatic sizing for new deployments
            or reuses an existing value. An explicit cache must be smaller than
            an explicit container cap for new deployments; this does not guarantee
            sufficient headroom.
        timeout: Startup deadline in seconds, including image download.

    Returns:
        A ready Deployment, usable with MongoExecutor.from_connection(deployment.connection).

    Raises:
        ValueError: Invalid arguments or a saved port, image or replica set conflict.
        RuntimeError: Port unavailable or startup failed. New deployments are cleaned
            up on failure; existing deployments retain their data and configuration.
            If cleanup fails, metadata is retained with recovery instructions.

    Differing explicit memory options emit UserWarning and retain the existing
    settings. None does not clear a limit. Other configuration conflicts raise.
    Saved deployments retain their original image and assets across BONDI upgrades.
    Calls managing the same deployment must be serialized by the caller.
    """
    if memory_limit_mb is not None and (type(memory_limit_mb) is not int or memory_limit_mb <= 0):
        raise ValueError("memory_limit_mb must be a positive integer in MiB")
    if wiredtiger_cache_size_gb is not None and (
        isinstance(wiredtiger_cache_size_gb, bool)
        or not isinstance(wiredtiger_cache_size_gb, (int, float))
        or not 0.25 <= wiredtiger_cache_size_gb <= 10000
    ):
        raise ValueError("wiredtiger_cache_size_gb must be a finite number from 0.25 to 10000 GiB")
    return _deploy(
        name,
        {
            "backend": "mongodb",
            "port": port,
            "memory_limit_mb": memory_limit_mb,
            "wiredtiger_cache_size_gb": wiredtiger_cache_size_gb,
            "replica_set": _replica_set_name(replica_set),
        },
        version=version,
        timeout=timeout,
    )


def deploy_couchbase(
    name: str = "couchbase",
    *,
    management_port: int = 8091,
    query_port: int = 8093,
    kv_port: int = 11210,
    edition: Literal["community", "enterprise"] = "community",
    version: str | None = None,
    username: str = "Administrator",
    password: str = "bondi-local",
    bucket: str = "demo",
    memory_limit_mb: int = 4096,
    data_memory_mb: int | None = None,
    index_memory_mb: int | None = None,
    bucket_memory_mb: int | None = None,
    timeout: float = 300,
) -> Deployment:
    """Deploy a local Couchbase node with Data, Query and Index services.

    Waits for healthy nodes and a successful query before creating a missing bucket.
    These checks share the startup timeout; there is no fixed startup delay.
    Creates the named bucket with its default scope and collection. It starts
    empty and without query indexes. Community is the default. All three
    distinct ports bind localhost.
    Credentials are saved in owner-only metadata and never printed by the CLI.

    Args:
        name: Saved deployment identity.
        management_port: Console/REST port.
        query_port: SQL++ service port.
        kv_port: SDK bootstrap/key-value port.
        edition: community or enterprise, independent of version.
        version: Numeric major.minor.patch version. None reuses a saved image or
            selects 7.6.2 for a new deployment. Explicit conflicts are rejected.
        username: Local administrator username.
        password: Local password, at least six characters.
        bucket: Bucket name, default demo.
        memory_limit_mb: Positive integer container memory limit in MiB (default 4096).
            Docker must have enough memory for this limit and other containers.
        data_memory_mb: Data Service quota in MiB. Defaults to 512 for a new
            deployment when omitted.
        index_memory_mb: Index Service quota in MiB. Defaults to 512 for a new
            deployment when omitted.
        bucket_memory_mb: Bucket quota in MiB, drawn from the Data Service quota.
            Defaults to the Data Service quota for a new deployment when omitted.
            Must not exceed Data. Data plus Index must be smaller than the container
            limit to leave room for Query Service and overhead.
        timeout: Total startup and initialization deadline in seconds.

    Returns:
        A ready deployment with connection settings and a console URL.

    Raises:
        ValueError: Invalid arguments or requested settings conflict with a saved
            deployment, including its memory limit. Older metadata defaults to 4096 MiB.
        RuntimeError: Startup failed. Existing deployments retain data and configuration.

    Omitted quotas reuse saved settings. Saved deployments reject explicit quota
    requests that differ from their metadata. Startup verifies explicit saved
    quotas against Couchbase without resizing existing services or buckets.
    New deployments save resolved defaults as well as explicitly supplied quotas.
    Calls managing the same deployment must be serialized by the caller.
    """
    if type(memory_limit_mb) is not int or memory_limit_mb <= 0:
        raise ValueError("memory_limit_mb must be a positive integer in MiB")
    for key, value, minimum in (
        ("data_memory_mb", data_memory_mb, 256),
        ("index_memory_mb", index_memory_mb, 256),
        ("bucket_memory_mb", bucket_memory_mb, 100),
    ):
        if value is not None and (type(value) is not int or value < minimum):
            raise ValueError(f"{key} must be an integer of at least {minimum} MiB or None")
    if edition not in {"community", "enterprise"}:
        raise ValueError("edition must be community or enterprise")
    if not isinstance(username, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", username):
        raise ValueError("username must use letters, digits, underscores or hyphens")
    if not isinstance(password, str) or len(password) < 6 or any(ord(c) < 32 for c in password):
        raise ValueError("password must have at least six characters and no control characters")
    if not isinstance(bucket, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", bucket):
        raise ValueError("bucket must use letters, digits, underscores or hyphens")
    return _deploy(
        name,
        {
            "backend": "couchbase",
            "port": management_port,
            "query_port": query_port,
            "kv_port": kv_port,
            "edition": edition,
            "username": username,
            "password": password,
            "bucket": bucket,
            "memory_limit_mb": memory_limit_mb,
            "data_memory_mb": data_memory_mb,
            "index_memory_mb": index_memory_mb,
            "bucket_memory_mb": bucket_memory_mb,
        },
        version=version,
        timeout=timeout,
    )


def deploy_postgresql(
    name: str = "postgresql",
    *,
    port: int = 5432,
    username: str = "postgres",
    password: str = "bondi-local",
    database: str = "postgres",
    memory_limit_mb: int | None = None,
    version: str | None = None,
    timeout: float = 120,
) -> Deployment:
    """Start a named PostgreSQL server or reuse a matching deployment.

    Args:
        name: Local deployment name.
        port: Localhost TCP port.
        username: Initial PostgreSQL login role.
        password: Initial role password.
        database: Initial database selected by the deployment URI.
        memory_limit_mb: Container cap in MiB. Omission reuses the saved setting.
        version: Official image version in major.minor form, such as 17.5.
            Omission reuses a saved image or selects the pinned default.
        timeout: Maximum startup duration in seconds, including image download.

    Returns:
        Deployment ready for authenticated SQL connections.
    """
    if memory_limit_mb is not None and (type(memory_limit_mb) is not int or memory_limit_mb <= 0):
        raise ValueError("memory_limit_mb must be a positive integer in MiB")
    for key, value in (("username", username), ("password", password), ("database", database)):
        if not isinstance(value, str) or not value or "\0" in value:
            raise ValueError(f"{key} must be a nonempty string without null characters")
    return _deploy(
        name,
        dict(
            backend="postgresql",
            port=port,
            username=username,
            password=password,
            database=database,
            memory_limit_mb=memory_limit_mb,
        ),
        version=version,
        timeout=timeout,
    )


def _deploy(name: str, settings: dict, *, version: str | None, timeout: float) -> Deployment:
    path = _directory(name)
    _timeout(timeout)
    backend = settings["backend"]
    if backend == "postgresql":
        if version is not None and (
            not isinstance(version, str) or not re.fullmatch(r"[1-9][0-9]+\.[0-9]+", version)
        ):
            raise ValueError("PostgreSQL version must be numeric major.minor, e.g. '17.5'")
        selected_version = version or "17.5"
        image = f"postgres:{selected_version}"
    else:
        if version is not None and (
            not isinstance(version, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version)
        ):
            raise ValueError("version must be a numeric major.minor.patch string, e.g. '8.0.16'")
        selected_version = (
            version if version is not None else ("8.0.16" if backend == "mongodb" else "7.6.2")
        )
        image = (
            f"mongo:{selected_version}"
            if backend == "mongodb"
            else f"couchbase:{settings['edition']}-{selected_version}"
        )
    ports = [settings[key] for key in ("port", "query_port", "kv_port") if key in settings]
    if any(type(port) is not int or not 1 <= port <= 65535 for port in ports):
        raise ValueError("ports must be integers between 1 and 65535")
    if len(set(ports)) != len(ports):
        raise ValueError("Couchbase service ports must be distinct")
    if path.exists():
        deployment = get_deployment(name)
        memory_keys = (
            {"memory_limit_mb", "wiredtiger_cache_size_gb"} if backend == "mongodb" else set()
        )
        if backend == "postgresql":
            memory_keys = {"memory_limit_mb"}
        differences = [
            key
            for key, value in settings.items()
            if key not in memory_keys
            and (key not in (*_COUCHBASE_QUOTA_KEYS, "replica_set") or value is not None)
            and getattr(deployment, key) != value
        ]
        # Saved images are authoritative, including legacy maintenance edits.
        # Omission must never replace them with this release's default.
        if version is not None and deployment.image != image:
            differences.append("version (image)")
        if differences:
            raise ValueError(
                f"Deployment {name!r} already uses saved configuration; conflicting fields: "
                f"{', '.join(differences)}. Inspect 'bondi deployment status {name}'. "
                "Use another name to keep it, or remove it only if its data is disposable."
            )
        # Memory requests never reconfigure saved assets.
        for key in ("memory_limit_mb", "wiredtiger_cache_size_gb"):
            if key not in memory_keys or settings[key] is None:
                continue
            existing = getattr(deployment, key)
            if settings[key] != existing:
                unit = "MiB" if key == "memory_limit_mb" else "GiB"
                existing_text = "not explicitly saved" if existing is None else f"{existing} {unit}"
                warnings.warn(
                    f"Deployment {name!r}: {key}: requested {settings[key]} {unit}, "
                    f"existing {existing_text}. Existing settings unchanged; "
                    "the requested value is ignored.",
                    UserWarning,
                    stacklevel=3,
                )
        try:
            deployment.start(timeout=timeout)
        except (RuntimeError, OSError, ValueError) as exc:
            raise RuntimeError(
                f"{exc}\nExisting deployment {name!r} was retained. "
                f"Inspect 'bondi deployment logs {name}' and retry 'bondi deployment start {name}'."
            ) from exc
        return deployment
    if backend == "mongodb":
        memory = settings["memory_limit_mb"]
        cache = settings["wiredtiger_cache_size_gb"]
        if memory is not None and cache is not None and cache * 1024 >= memory:
            raise ValueError("wiredtiger_cache_size_gb must be smaller than memory_limit_mb")
    elif backend == "couchbase":
        # Resolve defaults only for new deployments; existing settings stay authoritative.
        settings["data_memory_mb"] = settings["data_memory_mb"] or DEFAULT_DATA_MEMORY_MB
        settings["index_memory_mb"] = settings["index_memory_mb"] or DEFAULT_INDEX_MEMORY_MB
        settings["bucket_memory_mb"] = settings["bucket_memory_mb"] or settings["data_memory_mb"]
        if settings["bucket_memory_mb"] > settings["data_memory_mb"]:
            raise ValueError("bucket_memory_mb must not exceed data_memory_mb")
        if settings["data_memory_mb"] + settings["index_memory_mb"] >= settings["memory_limit_mb"]:
            raise ValueError(
                "data_memory_mb + index_memory_mb must be smaller than memory_limit_mb "
                "to leave room for Query Service and process overhead"
            )
    for port in ports:
        _check_port(port)
    template = json.loads(files("bondi.deployment").joinpath(f"{backend}.compose.json").read_text())
    project = "bondi-" + name + "-" + hashlib.sha256(str(path).encode()).hexdigest()[:12]
    service = template["services"][backend]
    internal_ports = {"mongodb": [27017], "couchbase": [8091, 8093, 11210], "postgresql": [5432]}[
        backend
    ]
    service["ports"] = [
        f"127.0.0.1:{host}:{internal}" for host, internal in zip(ports, internal_ports)
    ]
    service["image"] = image
    if backend == "postgresql":
        # Compose interpolates dollar signs in environment values.
        service["environment"] = {
            variable: settings[key].replace("$", "$$")
            for variable, key in (
                ("POSTGRES_USER", "username"),
                ("POSTGRES_PASSWORD", "password"),
                ("POSTGRES_DB", "database"),
            )
        }
        service["environment"]["POSTGRES_INITDB_ARGS"] = "--auth-host=scram-sha-256"
        if int(selected_version.split(".")[0]) >= 18:
            service["volumes"] = ["postgresql-data:/var/lib/postgresql"]
    if settings.get("memory_limit_mb") is not None:
        service["mem_limit"] = f"{settings['memory_limit_mb']}m"
    if backend == "mongodb":
        flags = []
        if settings["wiredtiger_cache_size_gb"] is not None:
            flags.extend(["--wiredTigerCacheSizeGB", str(settings["wiredtiger_cache_size_gb"])])
        if settings["replica_set"] is not None:
            flags.extend(["--replSet", settings["replica_set"]])
        if flags:
            service["command"] = ["mongod", "--bind_ip_all", *flags]
    config = {
        "format_version": 1,
        **settings,
        "image": service["image"],
        "project": project,
        "created_at": datetime.now(UTC).isoformat(),
    }
    path.mkdir(parents=True, exist_ok=False, mode=0o700)
    try:
        (path / "compose.json").write_text(json.dumps(template, indent=2) + "\n")
        metadata = path / "deployment.json"
        with open(metadata, "x", opener=lambda file, flags: os.open(file, flags, 0o600)) as stream:
            stream.write(json.dumps(config, indent=2) + "\n")
        deployment = get_deployment(name)
    except BaseException:
        shutil.rmtree(path)
        raise
    try:
        deployment.start(timeout=timeout)
    except BaseException as startup_error:
        try:
            deployment.remove()
        except BaseException as cleanup_error:
            raise RuntimeError(
                f"Startup failed for {name!r}: {startup_error}. "
                f"Cleanup also failed: {cleanup_error}. Metadata retained at {path}. "
                f"Restore Docker access and run 'bondi deployment remove {name}' to finish cleanup."
            ) from startup_error
        if isinstance(startup_error, (KeyboardInterrupt, SystemExit)):
            raise
        raise RuntimeError(
            f"Startup failed for {name!r}: {startup_error}\n"
            "The new deployment and its data were removed. Check the error and retry."
        ) from startup_error
    return deployment
