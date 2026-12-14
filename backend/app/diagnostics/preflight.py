"""Pre-service livestream check (run ~20 minutes before worship).

Verifies what can be verified without going on air: the bridge reports stream
telemetry, the ATEM has a streaming service and a stream key configured (keys
have been lost across an ATEM power cycle), and this PC can reach the router,
DNS, the streaming server and the ATEM.

The PC-side probes cannot prove the ATEM itself can reach the internet; only a
short test stream whose timer advances does. The result says so.
"""

from __future__ import annotations

from typing import Any, Optional

from app.config import settings

from . import network
from .monitor import stream_health_monitor
from .stream_health import StreamTelemetry

PASS, WARN, FAIL = "pass", "warn", "fail"


def _check(check_id: str, label: str, status: str, detail: str) -> dict:
    return {"id": check_id, "label": label, "status": status, "detail": detail}


def _probe_check(check_id: str, label: str, probe, missing_status: str = WARN) -> dict:
    if probe.ok is None:
        return _check(check_id, label, missing_status, probe.detail)
    return _check(check_id, label, PASS if probe.ok else FAIL, probe.detail)


async def run_preflight(atem: Any) -> dict:
    from app.atem.service import AtemFeatureUnsupported

    checks: list[dict] = []
    telemetry: Optional[StreamTelemetry] = None

    try:
        telemetry = StreamTelemetry.from_bridge(await atem.get_stream_telemetry())
        if not telemetry.supported:
            checks.append(_check("bridge", "Stream telemetry", FAIL, "This ATEM does not expose RTMP streaming."))
        else:
            checks.append(_check("bridge", "Stream telemetry", PASS, "Bridge reports ATEM streaming telemetry."))
    except AtemFeatureUnsupported as exc:
        checks.append(_check("bridge", "Stream telemetry", WARN, f"{exc}. Stream checks below are skipped."))
    except Exception as exc:  # noqa: BLE001
        checks.append(_check("bridge", "Stream telemetry", FAIL, f"Cannot read the ATEM: {exc}"))

    if telemetry is not None and telemetry.supported:
        if telemetry.service_name or telemetry.url_host:
            checks.append(_check(
                "service", "Streaming service", PASS,
                f"{telemetry.service_name or 'Custom'} via {telemetry.url_host or 'unknown server'}",
            ))
        else:
            checks.append(_check("service", "Streaming service", FAIL, "No streaming service is configured on the ATEM."))
        checks.append(_check(
            "stream_key", "Stream key", PASS if telemetry.key_configured else FAIL,
            "A stream key is configured." if telemetry.key_configured else
            "The stream key is empty. Paste it into ATEM Software Control and save the startup state.",
        ))

    snapshot = await network.probe_network(
        ingest_host=telemetry.url_host if telemetry else "",
        atem_ip=getattr(atem, "_last_ip", None) or settings.atem_ip,
    )
    checks.append(_probe_check("gateway", "Church router", snapshot.gateway))
    checks.append(_probe_check("dns", "Internet name lookup", snapshot.dns))
    checks.append(_probe_check("ingest", "Streaming server reachable from PC", snapshot.ingest,
                               missing_status=FAIL if telemetry and telemetry.supported else WARN))
    checks.append(_probe_check("atem_ping", "ATEM answers ping", snapshot.atem))

    monitor = stream_health_monitor.report()
    if telemetry is not None and telemetry.on_air:
        level = monitor["level"]
        status = {"ok": PASS, "warning": WARN}.get(level, FAIL)
        detail = monitor["diagnosis"]["summary"] if level != "ok" else (
            f"On air, timer {telemetry.timecode or 'unknown'}, cache {telemetry.cache_used * 100:.0f}%"
        )
        checks.append(_check("on_air", "Live stream", status, detail))
    else:
        checks.append(_check(
            "on_air", "Live stream", WARN,
            "Off air. The checks above run from this PC and cannot prove the ATEM can reach the "
            "internet: start a short test stream and confirm its timer advances.",
        ))

    statuses = {c["status"] for c in checks}
    overall = FAIL if FAIL in statuses else WARN if WARN in statuses else PASS
    return {
        "status": overall,
        "checks": checks,
        "network": snapshot.as_dict(),
        "telemetry": telemetry.summary() if telemetry else None,
    }
