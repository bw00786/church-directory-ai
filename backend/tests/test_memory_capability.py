"""WO-MEMORY without a database: what the server offers, the two-part
migration, the gate in front of memory, and the embedder's warm-up.

D01 missing pgvector, D02 additive and idempotent, D04 retrieval disabled
without an exception storm, D05 recovery. The same cases run against real
disposable servers in test_memory_database_integration.py.
"""

import asyncio
import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import pytest
from _database_fakes import FakeDatabase

from app.config import settings
from app.database import cli, migrations
from app.database import schema_state as ss
from app.database.schema_state import SchemaState, inspect_schema
from app.health import registry
from app.memory import capability as capability_module
from app.memory import embeddings, production_memory, warmup
from app.memory.capability import SEARCH, STORE, MemoryCapability
from app.memory.embeddings import EmbeddedText, TextEmbedder, _NomicTextEmbedder
from app.memory.production_memory import MemoryManager

CORE = frozenset({"id", "text", "embedding", "embedding_space", "metadata"})
ALL_INDEXES = tuple(f"memory_embedding_hnsw_{d}" for d in (256, 768, 1024, 1536))


def migrated(database: FakeDatabase):
    with patch.object(migrations.Base.metadata, "create_all", side_effect=database.create_all):
        return migrations.migrate(database)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def bus(monkeypatch):
    events = []
    monkeypatch.setattr(capability_module.event_bus, "publish", events.append)
    return events


@pytest.fixture(autouse=True)
def steady_jitter(monkeypatch):
    monkeypatch.setattr(capability_module, "jittered", lambda delay, fraction: delay)


# -- what the server offers -------------------------------------------------------


@pytest.mark.parametrize(
    "facts, blocker",
    [
        (dict(pgvector_installed="0.8.1"), None),
        (dict(pgvector_available="0.8.1", can_create_extension=True), None),
        (dict(), ss.BLOCKER_NOT_INSTALLED),
        (dict(pgvector_available="0.8.1", can_create_extension=False), ss.BLOCKER_NO_PRIVILEGE),
        (dict(pgvector_installed="0.7.4", pgvector_available="0.8.1"), ss.BLOCKER_TOO_OLD),
        (dict(pgvector_available="0.5.0", can_create_extension=True), ss.BLOCKER_TOO_OLD),
    ],
)
def test_d01_why_the_vector_part_cannot_be_applied(facts, blocker):
    assert SchemaState(**facts).vector_blocker == blocker


def test_the_four_states():
    core = dict(has_table=True, columns=CORE)
    assert SchemaState(**core).state == ss.MIGRATION_BLOCKED
    assert SchemaState(pgvector_available="0.8.1", can_create_extension=True).state == ss.REACHABLE
    no_indexes = SchemaState(**core, pgvector_installed="0.8.1")
    assert no_indexes.state == ss.REACHABLE and no_indexes.search_ready
    ready = SchemaState(**core, pgvector_installed="0.8.1", indexes=ALL_INDEXES)
    assert ready.state == ss.READY and not ready.missing_indexes


def test_without_pgvector_history_is_still_possible():
    state = SchemaState(has_table=True, columns=CORE)

    assert state.core_ready and not state.search_ready
    report = state.as_dict()
    assert report["can_store"] is True and report["can_search"] is False
    assert report["blocker"] == "pgvector_not_installed"
    assert "Python package is not enough" in report["detail"]


def test_an_old_schema_reports_the_columns_it_lacks():
    state = SchemaState(has_table=True, columns=frozenset({"id", "text", "embedding"}))

    assert state.missing_columns == ("embedding_space", "metadata")
    assert not state.core_ready


def test_the_inspection_only_reads():
    database = FakeDatabase(installed="0.8.1", has_table=True, columns=CORE, versions=["v1"])

    state = inspect_schema(database)

    assert state.pgvector_installed == "0.8.1" and state.versions == ("v1",)
    assert all(sql.startswith("SELECT") for sql in database.sql())


@pytest.mark.parametrize(
    "trusted, superuser, can_create, expected",
    [
        (True, False, True, True),
        (True, False, False, False),
        (False, False, True, False),
        (False, True, False, True),
    ],
)
def test_who_may_create_the_extension(trusted, superuser, can_create, expected):
    database = FakeDatabase(trusted=trusted, superuser=superuser, can_create=can_create)

    assert inspect_schema(database).can_create_extension is expected


