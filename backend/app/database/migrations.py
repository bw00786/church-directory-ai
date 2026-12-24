"""Explicit, additive PostgreSQL schema upgrades; never run on a request path.

Two parts, each in its own transaction:

1. **Core** needs plain PostgreSQL only: the tables, the ``embedding_space``
   and ``metadata`` columns and the relational indexes. With this applied,
   observations are recorded and service history can be read.
2. **Vectors** needs the server-side ``pgvector`` extension (0.8.0 or later):
   the extension and the HNSW indexes. Similarity search needs this part.

A server without pgvector therefore still gets a working history; only
retrieval is off. Before, the whole migration was one transaction that began
with ``CREATE EXTENSION``, so a missing extension also left the columns
unapplied and every memory query failed.

Nothing here drops, truncates or rewrites existing rows.
"""

from sqlalchemy import text

from .connection import Base
from .memory_vectors import INDEXED_DIMENSIONS
from .schema_state import BLOCKER_DETAIL, BLOCKER_TOO_OLD, MIN_PGVECTOR, inspect_schema, version_tuple

VERSION = "20261030_memory_structured_metadata_v1"
CORE_VERSION = "20261224_memory_core_v1"

_LOCK_KEY = 2026091401
_RECORD_VERSION = text(
    "INSERT INTO app_schema_migrations (version) VALUES (:version) ON CONFLICT DO NOTHING"
)


class MigrationBlocked(RuntimeError):
    """The vector part cannot be applied until the server changes. The core
    part has been committed. ``blocker`` is one of the ``BLOCKER_*`` codes in
    :mod:`app.database.schema_state`."""

    def __init__(self, blocker: str):
        super().__init__(BLOCKER_DETAIL[blocker])
        self.blocker = blocker


def migrate(engine) -> str:
    """Apply both parts. Returns the schema version, or raises
    :class:`MigrationBlocked` after the core part has been committed."""
    migrate_core(engine)
    migrate_vectors(engine)
    return VERSION


def _serialise(connection) -> None:
    """One migration at a time, and never wait long for a lock."""
    connection.execute(text("SET LOCAL lock_timeout = '5s'"))
    connection.execute(text(f"SELECT pg_advisory_xact_lock({_LOCK_KEY})"))


def migrate_core(engine) -> str:
    from . import models  # noqa: F401
    from app.voice.audit import VoiceAuditEvent  # noqa: F401

    with engine.begin() as connection:
        _serialise(connection)
        Base.metadata.create_all(connection)
        connection.execute(text("ALTER TABLE memory_service_observations ADD COLUMN IF NOT EXISTS embedding_space text"))
        connection.execute(text("ALTER TABLE memory_service_observations ADD COLUMN IF NOT EXISTS metadata jsonb"))
        connection.execute(text("CREATE TABLE IF NOT EXISTS app_schema_migrations (version text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"))
        connection.execute(text("CREATE INDEX IF NOT EXISTS memory_embedding_space_idx ON memory_service_observations (embedding_space)"))
        connection.execute(text("CREATE INDEX IF NOT EXISTS memory_metadata_state_idx ON memory_service_observations ((metadata->>'service_state'), category)"))
        connection.execute(_RECORD_VERSION, {"version": CORE_VERSION})
    return CORE_VERSION


def migrate_vectors(engine) -> str:
    with engine.begin() as connection:
        _serialise(connection)
        # Asked of the catalogs first, so a server that cannot take the
        # extension is told apart without running a statement that fails.
        blocker = inspect_schema(connection).vector_blocker
        if blocker:
            raise MigrationBlocked(blocker)
        connection.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        version = connection.execute(text("SELECT extversion FROM pg_extension WHERE extname='vector'")).scalar_one()
        if version_tuple(version) < MIN_PGVECTOR:
            raise MigrationBlocked(BLOCKER_TOO_OLD)
        for dimension in INDEXED_DIMENSIONS:
            connection.execute(text(f"""
                CREATE INDEX IF NOT EXISTS memory_embedding_hnsw_{dimension}
                ON memory_service_observations USING hnsw ((embedding::vector({dimension})) vector_cosine_ops)
                WHERE embedding_space IS NOT NULL AND cardinality(embedding) = {dimension}
            """))
        connection.execute(_RECORD_VERSION, {"version": VERSION})
    return VERSION
