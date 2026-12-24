"""WO-MEMORY against real, disposable PostgreSQL servers.

Opt-in: set ``DISPOSABLE_PG_PLAIN_URL`` (a server with no pgvector) and
``DISPOSABLE_PG_VECTOR_URL`` (a server with pgvector 0.8.0 or later). Each is
the admin URL of a throwaway server; ``docker-compose.test.yml`` at the
repository root starts both. Every test creates its own uniquely named
database and drops it afterwards; no existing database is opened.

D01 missing pgvector, D02 additive and idempotent, D03 model isolation,
D04 disabled retrieval, D05 loss and recovery, plus old-schema data
preservation and privileges.
"""

import os
from contextlib import contextmanager
from uuid import uuid4

import numpy as np
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.database import migrations
from app.database import schema_state as ss
from app.database.memory_vectors import INDEXED_DIMENSIONS
from app.database.repositories import MemoryRepository
from app.database.schema_state import inspect_schema, is_schema_error
from app.memory import production_memory
from app.memory.capability import SEARCH, STORE, MemoryCapability
from app.memory.embeddings import EmbeddedText
from app.memory.production_memory import MemoryManager

PLAIN_URL = os.environ.get("DISPOSABLE_PG_PLAIN_URL")
VECTOR_URL = os.environ.get("DISPOSABLE_PG_VECTOR_URL")

pytestmark = pytest.mark.integration

needs_plain = pytest.mark.skipif(
    not PLAIN_URL, reason="set DISPOSABLE_PG_PLAIN_URL (see docker-compose.test.yml)"
)
needs_vector = pytest.mark.skipif(
    not VECTOR_URL, reason="set DISPOSABLE_PG_VECTOR_URL (see docker-compose.test.yml)"
)

# The schema before the embedding_space and metadata columns existed.
OLD_SCHEMA = """
    CREATE TABLE memory_service_observations (
        id uuid PRIMARY KEY, occurred_at timestamp, service_date varchar(10),
        category varchar(50), source varchar(100), text text, embedding double precision[]
    )
"""


def _admin(url):
    return create_engine(url, poolclass=NullPool, isolation_level="AUTOCOMMIT")


@contextmanager
def fresh_database(admin_url, *, user=None, password=None):
    """A new, uniquely named database on the disposable server; dropped after."""
    name = "cdtest_" + uuid4().hex
    admin = _admin(admin_url)
    with admin.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{name}"'))
    url = make_url(admin_url).set(database=name)
    if user:
        url = url.set(username=user, password=password)
    engine = create_engine(url, poolclass=NullPool)
    try:
        yield engine
    finally:
        engine.dispose()
        with admin.connect() as connection:
            connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


@pytest.fixture
def plain():
    with fresh_database(PLAIN_URL) as engine:
        yield engine


@pytest.fixture
def vector():
    with fresh_database(VECTOR_URL) as engine:
        yield engine


def state_of(engine):
    with engine.connect() as connection:
        return inspect_schema(connection)


def add(session, label, vector_values, space, category="cue"):
    return MemoryRepository(session).add_observation(
        service_date="2026-12-24",
        category=category,
        text=label,
        embedding=[float(v) for v in vector_values],
        embedding_space=space,
        source="integration-test",
    )


def unit(dimension, *leading):
    values = list(leading) + [0.0] * (dimension - len(leading))
    return [float(v) for v in values]


def memory_on(engine, monkeypatch, *, space="nomic:test:768", dimension=768):
    """A MemoryManager whose sessions and catalog reads use ``engine``."""
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    @contextmanager
    def sessions():
        session = factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    class Embedder:
        def embed_with_metadata(self, value, input_type="document"):
            return EmbeddedText(np.array(unit(dimension, 1.0)), space)

        def ready_without_loading(self):
            return True

        def status(self):
            return {}

    monkeypatch.setattr(production_memory, "get_session", sessions)
    monkeypatch.setattr(production_memory, "text_embedder", Embedder())
    gate = MemoryCapability(read_schema=lambda: state_of(engine))
    return MemoryManager(gate), gate