@pytest.mark.parametrize(
    "version, expected",
    [("0.8.1", (0, 8, 1)), ("0.10", (0, 10)), ("", ()), (None, ()), ("0.8.0-dev", (0, 8, 0))],
)
def test_version_numbers_are_compared_as_numbers(version, expected):
    assert ss.version_tuple(version) == expected
    assert ss.version_tuple("0.10.0") > ss.version_tuple("0.8.0")


def test_schema_errors_are_told_from_outages():
    def error(sqlstate):
        return SimpleNamespace(orig=SimpleNamespace(sqlstate=sqlstate))

    assert ss.is_schema_error(error("42703"))  # undefined column (embedding_space)
    assert ss.is_schema_error(error("42704"))  # undefined object (type vector)
    assert not ss.is_schema_error(error("08006"))  # connection failure
    assert not ss.is_schema_error(RuntimeError("anything else"))


# -- the migration ------------------------------------------------------------------


def test_d01_missing_pgvector_still_applies_the_relational_schema():
    database = FakeDatabase(available=None)

    with pytest.raises(migrations.MigrationBlocked) as blocked:
        migrated(database)

    assert blocked.value.blocker == "pgvector_not_installed"
    core, vectors = database.committed[0], database.sql()
    assert any("ADD COLUMN IF NOT EXISTS embedding_space" in sql for sql in core)
    assert any("ADD COLUMN IF NOT EXISTS metadata" in sql for sql in core)
    assert database.versions == [migrations.CORE_VERSION]
    # Nothing that fails was sent, and nothing vector-shaped was attempted.
    assert not any("CREATE EXTENSION" in sql or "USING hnsw" in sql for sql in vectors)
    assert inspect_schema(database).core_ready


def test_d01_no_privilege_is_its_own_answer():
    database = FakeDatabase(available="0.8.1", trusted=False, superuser=False)

    with pytest.raises(migrations.MigrationBlocked) as blocked:
        migrated(database)

    assert blocked.value.blocker == "pgvector_no_privilege"
    assert "CREATE EXTENSION vector" in str(blocked.value)
    assert not any(sql.startswith("CREATE EXTENSION") for sql in database.sql())


def test_d02_the_migration_is_additive_and_can_run_twice():
    database = FakeDatabase(available="0.8.1")

    assert migrated(database) == migrations.VERSION
    first = inspect_schema(database)
    assert migrated(database) == migrations.VERSION

    assert first.state == ss.READY
    assert sorted(database.versions) == sorted([migrations.CORE_VERSION, migrations.VERSION])
    destructive = ("DROP ", "TRUNCATE ", "DELETE ", "UPDATE ", "ALTER COLUMN", "RENAME")
    assert not any(word in sql for sql in database.sql() for word in destructive)
    creates = [sql for sql in database.sql() if sql.startswith(("CREATE", "ALTER"))]
    assert all("IF NOT EXISTS" in sql for sql in creates)


def test_d02_each_part_is_its_own_transaction():
    database = FakeDatabase(available="0.8.1")

    migrated(database)

    assert database.transactions == 2
    assert all("pg_advisory_xact_lock" in " ".join(part) for part in database.committed)


def test_d05_once_pgvector_is_installed_the_same_command_finishes_the_job():
    database = FakeDatabase(available=None)
    with pytest.raises(migrations.MigrationBlocked):
        migrated(database)

    database.available = "0.8.1"  # the DBA installed the extension on the server

    assert migrated(database) == migrations.VERSION
    assert inspect_schema(database).state == ss.READY


# -- the command line ---------------------------------------------------------------


def test_cli_migrate_says_what_is_blocked_and_exits_3(monkeypatch, capsys):
    def blocked():
        raise migrations.MigrationBlocked("pgvector_not_installed")

    monkeypatch.setattr(cli, "migrate", blocked)

    assert cli.main(["cli", "migrate"]) == 3
    out = capsys.readouterr().out
    assert "relational schema applied" in out and "pgvector_not_installed" in out


