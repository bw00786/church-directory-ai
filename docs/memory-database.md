# Memory database: pgvector, migration and degraded operation

Work order WO-CD-2026-12-22, section 10 (WO-MEMORY). This page is for whoever
installs or upgrades the backend's PostgreSQL database, and for a DBA asked to
approve the change on the production PC.

Nothing here was run against the production database. Every command below
was exercised on disposable servers (see [Tests](#tests)); the on-site steps
are listed in [the checklist](#on-site-checklist) and are still to be done.

## What was wrong

The logs showed three errors repeating for the whole service:

- `CREATE EXTENSION vector` failing: the pgvector extension is not installed
  **on the PostgreSQL server**. The `pgvector` Python package in the backend
  is only the client side.
- queries failing on a missing `embedding_space` column;
- queries failing on a missing `vector` SQL type.

The database itself was reachable. The old migration was one transaction that
began with `CREATE EXTENSION vector`, so on a server without pgvector nothing
was applied, not even the columns that need no extension. Every director
cycle then ran the same failing SQL again.

## What changed

1. **The migration is two parts**, each its own transaction.
   - *Relational part* (`20261224_memory_core_v1`): tables, the
     `embedding_space` and `metadata` columns, the ordinary indexes. Needs no
     extension. Applied on any PostgreSQL 14+.
   - *Vector part* (`20261030_memory_structured_metadata_v1`, the existing
     version id): `CREATE EXTENSION IF NOT EXISTS vector` and the HNSW
     indexes. Before running any of it the migration reads the catalogs; if
     the server cannot do it, it stops with the reason and runs no failing SQL.
2. **Memory has a capability state**, read from the catalogs:

   | State | Meaning | History is stored | Similarity search |
   | --- | --- | --- | --- |
   | `unavailable` | the server cannot be reached | no | no |
   | `reachable` | connected, the relational part is not applied yet | no | no |
   | `migration_blocked` | relational part applied; vector part cannot be | yes | no |
   | `ready` | schema, pgvector and indexes in place | yes | yes |

3. **Callers are gated on that state.** While a kind of work is not possible
   it is not attempted: the director gets "no memory" for the cycle, at no
   cost, instead of an exception. The state is re-read on a schedule (5 s
   after a failure, doubling to 5 minutes, with jitter), and by
   `GET /api/memory/status`. One `MEMORY_DEGRADED` event is published when it
   gets worse and one `MEMORY_RESTORED` when it is `ready` again.

   What a failed operation says about the database depends on the error:

   | The error | What happens |
   | --- | --- |
   | schema (undefined table, column, type or function) | `migration_blocked`; that kind of work stops until the migration is applied |
   | connection (refused, timed out, shutting down, too many connections, no answer) | `unavailable`; nothing is attempted |
   | the server ran the statement and failed it (statement timeout, lock, resources) | that kind of work (`store` or `search`) is **paused**; the state stays as it was, and the other kind keeps working |
   | the caller's own data (value too long, constraint) or an error before the statement was sent | this one operation fails; the gate does not move |

   A pause lasts 5 s, then 10, doubling to 5 minutes for as long as that
   statement keeps failing, and starts over at the first operation that
   succeeds. A search that times out on every cycle is therefore tried a
   few times an hour, not once per catalog check. A new kind of problem is
   always checked again after 5 s, however long the previous one lasted.
4. **A write that could not be stored is reported as not stored.**
   `record_observation` returns nothing and the drop is counted
   (`dropped_writes` in the status); `POST /api/memory/observations` answers
   503 instead of 200. Its `category`, `text` and `source` are limited to
   50, 20000 and 100 characters (422 beyond that), so an oversized value is
   refused before it reaches the database. There is no retry queue for
   observations: they are advisory history, and replaying them later with a
   different embedding model available would label them wrongly.
5. **The text embedder is loaded at startup, off the event loop**, with its
   own time limit. The director's retrieval never starts that load itself:
   until the model is warm it searches nothing. A failed load is not retried
   for five minutes.
6. **Connecting and searching are bounded**: `POSTGRES_CONNECT_TIMEOUT_SECONDS`
   (5) and `MEMORY_SEARCH_TIMEOUT_MS` (2000, a `statement_timeout` local to
   the search transaction).

## What the server needs

| Requirement | Detail |
| --- | --- |
| PostgreSQL | 14 or later (the compose files use 15 and 16) |
| pgvector | **0.8.0 or later, installed on the server**; the extension is named `vector` |
| Privilege | `CREATE EXTENSION vector` needs a superuser: in the builds checked (0.8.6) the extension is not marked trusted. The application's user needs no special rights afterwards |
| Disk | the HNSW indexes are built over existing rows; index creation is not concurrent, so run the migration with the backend stopped or in a maintenance window |

Check what a server offers before changing anything (read-only):

```sql
SELECT version();
SELECT name, default_version, installed_version
  FROM pg_available_extensions WHERE name = 'vector';
```

No row from the second query means the extension files are not on the server.

The same, plus what the application has applied, from the backend:

```bash
cd backend
python -m app.database.cli status      # read-only; exit 0 ready, 3 not ready, 1 unreachable
```

```json
{
  "state": "migration_blocked",
  "detail": "the pgvector extension is not installed on the PostgreSQL server (the Python package is not enough); see docs/memory-database.md",
  "blocker": "pgvector_not_installed",
  "server_version": "16.14",
  "pgvector_installed": null,
  "pgvector_available": null,
  "pgvector_minimum": "0.8.0",
  "can_create_extension": true,
  "table": true,
  "missing_columns": [],
  "missing_indexes": ["memory_embedding_hnsw_256", "memory_embedding_hnsw_768",
                      "memory_embedding_hnsw_1024", "memory_embedding_hnsw_1536"],
  "schema_versions": ["20261224_memory_core_v1"],
  "can_store": true,
  "can_search": false
}
```

`blocker` is one of `pgvector_not_installed`, `pgvector_no_privilege`
(installed on the server, but this user may not create the extension: a
superuser runs `CREATE EXTENSION vector;` once in the application's database)
or `pgvector_too_old`.

## Getting pgvector onto the server

Choose one. Both start with the [backup](#backup-and-restore-check).

### A. Install pgvector into the existing Windows PostgreSQL

The extension must be built for the server's major version. pgvector's own
README has the supported Windows procedure (Visual Studio "x64 Native Tools"
prompt, `nmake /F Makefile.win`, `nmake /F Makefile.win install` with
`PGROOT` set to the PostgreSQL directory). Use a release tag of 0.8.0 or
later. It copies files into the PostgreSQL installation and needs an
administrator; it does not change any database until `CREATE EXTENSION` runs.

Then, as a superuser, in the application's database:

```sql
CREATE EXTENSION IF NOT EXISTS vector;
SELECT extversion FROM pg_extension WHERE extname = 'vector';
```

and run the [migration](#running-the-migration).

### B. Move to a PostgreSQL that already has pgvector

`docker-compose.yml` has two database services. The default one, `postgres`
(`postgres:15-alpine`, port 5432), has **no** pgvector. The `pgvector`
service (`pgvector/pgvector:pg15`, port 5433, profile `production`) has it:

```bash
docker compose --profile production up -d pgvector
```

Move the data with the backup and restore below, point `POSTGRES_PORT` (and
host, if it is another machine) at the new server, and run the migration
there. The old server is left untouched, which is the rollback.

## Backup and restore check

Take the backup with the backend stopped, and prove it restores before
relying on it. Sample names; substitute your own host, user and database.

```bash
# 1. Back up (custom format), and confirm the archive lists the table data
pg_dump -h localhost -p 5432 -U church -Fc -d church_production -f church_production.dump
pg_restore --list church_production.dump | grep "TABLE DATA"

# 2. Restore into a scratch database (on the new server for route B)
createdb -h localhost -p 5433 -U church church_restore_check
pg_restore -h localhost -p 5433 -U church -d church_restore_check --no-owner --exit-on-error church_production.dump
```

```sql
-- 3. Run on the original and on the restored copy: the three values must match
SELECT count(*), count(embedding_space),
       md5(string_agg(id::text || text || coalesce(embedding_space, ''), ',' ORDER BY id))
  FROM memory_service_observations;
```

Keep the dump file until the upgraded backend has run a service. It holds
the service history: store it like the database, not in the repository.

This sequence was rehearsed on the disposable servers: 200 rows (100 of them
unlabelled legacy rows) dumped from a server without pgvector, restored into
one with pgvector 0.8.6, migrated; count, labelled count and checksum were
identical at every step and the four HNSW indexes were present afterwards.

## Running the migration

```bash
cd backend
python -m app.database.cli migrate
```

| Exit code | Meaning |
| --- | --- |
| 0 | `schema at 20261030_memory_structured_metadata_v1`: complete |
| 3 | `relational schema applied; vector search blocked (<blocker>): ...` |
| 1 | `migration failed: <the server's own first line>`: nothing was applied |

It is safe to run repeatedly: a second run changes nothing. Two runs at once
are serialized by an advisory lock (the second gives up after five seconds).
The backend runs the same migration at startup when
`DATABASE_MIGRATE_ON_STARTUP=true` (the default) and carries on, degraded,
if it is blocked. `python scripts/migrate_memory_vectors.py` still works and
now exits 3 with the blocker instead of a traceback.

### What happens to existing rows

- Nothing is deleted or rewritten. The migration only adds.
- Rows written before `embedding_space` existed keep it `NULL`. Their
  vectors came from an unknown model, so they are **not** given a label and
  are left out of similarity search. `python scripts/migrate_memory_vectors.py
  --backfill` re-embeds them from their stored text with the configured
  provider (choose `EMBEDDING_PROVIDER` first; it can call a paid API or
  download a model).
- Search compares only vectors of the same space (provider, model and
  dimension). Vectors of equal length from different models never mix, and
  zero vectors are left out.
- HNSW indexes exist for 256, 768, 1024 and 1536 dimensions; other sizes are
  searched exactly, on the server.

## Reading the state while it runs

- `GET /api/memory/status` (needs a login): the state, `detail`, `blocker`,
  `can_store`, `can_search`, `paused` (which statements are failing, or
  null), server and pgvector versions, applied schema
  versions, missing columns and indexes, the embedder's load state,
  `dropped_writes`, `skipped_cold_searches`, `turned_away` and
  `next_check_seconds`. The older keys (`backend`, `ready`,
  `indexed_dimensions`, `pgvector_version`, `spaces`, `error`) are unchanged.
- `GET /health/ready`: a `memory` row, `ok` or `degraded` with a fixed
  sentence (while paused: `memory queries are failing and paused; store
  still works`). No address, user or server message appears there (the
  endpoint needs no login).
- Log lines: `memory search unavailable: the vector migration is blocked` at
  startup, then one line per change of state.

## Settings

| Setting | Default | Purpose |
| --- | --- | --- |
| `POSTGRES_CONNECT_TIMEOUT_SECONDS` | 5 | how long a connection attempt may take |
| `MEMORY_SEARCH_TIMEOUT_MS` | 2000 | server-side limit on one similarity search |
| `EMBEDDING_WARMUP_ON_STARTUP` | true | load the text embedder at startup, off the loop |
| `EMBEDDING_WARMUP_TIMEOUT_SECONDS` | 120 | after this the warm-up is reported `slow` (it keeps loading) |
| `DATABASE_MIGRATE_ON_STARTUP` | true | unchanged |

## Tests

Unit tests (no database): `backend/tests/test_memory_capability.py`, with
the catalog answers of each kind of server supplied by
`tests/_database_fakes.py`. D03 and the search checks need a real pgvector
and are in the integration tests below.

| Id | What is shown |
| --- | --- |
| D01 | missing pgvector, no privilege and too-old pgvector each give their own blocker; the relational part is still applied; no failing SQL is run |
| D02 | the migration applies additively to an old schema and a second run changes nothing |
| D03 | search never crosses embedding spaces or dimensions, leaves out unlabelled legacy rows and zero vectors, ranks like a brute-force cosine, and uses the HNSW index for its dimension |
| D04 | with the gate closed, retrieval and writes touch nothing (200 cycles, no query), and a dropped write is reported as dropped; a search that times out pauses search only and is not an outage; a statement that keeps failing on a healthy server is tried less and less; the caller's own mistake does not close the gate; an oversized observation is refused with 422 |
| D05 | the gate reopens when the server is back or pgvector appears, with one event each way; a new problem is checked after 5 s however long the last one lasted |

Integration tests against real servers, opt-in, each in a database it
creates and drops itself (`backend/tests/test_memory_database_integration.py`):

```bash
docker compose -f docker-compose.test.yml up -d --wait
cd backend
DISPOSABLE_PG_PLAIN_URL=postgresql+psycopg://postgres:disposable@127.0.0.1:55461/postgres \
DISPOSABLE_PG_VECTOR_URL=postgresql+psycopg://postgres:disposable@127.0.0.1:55462/postgres \
  python -m pytest tests/test_memory_database_integration.py
docker compose -f docker-compose.test.yml down
```

`plain` is a stock PostgreSQL 16 (no pgvector); `vector` has pgvector. Both
keep their data in memory, listen on loopback only and use a throwaway
password. They are not for production.

### Before and after, on a server without pgvector

| | Before | After |
| --- | --- | --- |
| Migration | `NotSupportedError - extension "vector" is not available`; nothing applied | relational part applied; `vector search blocked (pgvector_not_installed)`; exit code 3 |
| Listing service history | `ProgrammingError - relation "memory_service_observations" does not exist` | `[]` |
| Status | not available | `migration_blocked`, `can_store: true`, `can_search: false` |
| Director cycle | the same failing SQL every cycle | no query; "no memory" for the cycle |

## Risk and rollback

- The migration adds tables, two nullable columns and indexes. The previous
  backend version ignores them, so going back to it needs no schema change.
- Building HNSW indexes on a populated table takes time and holds a lock on
  writes to that table: run it with the backend stopped.
- To undo route A, `DROP EXTENSION vector` is **not** needed and not
  advised (it would drop the indexes while a backend may be using them);
  stop the backend, restore the dump if data is in doubt, start the previous
  version.
- To undo route B, point `POSTGRES_PORT`/`POSTGRES_HOST` back at the
  original server, which was not modified.
- Restoring from the dump replaces everything recorded since it was taken.

## On-site checklist

To be done with the DBA or whoever administers the production PC. Not done
as part of this change.

1. Record `SELECT version()` and the `pg_available_extensions` row.
2. Run `python -m app.database.cli status` and keep the output.
3. Stop the backend. Take the backup; run the restore check; record the
   three values from both databases.
4. Install pgvector (route A) or bring up the pgvector server and restore
   into it (route B).
5. Run `python -m app.database.cli migrate`; expect exit code 0. Run it a
   second time; expect the same line and exit code 0.
6. Run `status`; expect `ready`, no missing columns or indexes.
7. Repeat the count-and-checksum query; expect the values from step 3.
8. Start the backend. `GET /api/memory/status` shows `ready`;
   `GET /health/ready` shows the `memory` row `ok`.
9. Read-only check: `GET /api/memory/search?q=<a phrase from a past service>`
   returns results or an empty list, not an error.
10. Rollback rehearsal: restore the dump into a scratch database and confirm
    the values again. Drop the scratch database.

## Known limits

- Observations that could not be stored during an outage are lost; they are
  counted, not queued.
- While the state is `migration_blocked` the director runs without
  retrieved memory. Its decisions do not depend on it.
- The state is re-read on a schedule, so recovery is noticed within the
  current retry interval (at most five minutes), or at once when
  `/api/memory/status` is requested.
- Unlabelled legacy rows stay out of search until someone runs the backfill.
- A driver error the classification does not recognise is treated as that
  one operation failing (counted in the log as not an outage). If the
  server really is down, the next operation's connection error closes the
  gate.
