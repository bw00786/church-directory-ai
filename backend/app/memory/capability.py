"""What production memory can do right now, and a gate in front of it.

The director asks memory for context on every cycle and several components
write to it as they work. When the database is down, or its schema lacks what
a query needs, each of those calls used to run the failing statement again
and log a traceback. The gate makes that one statement and one log line per
outage:

* until told otherwise, everything is allowed (state ``unknown``);
* a failure closes the gate for the kind of work that failed (``store`` for
  writes and history, ``search`` for similarity search);
* while closed, calls return at once, are counted, and touch nothing;
* after a wait that doubles from 5 s to 5 minutes, the next call re-reads the
  catalogs (never the failing statement) and reopens the gate if it can.

A call the gate turned away has not been persisted, and the caller is told
so: nothing is queued for later.
"""

from __future__ import annotations

import threading
import time
from typing import Callable, Optional

from app.database.schema_state import (
    MIGRATION_BLOCKED,
    READY,
    UNAVAILABLE,
    SchemaState,
    inspect_schema,
    is_schema_error,
)
from app.events.bus import event_bus
from app.logging_config import get_logger
from app.services.timing import jittered

logger = get_logger(__name__)

UNKNOWN = "unknown"
STORE = "store"
SEARCH = "search"

RETRY_INITIAL_SECONDS = 5.0
RETRY_MAX_SECONDS = 300.0
RETRY_JITTER = 0.2


def _read_schema() -> SchemaState:
    from app.database.connection import _engine

    with _engine.connect() as connection:
        return inspect_schema(connection)


class MemoryCapability:
    def __init__(
        self,
        read_schema: Callable[[], SchemaState] = _read_schema,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._read_schema = read_schema
        self._clock = clock
        self._lock = threading.Lock()
        self.state = UNKNOWN
        self.detail = "not checked yet"
        self.blocker: Optional[str] = None
        self._open = {STORE: True, SEARCH: True}
        self._schema: Optional[SchemaState] = None
        self._retry_at: Optional[float] = None
        self._delay = RETRY_INITIAL_SECONDS
        self._checking = False
        self.turned_away = {STORE: 0, SEARCH: 0}
        self.failures = 0
        self.checks = 0

    def reset(self) -> None:
        """Back to "not checked yet" (tests, and nothing else)."""
        self.__init__(self._read_schema, self._clock)

    # -- the gate -------------------------------------------------------------
    def allows(self, need: str) -> bool:
        """May a ``store`` or ``search`` operation touch the database now?"""
        if self._open[need]:
            return True
        if self._due():
            self.refresh()
        if self._open[need]:
            return True
        self.turned_away[need] += 1
        return False

    def _due(self) -> bool:
        with self._lock:
            if self._checking or self._retry_at is None or self._clock() < self._retry_at:
                return False
            self._checking = True
            return True

    def refresh(self) -> str:
        """Read the catalogs and set the state from them. Never raises."""
        self.checks += 1
        try:
            schema = self._read_schema()
        except Exception as error:  # noqa: BLE001 - an unreachable server is a state
            self._set(
                UNAVAILABLE,
                f"cannot reach the database: {type(error).__name__}",
                None,
                store=False,
                search=False,
            )
        else:
            self.note_schema(schema)
        finally:
            with self._lock:
                self._checking = False
        return self.state

    def note_schema(self, schema: SchemaState) -> None:
        self._schema = schema
        self._set(
            schema.state,
            schema.detail,
            schema.vector_blocker,
            store=schema.core_ready,
            search=schema.search_ready,
        )

    def note_failure(self, error: BaseException, need: str) -> None:
        """An operation raised. Close the gate for that kind of work; the
        catalogs are read at the next retry, not now, so a dead server is
        not asked a second question on the caller's time."""
        self.failures += 1
        if is_schema_error(error):
            detail = "the memory schema is not what this version expects: run `python -m app.database.cli migrate`"
            store = self._open[STORE] and need != STORE
            self._set(MIGRATION_BLOCKED, detail, self.blocker, store=store, search=False)
        else:
            self._set(
                UNAVAILABLE,
                f"database error: {type(error).__name__}",
                None,
                store=False,
                search=False,
            )

    # -- state ----------------------------------------------------------------
    def _set(
        self, state: str, detail: str, blocker: Optional[str], *, store: bool, search: bool
    ) -> None:
        with self._lock:
            before = (self.state, self.blocker, self._open[STORE], self._open[SEARCH])
            self.state, self.detail, self.blocker = state, detail, blocker
            self._open[STORE], self._open[SEARCH] = store, search
            after = (state, blocker, store, search)
            if store and search:
                self._retry_at, self._delay = None, RETRY_INITIAL_SECONDS
            else:
                self._retry_at = self._clock() + jittered(self._delay, RETRY_JITTER)
                self._delay = min(self._delay * 2, RETRY_MAX_SECONDS)
        if after != before:
            self._announce(before, after)

    def _announce(self, before: tuple, after: tuple) -> None:
        state, blocker, store, search = after
        payload = {
            "state": state,
            "blocker": blocker,
            "can_store": store,
            "can_search": search,
            "detail": self.detail,
        }
        if store and search:
            if not (before[2] and before[3]):
                logger.info("Production memory available", state=state)
                event_bus.publish({"event": "MEMORY_RESTORED", "payload": payload})
            return
        logger.warning(
            "Production memory degraded",
            state=state,
            blocker=blocker,
            can_store=store,
            can_search=search,
            detail=self.detail,
        )
        event_bus.publish({"event": "MEMORY_DEGRADED", "payload": payload})

    def status(self) -> dict:
        retry_in = None
        if self._retry_at is not None:
            retry_in = round(max(0.0, self._retry_at - self._clock()), 1)
        return {
            "state": self.state,
            "detail": self.detail,
            "blocker": self.blocker,
            "can_store": self._open[STORE],
            "can_search": self._open[SEARCH],
            "next_check_seconds": retry_in,
            "checks": self.checks,
            "failures": self.failures,
            "turned_away": dict(self.turned_away),
            "schema": self._schema.as_dict() if self._schema is not None else None,
        }

    @property
    def ready(self) -> bool:
        return self.state == READY


memory_capability = MemoryCapability()