def test_d01_the_older_migration_script_reports_blocked_and_embeds_nothing(monkeypatch, capsys):
    from scripts import migrate_memory_vectors as script

    def blocked(engine):
        raise migrations.MigrationBlocked("pgvector_not_installed")

    monkeypatch.setattr(script, "migrate", blocked)
    monkeypatch.setattr(script, "backfill", Mock(side_effect=AssertionError("re-embedded")))

    assert script.main(["--backfill"]) == 3
    report = json.loads(capsys.readouterr().out)
    assert report["migration"] == "blocked" and report["blocker"] == "pgvector_not_installed"


def test_cli_migrate_failure_shows_the_servers_line_not_the_statement(monkeypatch, capsys):
    class Failure(Exception):
        orig = Exception(
            'connection to server at "db.example" failed: FATAL: no such database\nmore'
        )

        def __str__(self):
            return (
                "(psycopg.OperationalError) ... [SQL: SELECT secret] [parameters: {'p': 'hunter2'}]"
            )

    def fail():
        raise Failure()

    monkeypatch.setattr(cli, "migrate", fail)

    assert cli.main(["cli", "migrate"]) == 1
    err = capsys.readouterr().err
    assert "FATAL: no such database" in err
    assert "hunter2" not in err and "SELECT secret" not in err


def test_cli_status_is_read_only_json(monkeypatch, capsys):
    monkeypatch.setattr(cli, "status", lambda: SchemaState(has_table=True, columns=CORE).as_dict())

    assert cli.main(["cli", "status"]) == 3
    report = json.loads(capsys.readouterr().out)
    assert report["state"] == "migration_blocked" and report["can_store"] is True


def test_cli_status_when_the_server_is_down(monkeypatch, capsys):
    def down():
        raise ConnectionError("refused")

    monkeypatch.setattr(cli, "status", down)

    assert cli.main(["cli", "status"]) == 1
    assert json.loads(capsys.readouterr().out)["state"] == "unavailable"


def test_cli_rejects_other_commands(capsys):
    assert cli.main(["cli", "drop"]) == 2


# -- the gate -----------------------------------------------------------------------


def test_until_told_otherwise_everything_is_allowed():
    gate = MemoryCapability(read_schema=Mock(side_effect=AssertionError("not asked")))

    assert gate.allows(STORE) and gate.allows(SEARCH)
    assert gate.status()["state"] == "unknown"


def test_d04_a_failure_closes_the_gate_and_later_calls_touch_nothing(bus):
    clock, read = Clock(), Mock()
    gate = MemoryCapability(read_schema=read, clock=clock)

    gate.note_failure(ConnectionError("refused"), SEARCH)

    for _ in range(200):  # a director cycle every few seconds for a long outage
        assert not gate.allows(SEARCH) and not gate.allows(STORE)
    read.assert_not_called()
    assert gate.status()["turned_away"] == {"store": 200, "search": 200}
    assert [event["event"] for event in bus] == ["MEMORY_DEGRADED"], "one notice for the outage"
    assert gate.state == "unavailable"
    assert gate.detail == "database error: ConnectionError", "the kind of error, not its text"


def test_d04_the_wait_between_checks_doubles_to_five_minutes(bus):
    clock = Clock()
    read = Mock(side_effect=ConnectionError("refused"))
    gate = MemoryCapability(read_schema=read, clock=clock)
    gate.note_failure(ConnectionError("refused"), STORE)

    waits = []
    for _ in range(9):
        waits.append(gate.status()["next_check_seconds"])
        clock.now += waits[-1]
        assert not gate.allows(STORE)  # this call does the one check that is due

    assert waits == [5.0, 10.0, 20.0, 40.0, 80.0, 160.0, 300.0, 300.0, 300.0]
    assert read.call_count == 9
    assert len(bus) == 1, "still one notice"


def test_d04_a_missing_schema_for_search_leaves_history_open(bus):
    gate = MemoryCapability(read_schema=Mock())
    undefined_type = SimpleNamespace(orig=SimpleNamespace(sqlstate="42704"))

    gate.note_failure(undefined_type, SEARCH)

    assert gate.allows(STORE) and not gate.allows(SEARCH)
    assert gate.state == "migration_blocked"
    assert bus[0]["payload"]["can_store"] is True and bus[0]["payload"]["can_search"] is False


