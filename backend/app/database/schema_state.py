"""What the database can do for production memory, read from the catalogs.

``inspect_schema`` runs catalog queries only: it creates nothing, changes
nothing, and does not fail on a database that has no memory schema or no
pgvector. Both the migration (before it attempts the vector part) and the
memory layer (to decide what to offer) read the same answer.

The four states the rest of the app reports:

* ``unavailable``        the server cannot be reached
* ``reachable``          it answers; the memory schema is not (fully) applied
* ``migration_blocked``  the migration cannot finish until the server changes
                         (pgvector missing, too old, or no privilege)
* ``ready``              schema, extension and indexes are all in place
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from sqlalchemy import text

UNAVAILABLE = "unavailable"
REACHABLE = "reachable"
MIGRATION_BLOCKED = "migration_blocked"
READY = "ready"

MIN_PGVECTOR = (0, 8, 0)
MEMORY_TABLE = "memory_service_observations"
REQUIRED_COLUMNS = ("embedding", "embedding_space", "metadata")

BLOCKER_NOT_INSTALLED = "pgvector_not_installed"
BLOCKER_NO_PRIVILEGE = "pgvector_no_privilege"
BLOCKER_TOO_OLD = "pgvector_too_old"

BLOCKER_DETAIL = {
    BLOCKER_NOT_INSTALLED: (
        "the pgvector extension is not installed on the PostgreSQL server "
        "(the Python package is not enough); see docs/memory-database.md"
    ),
    BLOCKER_NO_PRIVILEGE: (
        "pgvector is installed on the server but this database user may not "
        "create the extension; a database owner or superuser must run "
        "CREATE EXTENSION vector once"
    ),
    BLOCKER_TOO_OLD: "Memory retrieval requires pgvector 0.8.0 or later",
}

_EXTENSION_SQL = text("""
    SELECT
      current_setting('server_version') AS server_version,
      (SELECT extversion FROM pg_extension WHERE extname = 'vector') AS installed,
      (SELECT default_version FROM pg_available_extensions WHERE name = 'vector') AS available,
      COALESCE((SELECT bool_or(trusted) FROM pg_available_extension_versions
                WHERE name = 'vector'), false) AS trusted,
      COALESCE((SELECT rolsuper FROM pg_roles WHERE rolname = current_user), false) AS superuser,
      has_database_privilege(current_user, current_database(), 'CREATE') AS can_create,
      to_regclass('memory_service_observations') IS NOT NULL AS has_table,
      to_regclass('app_schema_migrations') IS NOT NULL AS has_versions
    """)
_COLUMNS_SQL = text("""
    SELECT attname FROM pg_attribute
    WHERE attrelid = to_regclass('memory_service_observations')
      AND attnum > 0 AND NOT attisdropped
    """)
_INDEXES_SQL = text("""
    SELECT c.relname FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
    WHERE i.indrelid = to_regclass('memory_service_observations') AND i.indisvalid
    """)
_VERSIONS_SQL = text("SELECT version FROM app_schema_migrations ORDER BY version")


def version_tuple(version: Optional[str]) -> tuple[int, ...]:
    """``"0.8.1"`` -> ``(0, 8, 1)``; anything unreadable sorts lowest."""
    parts = []
    for part in str(version or "").split("."):
        digits = "".join(ch for ch in part if ch.isdigit())
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts)


@dataclass(frozen=True)
class SchemaState:
    server_version: Optional[str] = None
    has_table: bool = False
    columns: frozenset = frozenset()
    versions: tuple = ()
    indexes: tuple = ()
    pgvector_installed: Optional[str] = None
    pgvector_available: Optional[str] = None
    can_create_extension: bool = False

    @property
    def missing_columns(self) -> tuple:
        return tuple(name for name in REQUIRED_COLUMNS if name not in self.columns)

    @property
    def core_ready(self) -> bool:
        """The relational part: enough to record and list observations."""
        return self.has_table and not self.missing_columns

    @property
    def vector_blocker(self) -> Optional[str]:
        """Why the vector part of the migration cannot be applied by this
        user on this server, or None when nothing stands in its way."""
        if self.pgvector_installed is not None:
            if version_tuple(self.pgvector_installed) < MIN_PGVECTOR:
                return BLOCKER_TOO_OLD
            return None
        if self.pgvector_available is None:
            return BLOCKER_NOT_INSTALLED
        if version_tuple(self.pgvector_available) < MIN_PGVECTOR:
            return BLOCKER_TOO_OLD
        if not self.can_create_extension:
            return BLOCKER_NO_PRIVILEGE
        return None

    @property
    def search_ready(self) -> bool:
        """Similarity search can run: the schema and a usable pgvector."""
        return (
            self.core_ready
            and self.pgvector_installed is not None
            and version_tuple(self.pgvector_installed) >= MIN_PGVECTOR
        )

    @property
    def missing_indexes(self) -> tuple:
        from .memory_vectors import INDEXED_DIMENSIONS

        wanted = [f"memory_embedding_hnsw_{dimension}" for dimension in INDEXED_DIMENSIONS]
        return tuple(name for name in wanted if name not in self.indexes)

    @property
    def state(self) -> str:
        if self.vector_blocker:
            return MIGRATION_BLOCKED
        if self.search_ready and not self.missing_indexes:
            return READY
        return REACHABLE

    @property
    def detail(self) -> str:
        if self.vector_blocker:
            return BLOCKER_DETAIL[self.vector_blocker]
        if self.state == READY:
            return "memory schema, pgvector and indexes are in place"
        return "the memory migration has not been applied: run `python -m app.database.cli migrate`"

    def as_dict(self) -> dict:
        return {
            "state": self.state,
            "detail": self.detail,
            "blocker": self.vector_blocker,
            "server_version": self.server_version,
            "pgvector_installed": self.pgvector_installed,
            "pgvector_available": self.pgvector_available,
            "pgvector_minimum": ".".join(str(part) for part in MIN_PGVECTOR),
            "can_create_extension": self.can_create_extension,
            "table": self.has_table,
            "missing_columns": list(self.missing_columns),
            "missing_indexes": list(self.missing_indexes),
            "schema_versions": list(self.versions),
            "can_store": self.core_ready,
            "can_search": self.search_ready,
        }


def inspect_schema(connection) -> SchemaState:
    """Read the state from the catalogs. Raises only when the server cannot
    be asked at all (the caller reports that as ``unavailable``)."""
    row = connection.execute(_EXTENSION_SQL).mappings().one()
    has_table = bool(row["has_table"])
    columns = (
        frozenset(connection.execute(_COLUMNS_SQL).scalars().all()) if has_table else frozenset()
    )
    indexes = tuple(connection.execute(_INDEXES_SQL).scalars().all()) if has_table else ()
    versions = (
        tuple(connection.execute(_VERSIONS_SQL).scalars().all()) if row["has_versions"] else ()
    )
    # A trusted extension can be created by anyone with CREATE on the database.
    may_create = bool(row["superuser"]) or (bool(row["trusted"]) and bool(row["can_create"]))
    return SchemaState(
        server_version=row["server_version"],
        has_table=has_table,
        columns=columns,
        versions=versions,
        indexes=indexes,
        pgvector_installed=row["installed"],
        pgvector_available=row["available"],
        can_create_extension=may_create,
    )


# SQLSTATE classes that mean "the schema is not what the code expects":
# undefined column, table, object (the ``vector`` type) and function.
_SCHEMA_SQLSTATES = frozenset({"42703", "42P01", "42704", "42883"})


# SQLSTATEs of a server that is going away or refusing connections:
# connection exceptions (class 08), admin/crash shutdown and "cannot connect
# now" (57P01-03), too many connections (53300).
_CONNECTION_SQLSTATES = frozenset({"57P01", "57P02", "57P03", "53300"})
# The caller's own data was wrong (class 22) or broke a constraint (class 23).
_CALLER_SQLSTATE_CLASSES = ("22", "23")


def sqlstate_of(error: BaseException) -> Optional[str]:
    original = getattr(error, "orig", None)
    return getattr(original, "sqlstate", None) or getattr(
        getattr(original, "diag", None), "sqlstate", None
    )


def is_schema_error(error: BaseException) -> bool:
    """Did this statement fail because the migration has not been applied?"""
    return sqlstate_of(error) in _SCHEMA_SQLSTATES


def is_connection_error(error: BaseException) -> bool:
    """Could the server not be reached at all (as opposed to a statement
    that reached it and failed)? A driver error with no SQLSTATE never got
    an answer from the server; a pool that timed out has no connection."""
    if isinstance(error, (ConnectionError, TimeoutError, OSError)):
        return True
    if type(error).__name__ == "TimeoutError":  # sqlalchemy.exc.TimeoutError: pool exhausted
        return True
    if getattr(error, "connection_invalidated", False):
        return True
    if getattr(error, "orig", None) is None:
        return False
    state = sqlstate_of(error)
    return state is None or state.startswith("08") or state in _CONNECTION_SQLSTATES


def is_statement_error(error: BaseException) -> bool:
    """A database statement that reached the server and failed for a reason
    of the server's (timeout, lock, resources), not of the caller's data."""
    state = sqlstate_of(error)
    return state is not None and not state.startswith(_CALLER_SQLSTATE_CLASSES)