# -- D01: a server without pgvector -------------------------------------------------


@needs_plain
def test_d01_server_without_pgvector_gets_a_working_history(plain, monkeypatch):
    with pytest.raises(migrations.MigrationBlocked) as blocked:
        migrations.migrate(plain)
    assert blocked.value.blocker == "pgvector_not_installed"

    state = state_of(plain)
    assert state.state == ss.MIGRATION_BLOCKED and state.pgvector_available is None
    assert state.core_ready and not state.search_ready
    assert state.versions == (migrations.CORE_VERSION,)

    memory, gate = memory_on(plain, monkeypatch)
    gate.refresh()
    stored = memory.record_observation("cue", "Opening hymn", service_state="hymn")
    assert stored["metadata"] == {"service_state": "hymn", "category": "cue"}
    assert memory.list_services() == [
        {"service_date": stored["service_date"], "observation_count": 1}
    ]
    assert memory.search("hymn") == [] and memory.retrieve_similar_moments("hymn") == []
    assert gate.status()["turned_away"]["search"] == 2, "search was gated, not attempted"


@needs_plain
def test_d01_an_ungated_search_fails_as_a_schema_error_not_an_outage(plain):
    with pytest.raises(migrations.MigrationBlocked):
        migrations.migrate(plain)
    factory = sessionmaker(bind=plain)

    with factory() as session, pytest.raises(Exception) as failure:
        MemoryRepository(session).search(unit(768, 1.0), embedding_space="nomic:test:768")

    assert is_schema_error(failure.value), "the vector type is missing: a schema problem"


@needs_plain
def test_d01_the_blocked_migration_can_be_run_again_and_changes_nothing(plain):
    for _ in range(3):
        with pytest.raises(migrations.MigrationBlocked):
            migrations.migrate(plain)

    assert state_of(plain).versions == (migrations.CORE_VERSION,)


# -- old schema and existing data ---------------------------------------------------


@needs_vector
def test_old_schema_is_upgraded_in_place_and_every_row_is_kept(vector):
    legacy = [(str(uuid4()), f"Legacy cue {n}", unit(256, n + 1.0, 0.5)) for n in range(25)]
    with vector.begin() as connection:
        connection.execute(text(OLD_SCHEMA))
        for row_id, label, values in legacy:
            connection.execute(
                text(
                    "INSERT INTO memory_service_observations VALUES "
                    "(:id, now(), '2026-09-14', 'cue', 'system', :text, :embedding)"
                ),
                {"id": row_id, "text": label, "embedding": values},
            )
    before = state_of(vector)
    assert before.missing_columns == ("embedding_space", "metadata") and not before.core_ready

    assert migrations.migrate(vector) == migrations.VERSION

    with vector.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT id::text, text, embedding, embedding_space, metadata "
                "FROM memory_service_observations ORDER BY text"
            )
        ).all()
    assert len(rows) == 25
    kept = {row[0]: (row[1], [float(v) for v in row[2]]) for row in rows}
    assert kept == {row_id: (label, values) for row_id, label, values in legacy}
    # Legacy vectors are left unlabelled: their model is not known, so no
    # embedding space is invented for them and search cannot return them.
    assert all(row[3] is None and row[4] is None for row in rows)
    assert state_of(vector).state == ss.READY


# -- D02: additive and idempotent ---------------------------------------------------