def test_d05_the_gate_reopens_from_the_catalogs_and_says_so_once(bus):
    clock = Clock()
    answers = [
        SchemaState(has_table=True, columns=CORE),  # pgvector still missing
        SchemaState(has_table=True, columns=CORE, pgvector_installed="0.8.1", indexes=ALL_INDEXES),
    ]
    gate = MemoryCapability(read_schema=Mock(side_effect=answers), clock=clock)
    gate.note_failure(ConnectionError("refused"), STORE)

    clock.now += 5
    assert gate.allows(STORE), "the server is back; history works"
    assert not gate.allows(SEARCH) and gate.blocker == "pgvector_not_installed"

    clock.now += 10
    assert gate.allows(SEARCH)

    assert gate.ready and gate.status()["next_check_seconds"] is None
    assert [event["event"] for event in bus] == [
        "MEMORY_DEGRADED",
        "MEMORY_DEGRADED",
        "MEMORY_RESTORED",
    ]
    assert bus[1]["payload"]["blocker"] == "pgvector_not_installed"


def _db_error(sqlstate):
    """What SQLAlchemy raises for a statement the server answered with an error."""
    error = RuntimeError("statement failed on db.internal.example")
    error.orig = SimpleNamespace(sqlstate=sqlstate)
    return error


READY_SCHEMA = SchemaState(
    has_table=True, columns=CORE, pgvector_installed="0.8.1", indexes=ALL_INDEXES
)


def test_d04_a_search_that_times_out_pauses_search_only_and_is_not_an_outage(bus):
    clock, read = Clock(), Mock(return_value=READY_SCHEMA)
    gate = MemoryCapability(read_schema=read, clock=clock)
    gate.note_schema(READY_SCHEMA)

    gate.note_failure(_db_error("57014"), SEARCH)  # statement_timeout

    assert gate.state == "ready", "the server answered: it is not unreachable"
    assert gate.allows(STORE) and not gate.allows(SEARCH)
    status = gate.status()
    assert status["paused"] == "search statements are failing (RuntimeError)"
    assert status["can_store"] is True and status["next_check_seconds"] == 5.0
    assert "db.internal.example" not in json.dumps(status)
    read.assert_not_called()


def test_d04_a_statement_that_keeps_failing_on_a_healthy_server_is_tried_less_and_less(bus):
    clock, read = Clock(), Mock(return_value=READY_SCHEMA)
    gate = MemoryCapability(read_schema=read, clock=clock)
    gate.note_schema(READY_SCHEMA)

    waits = []
    for _ in range(8):
        gate.note_failure(_db_error("57014"), SEARCH)
        waits.append(gate.status()["next_check_seconds"])
        clock.now += waits[-1]
        assert gate.allows(SEARCH), "the catalogs look fine, so one more try is allowed"

    assert waits == [5.0, 10.0, 20.0, 40.0, 80.0, 160.0, 300.0, 300.0]
    assert read.call_count == 8, "one catalog read per wait, not one per director cycle"

    gate.note_success()
    gate.note_failure(_db_error("57014"), SEARCH)
    assert gate.status()["next_check_seconds"] == 5.0, "a success starts the wait over"


@pytest.mark.parametrize(
    "error",
    [_db_error("22001"), _db_error("23505"), ValueError("bad vector"), KeyError("embedding")],
    ids=["value too long", "unique violation", "caller bug", "missing key"],
)
def test_d04_the_callers_own_mistake_does_not_close_the_gate(bus, error):
    gate = MemoryCapability(read_schema=Mock(side_effect=AssertionError("not asked")))
    gate.note_schema(READY_SCHEMA)
    bus.clear()

    for _ in range(20):
        gate.note_failure(error, STORE)

    assert gate.ready and gate.allows(STORE) and gate.allows(SEARCH)
    assert gate.not_counted_as_outage == 20 and gate.status()["paused"] is None
    assert bus == [], "nothing to tell the operator about the database"


@pytest.mark.parametrize(
    "error, state",
    [
        (_db_error("08006"), "unavailable"),
        (_db_error("57P01"), "unavailable"),
        (_db_error("53300"), "unavailable"),
        (_db_error(None), "unavailable"),
        (TimeoutError(), "unavailable"),
        (_db_error("42P01"), "migration_blocked"),
        (_db_error("42883"), "migration_blocked"),
    ],
    ids=[
        "connection failure",
        "admin shutdown",
        "too many connections",
        "no answer",
        "timeout",
        "undefined table",
        "undefined function",
    ],
)
def test_d04_errors_are_sorted_by_what_they_say_about_the_database(bus, error, state):
    gate = MemoryCapability(read_schema=Mock())

    gate.note_failure(error, SEARCH)

    assert gate.state == state and not gate.allows(SEARCH)


