"""One event when a component starts failing, one when the failure has
lasted, one when it recovers.

Each subsystem already announces its own trouble in its own words
(``ATEM_DISCONNECTED``, ``PERCEPTION_DEGRADED``, ``MEMORY_DEGRADED`` ...).
This is the common form on top of them: the same three moments for every
component, tied together by a correlation id, at a bounded rate.

The watch is fed the component rows the readiness endpoint builds. It reads
nothing itself, so it adds no load and can do no harm: the rows are the
public ones (fixed wording, no addresses, no error text), and those are all
that goes into the events, the log lines and the history.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from collections import deque
from dataclasses import dataclass
from typing import Awaitable, Callable, Deque, Dict, List, Optional, Sequence

from app.config import settings
from app.events.bus import event_bus
from app.health.capabilities import is_failing, is_required
from app.logging_config import get_logger

logger = get_logger(__name__)

EVENT = "COMPONENT_HEALTH"
FIRST_FAILURE = "first_failure"
SUSTAINED_FAILURE = "sustained_failure"
CHANGED = "changed"
RECOVERY = "recovery"

HISTORY_SIZE = 200
# A component that keeps flipping is one failure, not many: it has recovered
# when it has been seen working this many times in a row, and a change of
# status inside one failure is announced at most this often.
RECOVERY_OBSERVATIONS = 2
CHANGE_MIN_SECONDS = 30.0
# ... and has stayed working this long. The readiness endpoint feeds the
# watch and anyone may poll it, so a count of observations alone would let a
# fast poller turn one flapping link into a stream of failure/recovery pairs.
RECOVERY_MIN_SECONDS = 10.0


@dataclass
class _Track:
    """What is remembered about one component between observations."""

    status: Optional[str] = None
    detail: str = ""
    correlation_id: Optional[str] = None
    failing_status: Optional[str] = None  # the status last announced for this failure
    failing_since: Optional[float] = None
    sustained_sent: bool = False
    reminded_at: Optional[float] = None
    changed_at: Optional[float] = None
    failed_observations: int = 0
    working_streak: int = 0
    working_since: Optional[float] = None
    last_ok_at: Optional[float] = None
    failures: int = 0
    recoveries: int = 0
    transitions: int = 0

    def close(self) -> None:
        self.correlation_id = self.failing_status = self.failing_since = None
        self.reminded_at = self.changed_at = None
        self.sustained_sent = False
        self.failed_observations = 0


def _settings_seconds(name: str, default: float) -> float:
    try:
        return float(getattr(settings, name, default))
    except (TypeError, ValueError):
        return default


def _retry_fields(entry: Optional[dict]) -> dict:
    """The two retry numbers for an event; None where the component keeps none."""
    entry = entry if isinstance(entry, dict) else {}
    return {"retries": entry.get("retries"), "next_retry_seconds": entry.get("next_retry_seconds")}


class HealthWatch:
    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self._clock = clock
        self._wall_clock = wall_clock
        self._tracks: Dict[str, _Track] = {}
        self._history: Deque[dict] = deque(maxlen=HISTORY_SIZE)
        self._observed_at: Optional[float] = None
        self._task: Optional[asyncio.Task] = None
        self.observations = 0

    def reset(self) -> None:
        """Forget everything (tests, and nothing else)."""
        self.__init__(self._clock, self._wall_clock)

    # -- feeding it -------------------------------------------------------------
    def observe(
        self,
        components: Dict[str, dict],
        required: Optional[Sequence[str]] = None,
        retries: Optional[Dict[str, dict]] = None,
    ) -> List[dict]:
        """Compare these rows with the last ones seen. Returns the events it
        published (also kept in the history). ``retries`` is each component's
        own retry count and seconds to its next attempt, where it keeps them."""
        now = self._clock()
        self._observed_at = now
        self.observations += 1
        events: List[dict] = []
        for name, status, detail in self._readings(components):
            event = self._step(name, status, detail, now)
            if event is not None:
                event["required"] = is_required(name, required)
                event.update(_retry_fields((retries or {}).get(name)))
                events.append(event)
        for event in events:
            self._announce(event)
        return events

    def _readings(self, components: Dict[str, dict]) -> List[tuple]:
        """``(name, status, detail)`` for every row, and for every component
        seen before that has no row now: one that stops reporting, or reports
        no status, is ``unknown``, which is a failure and not a pass."""
        readings = []
        for name, row in components.items():
            row = row if isinstance(row, dict) else {}
            readings.append((name, row.get("status") or "unknown", str(row.get("detail", ""))))
        for name in self._tracks:
            if name not in components:
                readings.append((name, "unknown", "not reporting"))
        return readings

    def _step(self, name: str, status: Optional[str], detail: str, now: float) -> Optional[dict]:
        track = self._tracks.setdefault(name, _Track())
        track.status, track.detail = status, detail
        if is_failing(status):
            return self._failing(name, track, now)
        return self._working(name, track, now)

    def _working(self, name: str, track: _Track, now: float) -> Optional[dict]:
        track.last_ok_at = now
        track.working_streak += 1
        if track.working_since is None:
            track.working_since = now
        if track.correlation_id is None or not self._has_recovered(track, now):
            return None
        event = self._event(name, RECOVERY, track, track.failing_status, now)
        track.recoveries += 1
        track.close()
        return event

    @staticmethod
    def _has_recovered(track: _Track, now: float) -> bool:
        return (
            track.working_streak >= RECOVERY_OBSERVATIONS
            and now - (track.working_since or now) >= RECOVERY_MIN_SECONDS
        )

    def _failing(self, name: str, track: _Track, now: float) -> Optional[dict]:
        track.working_streak = 0
        track.working_since = None
        track.failed_observations += 1
        if track.correlation_id is None:
            track.correlation_id = uuid.uuid4().hex[:12]
            track.failing_since = now
            track.failing_status = track.status
            track.failures += 1
            return self._event(name, FIRST_FAILURE, track, None, now)
        if track.failing_status != track.status and self._may_announce_change(track, now):
            previous, track.failing_status = track.failing_status, track.status
            track.changed_at = now
            return self._event(name, CHANGED, track, previous, now)
        return self._lasting(name, track, now)

    @staticmethod
    def _may_announce_change(track: _Track, now: float) -> bool:
        return track.changed_at is None or now - track.changed_at >= CHANGE_MIN_SECONDS

    def _lasting(self, name: str, track: _Track, now: float) -> Optional[dict]:
        """Still failing, same status: say so once when it has lasted, then
        again only as often as the reminder interval allows."""
        lasted = now - (track.failing_since or now)
        if not track.sustained_sent:
            if lasted < _settings_seconds("health_sustained_seconds", 60.0):
                return None
            track.sustained_sent = True
        elif now - (track.reminded_at or now) < _settings_seconds("health_reminder_seconds", 300.0):
            return None
        track.reminded_at = now
        return self._event(name, SUSTAINED_FAILURE, track, track.failing_status, now)

    def _event(
        self, name: str, kind: str, track: _Track, previous: Optional[str], now: float
    ) -> dict:
        track.transitions += 1
        return {
            "component": name,
            "kind": kind,
            "status": track.status,
            "previous": previous,
            "detail": track.detail,
            "correlation_id": track.correlation_id,
            "failing_seconds": (
                None if track.failing_since is None else round(now - track.failing_since, 1)
            ),
            "failed_observations": track.failed_observations,
            "last_ok_seconds_ago": (
                None if track.last_ok_at is None else round(now - track.last_ok_at, 1)
            ),
            "at": round(self._wall_clock(), 3),
        }

    def _announce(self, event: dict) -> None:
        self._history.append(event)
        fields = {key: value for key, value in event.items() if key != "at"}
        if event["kind"] == RECOVERY:
            logger.info("Component recovered", **fields)
        else:
            logger.warning("Component failing", **fields)
        event_bus.publish({"event": EVENT, "payload": dict(event)})

    # -- reading it -------------------------------------------------------------
    def status(self) -> dict:
        now = self._clock()
        return {
            "observations": self.observations,
            "last_observed_seconds_ago": (
                None if self._observed_at is None else round(now - self._observed_at, 1)
            ),
            "failing": sorted(name for name, track in self._tracks.items() if track.correlation_id),
            "components": {
                name: self._component(track, now) for name, track in self._tracks.items()
            },
        }

    @staticmethod
    def _component(track: _Track, now: float) -> dict:
        return {
            "status": track.status,
            "correlation_id": track.correlation_id,
            "failing_seconds": (
                None if track.failing_since is None else round(now - track.failing_since, 1)
            ),
            "last_ok_seconds_ago": (
                None if track.last_ok_at is None else round(now - track.last_ok_at, 1)
            ),
            "failures": track.failures,
            "recoveries": track.recoveries,
            "transitions": track.transitions,
        }

    def history(self, limit: int = 50) -> List[dict]:
        """The most recent events, newest last."""
        limit = max(0, min(int(limit), HISTORY_SIZE))
        return list(self._history)[-limit:] if limit else []

    def seconds_since_observed(self) -> Optional[float]:
        return None if self._observed_at is None else self._clock() - self._observed_at

    # -- running it -------------------------------------------------------------
    async def start(self, read: Optional[Callable[[], Awaitable[None]]] = None) -> None:
        """Keep observing when nobody is polling readiness. ``read`` builds
        the rows and feeds them to :meth:`observe` (the readiness report does)."""
        interval = _settings_seconds("health_watch_interval_seconds", 10.0)
        if interval <= 0 or self._task is not None:
            return
        self._task = asyncio.create_task(self._run(read or _read_readiness, interval))

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def _run(self, read: Callable[[], Awaitable[None]], interval: float) -> None:
        while True:
            await asyncio.sleep(interval)
            since = self.seconds_since_observed()
            if since is not None and since < interval:
                continue  # someone polled readiness meanwhile: nothing to add
            try:
                await read()
            except Exception as error:  # noqa: BLE001 - the watch must outlive a bad read
                logger.warning(
                    "Health watch could not read the components", error=type(error).__name__
                )


async def _read_readiness() -> None:
    from app.health.registry import readiness_report

    await readiness_report()


health_watch = HealthWatch()
