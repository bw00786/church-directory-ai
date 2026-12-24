"""Schema management entry point.

``python -m app.database.cli migrate``
    Runs the additive migrations in :mod:`app.database.migrations` against
    the configured PostgreSQL database. Safe to run repeatedly; also executed
    at backend startup when ``DATABASE_MIGRATE_ON_STARTUP`` is true. Exit
    code 0 when the schema is complete, 3 when the relational part was
    applied and the vector part is blocked by the server (pgvector missing,
    too old, or no privilege), 1 when the database could not be reached.

``python -m app.database.cli status``
    Read-only. Prints what the server offers and what has been applied, as
    JSON. Changes nothing. Exit code 0 when ready, 3 otherwise, 1 when the
    database could not be reached.
"""

from __future__ import annotations

import json
import sys

USAGE = "usage: python -m app.database.cli [migrate|status]"


def migrate() -> str:
    from app.database.connection import _engine
    from app.database.migrations import migrate as run

    return run(_engine)


def status() -> dict:
    """Catalog queries only; nothing is created or changed."""
    from app.database.connection import _engine
    from app.database.schema_state import inspect_schema

    with _engine.connect() as connection:
        return inspect_schema(connection).as_dict()


def _reason(error: Exception) -> str:
    """The server's own first line (it names the host and the user, never the
    password), without SQLAlchemy's echo of the statement and its parameters."""
    original = getattr(error, "orig", None)
    lines = str(original).strip().splitlines() if original is not None else []
    return f"{type(error).__name__}: {lines[0]}" if lines else type(error).__name__


def _run_migrate() -> int:
    from app.database.migrations import MigrationBlocked

    try:
        version = migrate()
    except MigrationBlocked as blocked:
        print(f"relational schema applied; vector search blocked ({blocked.blocker}): {blocked}")
        return 3
    except Exception as error:  # noqa: BLE001
        print(f"migration failed: {_reason(error)}", file=sys.stderr)
        return 1
    print(f"schema at {version}")
    return 0


def _run_status() -> int:
    from app.database.schema_state import READY

    try:
        report = status()
    except Exception as error:  # noqa: BLE001
        print(json.dumps({"state": "unavailable", "detail": f"cannot reach the database: {_reason(error)}"}))
        return 1
    print(json.dumps(report, indent=2))
    return 0 if report["state"] == READY else 3


COMMANDS = {"migrate": _run_migrate, "status": _run_status}


def main(argv: list[str]) -> int:
    command = argv[1] if len(argv) > 1 else "migrate"
    if command not in COMMANDS:
        print(f"unknown command {command!r}; {USAGE}", file=sys.stderr)
        return 2
    return COMMANDS[command]()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