def test_d05_a_new_problem_is_checked_soon_however_long_the_last_one_lasted(bus):
    clock = Clock()
    blocked = SchemaState(has_table=True, columns=CORE)  # no pgvector, for a long time
    gate = MemoryCapability(read_schema=Mock(return_value=blocked), clock=clock)
    gate.note_schema(blocked)
    for _ in range(8):
        clock.now += gate.status()["next_check_seconds"]
        gate.allows(SEARCH)
    assert gate.status()["next_check_seconds"] == 300.0

    gate.note_failure(ConnectionError("refused"), STORE)

    assert gate.state == "unavailable" and gate.status()["next_check_seconds"] == 5.0


def test_only_one_caller_checks_at_a_time():
    clock = Clock()
    gate = MemoryCapability(read_schema=Mock(), clock=clock)
    gate.note_failure(ConnectionError("refused"), STORE)
    clock.now += 5

    assert gate._due() is True
    assert gate._due() is False, "a second caller does not start a second check"


# -- the manager behind the gate ----------------------------------------------------


@pytest.fixture
def manager(monkeypatch, bus):
    session = Mock()
    embedder = Mock()
    embedder.embed_with_metadata.return_value = EmbeddedText(np.array([1.0, 0.0]), "nomic:test:2")
    embedder.ready_without_loading.return_value = True
    embedder.status.return_value = {}
    repository = Mock()
    repository.search.return_value = []
    monkeypatch.setattr(production_memory, "text_embedder", embedder)
    monkeypatch.setattr(production_memory, "get_session", lambda: nullcontext(session))
    monkeypatch.setattr(production_memory, "MemoryRepository", Mock(return_value=repository))
    gate = MemoryCapability(read_schema=Mock(), clock=Clock())
    return SimpleNamespace(
        memory=MemoryManager(gate),
        gate=gate,
        embedder=embedder,
        repository=repository,
        session=session,
    )


def test_d04_no_repeated_failing_sql_in_the_director_loop(manager):
    undefined_type = type(
        "ProgrammingError", (Exception,), {"orig": SimpleNamespace(sqlstate="42704")}
    )
    manager.repository.search.side_effect = undefined_type("type vector does not exist")

    results = [
        manager.memory.retrieve_similar_moments("sermon", query="pastor preaching")
        for _ in range(100)
    ]

    assert results == [[]] * 100
    assert (
        manager.repository.search.call_count == 1
    ), "the failing statement ran once, not every cycle"
    assert (
        manager.embedder.embed_with_metadata.call_count == 1
    ), "and nothing is embedded for a closed gate"


def test_d04_a_write_that_cannot_land_is_reported_as_not_stored(manager):
    manager.gate.note_failure(ConnectionError("refused"), STORE)

    stored = manager.memory.record_observation("cue", "Opening hymn")

    assert stored is None, "None means not stored; nothing is queued"
    assert manager.memory.dropped_writes == 1
    manager.embedder.embed_with_metadata.assert_not_called()
    manager.repository.add_observation.assert_not_called()


def test_d04_history_is_recorded_while_search_is_blocked(manager):
    manager.gate.note_schema(SchemaState(has_table=True, columns=CORE))  # no pgvector
    manager.repository.add_observation.return_value = SimpleNamespace(
        id="1",
        occurred_at=SimpleNamespace(isoformat=lambda: "t"),
        service_date="2026-12-24",
        category="cue",
        source="system",
        text="Opening hymn",
        embedding_space="nomic:test:2",
        meta=None,
    )

    assert manager.memory.record_observation("cue", "Opening hymn")["text"] == "Opening hymn"
    assert manager.memory.search("hymn") == []
    assert manager.memory.retrieve_similar_moments("sermon") == []
    manager.repository.search.assert_not_called()