@needs_vector
def test_d02_migration_twice_is_the_same_as_once(vector):
    assert migrations.migrate(vector) == migrations.VERSION
    with vector.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO memory_service_observations (id, occurred_at, service_date, category, source, text, embedding) "
                "VALUES (gen_random_uuid(), now(), '2026-12-24', 'cue', 'system', 'kept', ARRAY[1.0, 0.0])"
            )
        )
    first = state_of(vector)

    assert migrations.migrate(vector) == migrations.VERSION
    second = state_of(vector)

    assert first.state == second.state == ss.READY
    assert sorted(second.indexes) == sorted(first.indexes) and not second.missing_indexes
    assert second.versions == tuple(sorted([migrations.CORE_VERSION, migrations.VERSION]))
    with vector.connect() as connection:
        assert (
            connection.execute(
                text("SELECT count(*) FROM memory_service_observations")
            ).scalar_one()
            == 1
        )
        definitions = dict(
            connection.execute(
                text(
                    "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'memory_service_observations'"
                )
            ).all()
        )
    for dimension in INDEXED_DIMENSIONS:
        definition = definitions[f"memory_embedding_hnsw_{dimension}"]
        assert "USING hnsw" in definition and f"vector({dimension})" in definition


# -- D03: embeddings isolated by model, version and dimension -------------------------


@needs_vector
def test_d03_search_never_crosses_spaces_dimensions_legacy_or_zero_vectors(vector):
    migrations.migrate(vector)
    factory = sessionmaker(bind=vector, expire_on_commit=False)
    space, other_model, other_version = (
        "nomic:model@rev1:768",
        "voyage:model:768",
        "nomic:model@rev2:768",
    )
    with factory() as session:
        add(session, "closest", unit(768, 1.0, 0.0), space)
        add(session, "middle", unit(768, 0.6, 0.8), space)
        add(session, "orthogonal", unit(768, 0.0, 1.0), space)
        add(session, "opposite", unit(768, -1.0, 0.0), space)
        add(session, "same vector, other model", unit(768, 1.0), other_model)
        add(session, "same vector, other version of the model", unit(768, 1.0), other_version)
        add(session, "same space label, other dimension", unit(256, 1.0), space)
        add(session, "legacy row with no space", unit(768, 1.0), None)
        add(session, "zero vector", [0.0] * 768, space)
        session.commit()

    with factory() as session:
        found = MemoryRepository(session).search(unit(768, 1.0), limit=20, embedding_space=space)

    assert [observation.text for observation, _ in found] == [
        "closest",
        "middle",
        "orthogonal",
        "opposite",
    ]
    assert [round(similarity, 4) for _, similarity in found] == [1.0, 0.6, 0.0, -1.0]


@needs_vector
def test_d03_ranking_matches_a_brute_force_cosine(vector):
    migrations.migrate(vector)
    rng = np.random.default_rng(20261224)
    documents = rng.normal(size=(60, 768))
    query = rng.normal(size=768)
    factory = sessionmaker(bind=vector, expire_on_commit=False)
    with factory() as session:
        for index, values in enumerate(documents):
            add(session, f"doc-{index:02d}", values, "nomic:test:768")
        session.commit()
    cosine = documents @ query / (np.linalg.norm(documents, axis=1) * np.linalg.norm(query))
    expected = [f"doc-{index:02d}" for index in np.argsort(-cosine)[:10]]

    with factory() as session:
        found = MemoryRepository(session).search(
            query.tolist(), limit=10, embedding_space="nomic:test:768"
        )

    assert [observation.text for observation, _ in found] == expected
    assert np.allclose(
        [similarity for _, similarity in found], np.sort(cosine)[::-1][:10], atol=1e-5
    )


@needs_vector
def test_d03_the_search_uses_the_index_for_its_dimension_and_is_time_limited(vector):
    from app.database.memory_vectors import search_sql

    migrations.migrate(vector)
    factory = sessionmaker(bind=vector, expire_on_commit=False)
    with factory() as session:
        for index in range(50):
            add(session, f"doc-{index}", unit(768, 1.0, index / 50.0), "nomic:test:768")
        session.commit()

    literal = "[" + ",".join(str(v) for v in unit(768, 1.0)) + "]"
    with factory() as session:
        session.execute(text("SET LOCAL enable_seqscan = off"))
        plan = "\n".join(
            row[0]
            for row in session.execute(
                text("EXPLAIN " + search_sql(768)),
                {"query": literal, "space": "nomic:test:768", "limit": 5},
            )
        )
        MemoryRepository(session).search(unit(768, 1.0), limit=5, embedding_space="nomic:test:768")
        timeout = session.execute(text("SHOW statement_timeout")).scalar_one()

    assert "memory_embedding_hnsw_768" in plan
    assert timeout == "2s"


