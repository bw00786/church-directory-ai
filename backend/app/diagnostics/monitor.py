"""Livestream health monitor.

Polls the ATEM's RTMP telemetry, runs :class:`StreamHealthEvaluator`, and on
a critical finding probes the network from this PC to tell a church-network
failure from an ATEM-only one. Publishes on ``event_bus``:

``LIVESTREAM_WARNING``   level rose to warning (spoken as a warning)
``LIVESTREAM_CRITICAL``  level rose to critical (spoken as critical)
``LIVESTREAM_RECOVERED`` a level cleared (resolves the matching voice alert)

Payloads carry ``component: "livestream"``, the firing rules, the diagnosis
and a secret-free telemetry summary. Deterministic: no LLM is involved, so
monitoring keeps working when Ollama is busy or down.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from app.config import settings
from app.events.bus import event_bus
from app.logging_config import get_logger

from . import network
from .stream_health import (
    CRITICAL,
    HEALTHY,
    WARNING,
    Diagnosis,
    Finding,
    NetworkSnapshot,
    StreamHealthEvaluator,
    StreamTelemetry,
    Thresholds,
    diagnose,
    worst,
)

logger = get_logger(__name__)

EVENT_WARNING = "LIVESTREAM_WARNING"
EVENT_CRITICAL = "LIVESTREAM_CRITICAL"
EVENT_RECOVERED = "LIVESTREAM_RECOVERED"
# Voice attention event types resolved when a level clears (app.voice.events).
VOICE_TYPES = {WARNING: "stream_degraded", CRITICAL: "stream_stalled"}

# Re-probe the network at most this often while an incident is open.
_PROBE_INTERVAL_SECONDS = 60.0
_MAX_INCIDENTS = 20
_MAX_INCIDENT_SAMPLES = 60


def _iso(ts: Optional[float] = None) -> str:
    return datetime.fromtimestamp(ts if ts is not None else time.time(), timezone.utc).isoformat()


class StreamHealthMonitor:
    def __init__(
        self,
        atem_provider: Optional[Callable[[], Any]] = None,
        probe: Optional[Callable[..., Any]] = None,
        clock: Callable[[], float] = time.monotonic,
        publish: Optional[Callable[[dict], None]] = None,
    ) -> None:
        self._atem_provider = atem_provider or self._default_atem
        self._probe = probe or network.probe_network
        self._clock = clock
        self._publish = publish or event_bus.publish
        self.evaluator = StreamHealthEvaluator(Thresholds.from_settings(settings))
        self._task: Optional[asyncio.Task] = None
        self.level: Optional[str] = None
        self.level_since: Optional[str] = None
        self.findings: list[Finding] = []
        self.telemetry: Optional[StreamTelemetry] = None
        self.diagnosis: Diagnosis = HEALTHY
        self.network: Optional[NetworkSnapshot] = None
        self.unsupported: Optional[str] = None
        self.mock = False
        self.last_error: Optional[str] = None
        self.last_poll: Optional[str] = None
        self._last_probe_at: Optional[float] = None
        self._incident: Optional[dict] = None
        self.incidents: deque[dict] = deque(maxlen=_MAX_INCIDENTS)

    @staticmethod
    def _default_atem():
        from app.dependencies import get_atem_service_instance

        return get_atem_service_instance()

    # -- lifecycle -----------------------------------------------------------
    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        if not getattr(settings, "stream_health_enabled", True) or self.running:
            return
        self._task = asyncio.create_task(self._run(), name="stream-health-monitor")
        logger.info("Livestream health monitor started")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _run(self) -> None:
        interval = float(getattr(settings, "stream_health_poll_seconds", 2.0))
        while True:
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the monitor must never die
                logger.exception("Livestream health poll failed")
            await asyncio.sleep(interval)

    # -- one poll ------------------------------------------------------------
    async def _read_telemetry(self) -> Optional[StreamTelemetry]:
        from app.atem.service import AtemFeatureUnsupported

        atem = self._atem_provider()
        self.mock = bool(getattr(atem, "mock", False))
        try:
            data = await atem.get_stream_telemetry()
        except AtemFeatureUnsupported as exc:
            self.unsupported = str(exc)
            return None
        except Exception as exc:  # noqa: BLE001 - unreadable telemetry is itself a signal
            self.last_error = str(exc)
            return None
        self.unsupported = None
        self.last_error = None
        return StreamTelemetry.from_bridge(data)

    async def poll_once(self) -> dict:
        now = self._clock()
        sample = await self._read_telemetry()
        if sample is not None:
            self.telemetry = sample
        self.last_poll = _iso()
        findings = self.evaluator.observe(sample, now)
        level = worst(f.severity for f in findings)

        if level == CRITICAL and (
            self._last_probe_at is None or now - self._last_probe_at >= _PROBE_INTERVAL_SECONDS
        ):
            self._last_probe_at = now
            self.network = await self._run_probe()
        if level is None:
            self._last_probe_at = None
            self.network = None

        self.findings = findings
        self.diagnosis = (
            diagnose(findings, self.telemetry, self.network, self.evaluator.seconds_since_progress(now))
            if findings else HEALTHY
        )
        self._track_incident(level, now)
        self._transition(level)
        return self.report()

    async def _run_probe(self) -> Optional[NetworkSnapshot]:
        try:
            atem_ip = getattr(self._atem_provider(), "_last_ip", None) or settings.atem_ip
            host = self.telemetry.url_host if self.telemetry else ""
            return await self._probe(ingest_host=host, atem_ip=atem_ip)
        except Exception:  # noqa: BLE001
            logger.exception("Network probe failed")
            return None

    # -- events and incidents -----------------------------------------------
    def _payload(self) -> dict:
        return {
            "component": "livestream",
            "level": self.level,
            "rules": [f.as_dict() for f in self.findings],
            "cache_trend": self.evaluator.cache_trend(),
            "diagnosis": self.diagnosis.as_dict(),
            "telemetry": self.telemetry.summary() if self.telemetry else None,
            "network": self.network.as_dict() if self.network else None,
            "timestamp": _iso(),
        }

    def _transition(self, level: Optional[str]) -> None:
        previous, self.level = self.level, level
        if level == previous:
            return
        self.level_since = _iso() if level is not None else None
        rank = {None: 0, WARNING: 1, CRITICAL: 2}
        if rank[level] > rank[previous]:
            event = EVENT_CRITICAL if level == CRITICAL else EVENT_WARNING
            logger.warning(
                "Livestream health degraded",
                level=level,
                rules=[f.rule for f in self.findings],
                diagnosis=self.diagnosis.code,
            )
            self._publish({"event": event, "payload": self._payload()})
            return
        # Level dropped: resolve every voice alert above the new level.
        for cleared in (CRITICAL, WARNING):
            if rank[cleared] > rank[level] and rank[cleared] <= rank[previous]:
                self._publish({"event": EVENT_RECOVERED, "payload": {
                    **self._payload(), "resolves": VOICE_TYPES[cleared],
                }})
        logger.info("Livestream health improved", level=level or "ok", previous=previous)

    def _track_incident(self, level: Optional[str], now: float) -> None:
        sample = {
            "at": _iso(),
            "level": level,
            "rules": [f.rule for f in self.findings],
            "telemetry": self.telemetry.summary() if self.telemetry else None,
        }
        if level is None:
            if self._incident is not None:
                incident, self._incident = self._incident, None
                incident["ended_at"] = _iso()
                incident["duration_seconds"] = round(now - incident.pop("_started"), 1)
                logger.info("Livestream incident closed", **{
                    k: incident[k] for k in ("id", "peak_level", "diagnosis_code", "duration_seconds")
                })
            return
        if self._incident is None:
            self._incident = {
                "id": f"stream-{int(time.time())}",
                "started_at": _iso(),
                "_started": now,
                "ended_at": None,
                "peak_level": level,
                "rules_seen": [],
                "diagnosis_code": self.diagnosis.code,
                "diagnosis": self.diagnosis.as_dict(),
                "network": None,
                "samples": deque(maxlen=_MAX_INCIDENT_SAMPLES),
            }
            self.incidents.appendleft(self._incident)
        incident = self._incident
        if worst((incident["peak_level"], level)) != incident["peak_level"]:
            incident["peak_level"] = level
        for rule in sample["rules"]:
            if rule not in incident["rules_seen"]:
                incident["rules_seen"].append(rule)
        if self.diagnosis.code != "HEALTHY":
            incident["diagnosis_code"] = self.diagnosis.code
            incident["diagnosis"] = self.diagnosis.as_dict()
        if self.network is not None:
            incident["network"] = self.network.as_dict()
        incident["samples"].append(sample)

    # -- views -----------------------------------------------------------------
    def report(self) -> dict:
        return {
            "enabled": bool(getattr(settings, "stream_health_enabled", True)),
            "running": self.running,
            "mock": self.mock,
            "level": self.level or "ok",
            "level_since": self.level_since,
            "cache_trend": self.evaluator.cache_trend(),
            "unsupported": self.unsupported,
            "last_error": self.last_error,
            "last_poll": self.last_poll,
            "telemetry": self.telemetry.summary() if self.telemetry else None,
            "recent_status_events": list(self.telemetry.recent_events[-10:]) if self.telemetry else [],
            "rules": [f.as_dict() for f in self.findings],
            "diagnosis": self.diagnosis.as_dict(),
            "network": self.network.as_dict() if self.network else None,
            "thresholds": self.evaluator.thresholds.__dict__,
        }

    def incident_history(self) -> list[dict]:
        out = []
        for incident in self.incidents:
            view = {k: v for k, v in incident.items() if not k.startswith("_")}
            view["samples"] = list(incident["samples"])
            out.append(view)
        return out


stream_health_monitor = StreamHealthMonitor()