def test_a_failed_write_closes_the_gate_and_counts_the_loss(manager):
    manager.repository.add_observation.side_effect = ConnectionError("server closed the connection")

    assert manager.memory.record_observation("cue", "one") is None
    assert manager.memory.record_observation("cue", "two") is None

    assert manager.repository.add_observation.call_count == 1
    assert manager.memory.dropped_writes == 2


def test_an_embedding_failure_is_not_a_database_outage(manager):
    manager.embedder.embed_with_metadata.side_effect = ValueError("Unknown embedding provider: x")

    assert manager.memory.record_observation("cue", "one") is None
    assert manager.memory.search("anything") == []

    assert manager.gate.allows(STORE) and manager.gate.allows(SEARCH)
    assert manager.gate.failures == 0


def test_the_director_never_waits_for_the_embedding_model_to_load(manager):
    manager.embedder.ready_without_loading.return_value = False

    assert manager.memory.retrieve_similar_moments("sermon", query="anything") == []

    manager.embedder.embed_with_metadata.assert_not_called()
    assert manager.memory.skipped_cold_searches == 1


def test_status_reports_the_state_and_what_was_lost(manager, monkeypatch):
    manager.gate._read_schema = Mock(
        return_value=SchemaState(has_table=True, columns=CORE, server_version="16.4")
    )
    manager.session.execute.return_value.mappings.return_value.all.return_value = [
        {"embedding_space": None, "dimensions": 256, "records": 12},
        {"embedding_space": "nomic:test:768", "dimensions": 768, "records": 3},
    ]

    status = manager.memory.retrieval_status()

    assert status["ready"] is False and status["state"] == "migration_blocked"
    assert status["blocker"] == "pgvector_not_installed"
    assert status["can_store"] is True and status["can_search"] is False
    assert status["server_version"] == "16.4" and status["pgvector_version"] is None
    assert status["spaces"][0] == {"embedding_space": None, "dimensions": 256, "records": 12}
    assert "error" in status and status["backend"] == "pgvector"


def test_status_when_the_server_is_down(manager):
    manager.gate._read_schema = Mock(side_effect=ConnectionError("refused at db.internal.example"))

    status = manager.memory.retrieval_status()

    assert status["state"] == "unavailable" and status["spaces"] == []
    assert "db.internal.example" not in json.dumps(status)


# -- readiness ----------------------------------------------------------------------


def test_readiness_row_for_memory(monkeypatch):
    gate = MemoryCapability(read_schema=Mock())
    monkeypatch.setattr(capability_module, "memory_capability", gate)

    assert registry._memory()["detail"] == "not checked yet"

    gate.note_schema(SchemaState(has_table=True, columns=CORE))
    row = registry._memory()
    assert row["status"] == "degraded" and row["blocker"] == "pgvector_not_installed"
    assert row["detail"] == (
        "history is recorded; similarity search is off: pgvector is not installed on the database server"
    )

    gate.note_failure(ConnectionError("refused at 192.0.2.60"), STORE)
    row = registry._memory()
    assert row["detail"] == "nothing is recorded: the database cannot be reached"
    assert "192.0.2.60" not in json.dumps(row)

    gate.note_schema(
        SchemaState(has_table=True, columns=CORE, pgvector_installed="0.8.1", indexes=ALL_INDEXES)
    )
    assert registry._memory()["status"] == "ok"

    gate.note_failure(_db_error("57014"), SEARCH)
    row = registry._memory()
    assert row["status"] == "degraded" and row["state"] == "ready"
    assert row["detail"] == "memory queries are failing and paused; store still works"
    assert "db.internal.example" not in json.dumps(row)

    gate.note_schema(READY_SCHEMA)
    assert registry._memory()["status"] == "ok"


# -- the embedder -------------------------------------------------------------------


@pytest.fixture
def cold_nomic(monkeypatch):
    monkeypatch.setattr(_NomicTextEmbedder, "_model", None)
    monkeypatch.setattr(_NomicTextEmbedder, "_failed_at", None)
    monkeypatch.setattr(settings, "embedding_provider", "nomic")