# -- privileges -----------------------------------------------------------------------


@needs_vector
def test_a_user_who_may_not_create_the_extension_is_told_so_and_can_finish_later(vector):
    role, password = "cd_limited_" + uuid4().hex[:8], uuid4().hex
    with vector.begin() as connection:
        connection.execute(text(f"CREATE ROLE {role} LOGIN PASSWORD '{password}'"))
        connection.execute(text(f"GRANT CREATE ON SCHEMA public TO {role}"))
    limited = create_engine(vector.url.set(username=role, password=password), poolclass=NullPool)
    try:
        with pytest.raises(migrations.MigrationBlocked) as blocked:
            migrations.migrate(limited)
        assert blocked.value.blocker == "pgvector_no_privilege"
        assert state_of(limited).core_ready, "the relational part was applied as that user"

        with vector.begin() as connection:  # the database owner does the one privileged step
            connection.execute(text("CREATE EXTENSION vector"))

        assert migrations.migrate(limited) == migrations.VERSION
        assert state_of(limited).state == ss.READY
    finally:
        limited.dispose()
        with vector.begin() as connection:
            connection.execute(text(f"DROP OWNED BY {role}"))
            connection.execute(text(f"DROP ROLE {role}"))


# -- D04 / D05: loss and recovery -------------------------------------------------------


@needs_vector
def test_d05_loss_and_recovery_without_a_storm(vector, monkeypatch):
    migrations.migrate(vector)
    memory, gate = memory_on(vector, monkeypatch)
    clock = {"now": 100.0}
    gate._clock = lambda: clock["now"]
    assert memory.record_observation("cue", "before the outage") is not None

    # The server goes away: every session now points at a closed port.
    live_sessions = production_memory.get_session
    dead = create_engine(
        vector.url.set(port=1), poolclass=NullPool, connect_args={"connect_timeout": 1}
    )
    attempts = {"n": 0}

    @contextmanager
    def dead_sessions():
        attempts["n"] += 1
        with sessionmaker(bind=dead)() as session:
            session.execute(text("SELECT 1"))
            yield session

    def dead_catalog():
        attempts["n"] += 1
        with dead.connect() as connection:
            return inspect_schema(connection)

    monkeypatch.setattr(production_memory, "get_session", dead_sessions)
    gate._read_schema = dead_catalog

    lost = [memory.record_observation("cue", f"during the outage {n}") for n in range(40)]
    searches = [memory.retrieve_similar_moments("sermon", query="anything") for _ in range(40)]

    assert lost == [None] * 40 and searches == [[]] * 40
    assert attempts["n"] == 1, "one failed connection for eighty calls"
    assert gate.state == ss.UNAVAILABLE and memory.dropped_writes == 40

    # It comes back. The next call after the wait reads the catalogs and reopens.
    monkeypatch.setattr(production_memory, "get_session", live_sessions)
    gate._read_schema = lambda: state_of(vector)
    clock["now"] += 6

    assert memory.record_observation("cue", "after the outage") is not None
    assert gate.ready and gate.allows(STORE) and gate.allows(SEARCH)
    with vector.connect() as connection:
        texts = (
            connection.execute(
                text("SELECT text FROM memory_service_observations ORDER BY occurred_at")
            )
            .scalars()
            .all()
        )
    assert texts == [
        "before the outage",
        "after the outage",
    ], "nothing written during the outage was claimed or kept"
    dead.dispose()