def test_a_failed_model_load_is_not_retried_on_every_call(cold_nomic, monkeypatch):
    loads = []

    def failing_import(*args, **kwargs):
        loads.append(1)
        raise ImportError("sentence_transformers is not installed")

    monkeypatch.setitem(
        __import__("sys").modules,
        "sentence_transformers",
        SimpleNamespace(SentenceTransformer=failing_import),
    )
    embedder = TextEmbedder()
    warnings = []
    monkeypatch.setattr(embeddings.logger, "warning", lambda *a, **k: warnings.append(a))

    spaces = {embedder.embed_with_metadata(f"line {n}").space for n in range(50)}

    assert spaces == {"hashed:crc32-logtf-v1:256"}
    assert len(loads) == 1, "one load attempt, then the hashed tier until the retry time"
    assert len(warnings) <= 2, "not one warning per call"
    assert embedder.status()["local_model"] == "failed"


def test_the_director_asks_before_paying_for_a_cold_load(cold_nomic, monkeypatch):
    embedder = TextEmbedder()
    assert embedder.ready_without_loading() is False

    monkeypatch.setattr(_NomicTextEmbedder, "_model", SimpleNamespace())
    assert embedder.ready_without_loading() is True

    monkeypatch.setattr(_NomicTextEmbedder, "_model", None)
    monkeypatch.setattr(settings, "embedding_provider", "hashed")
    assert embedder.ready_without_loading() is True


async def test_warm_up_runs_off_the_loop_with_its_own_limit(monkeypatch):
    import threading
    import time

    release = threading.Event()

    def slow_load():
        release.wait(5)
        return "nomic:test:768"

    monkeypatch.setattr(warmup.text_embedder, "warm", slow_load)
    monkeypatch.setattr(settings, "embedding_warmup_timeout_seconds", 0.05)
    job = warmup.MemoryWarmup()
    started = time.monotonic()

    ticks = 0

    async def loop_stays_free():
        nonlocal ticks
        while job.state in ("not_started", "warming"):
            ticks += 1
            await asyncio.sleep(0.005)

    state, _ = await asyncio.gather(job.run(), loop_stays_free())
    release.set()

    assert state == "slow" and time.monotonic() - started < 1
    assert ticks >= 3, "the event loop kept running while the model loaded"


async def test_warm_up_success_and_failure(monkeypatch):
    monkeypatch.setattr(warmup.text_embedder, "warm", lambda: "nomic:test:768")
    job = warmup.MemoryWarmup()
    assert await job.run() == "warm" and job.status()["seconds"] is not None

    def broken():
        raise RuntimeError("no model")

    monkeypatch.setattr(warmup.text_embedder, "warm", broken)
    assert await warmup.MemoryWarmup().run() == "failed"


async def test_warm_up_can_be_turned_off(monkeypatch):
    monkeypatch.setattr(settings, "embedding_warmup_on_startup", False)
    job = warmup.MemoryWarmup()

    await job.start()

    assert job.state == "not_started" and job._task is None


# -- the API never answers 200 for a write that did not happen ----------------------


def test_recording_an_observation_that_was_not_stored_is_a_503_not_a_200():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api import memory as memory_api
    from app.dependencies import get_memory_manager

    answers = [None, {"id": "1", "category": "note", "text": "kept"}]
    api = FastAPI()
    api.include_router(memory_api.router)
    api.dependency_overrides[get_memory_manager] = lambda: Mock(
        record_observation=lambda *a: answers.pop(0)
    )
    http = TestClient(api)

    dropped = http.post("/api/memory/observations", json={"category": "note", "text": "lost"})
    stored = http.post("/api/memory/observations", json={"category": "note", "text": "kept"})

    assert dropped.status_code == 503 and "not stored" in dropped.json()["detail"]
    assert stored.status_code == 200 and stored.json()["text"] == "kept"


@pytest.mark.parametrize(
    "body",
    [
        {"category": "note", "text": "x" * 20001},
        {"category": "c" * 51, "text": "fine"},
        {"category": "note", "text": "fine", "source": "s" * 101},
    ],
    ids=["text", "category", "source"],
)
def test_an_observation_too_long_to_store_is_refused_before_the_database_sees_it(body):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api import memory as memory_api
    from app.dependencies import get_memory_manager

    manager = Mock()
    api = FastAPI()
    api.include_router(memory_api.router)
    api.dependency_overrides[get_memory_manager] = lambda: manager

    response = TestClient(api).post("/api/memory/observations", json=body)

    assert response.status_code == 422
    manager.record_observation.assert_not_called()
