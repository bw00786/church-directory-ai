"""Layered ATEM troubleshooting for the assistant and the API.

Walks the chain from this PC to the viewers and stops guessing where the
evidence runs out:

1. ATEM bridge process   (is atem-bridge.exe answering on its port?)
2. Bridge -> ATEM SDK    (is the switcher session up; last connect error)
3. ATEM on the network   (does its IP answer ping; configured vs. resolved)
4. Bridge features       (does it report stream telemetry, or needs a rebuild)
5. Live stream           (livestream monitor: rules, diagnosis, stream key)
6. Internet path         (router, DNS, streaming server, from this PC)

Each step is a check with ``pass`` / ``warn`` / ``fail`` / ``info``. The
next steps are fixed rules, not LLM output, and name the assistant tool to
use when one exists. Steps that need hands on hardware (power-cycling the
ATEM, typing a stream key) are marked as operator-only: the SDK cannot do
them and the assistant must never handle the stream key.
"""

from __future__ import annotations

from typing import Any, Optional

import httpx

from . import network
from .monitor import stream_health_monitor

PASS, WARN, FAIL, INFO = "pass", "warn", "fail", "info"
_ORDER = {INFO: 0, PASS: 0, WARN: 1, FAIL: 2}


def _check(check_id: str, label: str, status: str, detail: str, **extra: Any) -> dict:
    return {"id": check_id, "label": label, "status": status, "detail": detail, **extra}


async def _bridge_alive(atem: Any, timeout: float = 2.0) -> tuple[bool, str]:
    url = f"{atem.bridge_url}/health"
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(url)
        if response.status_code == 200:
            return True, f"atem-bridge answering at {atem.bridge_url}"
        return False, f"atem-bridge returned HTTP {response.status_code} at {atem.bridge_url}"
    except Exception as exc:  # noqa: BLE001 - unreachable is the finding
        return False, f"atem-bridge is not answering at {atem.bridge_url} ({type(exc).__name__})"


def _atem_ip(atem: Any) -> tuple[Optional[str], dict]:
    from app.atem.resolver import atem_resolver

    found = atem_resolver.describe()
    info = {
        "configured_ip": found["configured_ip"],
        "resolved_ip": found["resolved_ip"],
        "last_connected_ip": getattr(atem, "_last_ip", None),
        # How the resolved address was matched: an exact MAC is the switcher,
        # a manufacturer prefix is only "a Blackmagic device".
        "match": found["match"],
        "confidence": found["confidence"],
    }
    return info["last_connected_ip"] or info["resolved_ip"] or info["configured_ip"], info


async def troubleshoot_atem(atem: Any, *, probe_internet: bool = True) -> dict:
    """Run every layer and return checks, an overall status and next steps."""
    checks: list[dict] = []
    steps: list[str] = []
    mock = bool(getattr(atem, "mock", False))

    # 1. Bridge process --------------------------------------------------------
    if mock:
        checks.append(_check("bridge", "ATEM bridge", INFO,
                             "Using the mock ATEM; no real bridge or switcher is involved."))
        bridge_ok = True
    else:
        bridge_ok, detail = await _bridge_alive(atem)
        checks.append(_check("bridge", "ATEM bridge", PASS if bridge_ok else FAIL, detail))
        if not bridge_ok:
            steps.append("Start the ATEM bridge (scripts\\start-all.ps1, or run atem-bridge.exe) "
                         "and check its window for errors.")

    # 2. SDK session -------------------------------------------------------------
    connected = bool(await atem.is_connected())
    connect_error = getattr(atem, "last_connect_error", None)
    if connected:
        checks.append(_check("sdk", "Bridge connected to ATEM", PASS, "Switcher session is up."))
    else:
        checks.append(_check("sdk", "Bridge connected to ATEM", FAIL,
                             connect_error or "Not connected to the ATEM.", last_connect_error=connect_error))

    # 3. ATEM on the network -------------------------------------------------------
    ip, addresses = _atem_ip(atem)
    if mock:
        ping_ok: Optional[bool] = None
        checks.append(_check("atem_ping", "ATEM on the network", INFO, "Skipped for the mock ATEM.", **addresses))
    else:
        probe = await network.ping("atem", ip)
        ping_ok = probe.ok
        status = PASS if probe.ok else (WARN if probe.ok is None else FAIL)
        checks.append(_check("atem_ping", "ATEM on the network", status, probe.detail, **addresses))

    if bridge_ok and not connected:
        if connect_error and "firmware" in connect_error.lower():
            steps.append("The ATEM's firmware does not match the bridge's SDK. Update the ATEM with "
                         "Blackmagic ATEM Setup, or rebuild the bridge against a matching SDK (operator).")
        elif ping_ok is False:
            steps.append(f"The ATEM is not answering at {ip}. Check its power and Ethernet cable. "
                         "Its address may have changed: use request_atem_reconnect with "
                         "rescan_address=true to rediscover it.")
        else:
            steps.append("The ATEM answers on the network but the bridge has no session: use "
                         "request_atem_reconnect. If that fails, restart atem-bridge and confirm "
                         "ATEM Software Control can connect.")

    # 4. Bridge features -----------------------------------------------------------
    report = stream_health_monitor.report()
    if report.get("unsupported"):
        checks.append(_check("telemetry", "Stream telemetry", WARN, report["unsupported"]))
        steps.append("Rebuild and restart atem-bridge to enable stream telemetry (operator).")

    # 5. Live stream ---------------------------------------------------------------
    telemetry = report.get("telemetry")
    level = report.get("level", "ok")
    diagnosis = report.get("diagnosis") or {}
    if telemetry is None:
        checks.append(_check("stream", "Live stream", INFO, "No stream telemetry available."))
    else:
        if level == "ok":
            detail = (f"On air, timer {telemetry.get('timecode') or 'unknown'}, cache "
                      f"{telemetry.get('cache_used', 0) * 100:.0f}%" if telemetry.get("on_air") else "Off air.")
            checks.append(_check("stream", "Live stream", PASS, detail))
        else:
            checks.append(_check(
                "stream", "Live stream", FAIL if level == "critical" else WARN,
                diagnosis.get("summary", ""),
                rules=[r["rule"] for r in report.get("rules", [])],
                diagnosis_code=diagnosis.get("code"),
            ))
            if diagnosis.get("recommendation"):
                steps.append(diagnosis["recommendation"])
            if diagnosis.get("code") in {"ATEM_OUTBOUND_FAILURE", "STREAM_STALLED", "STREAM_STALLING"}:
                steps.append("A stream restart (request_restart_stream) often clears a stuck RTMP "
                             "session. If the timer still does not advance, power-cycle the ATEM "
                             "(operator), then confirm the stream key and File > Save Startup State.")
        key_status = PASS if telemetry.get("key_configured") else FAIL
        checks.append(_check(
            "stream_key", "Stream key", key_status,
            "A stream key is configured." if key_status == PASS else "The ATEM has no stream key.",
        ))
        if key_status == FAIL:
            steps.append("Paste the stream key from the streaming service into ATEM Software Control "
                         "(Output > Live Stream), then File > Save Startup State. The operator must "
                         "do this; the assistant never handles stream keys.")
        events = report.get("recent_status_events") or []
        if events:
            checks.append(_check("stream_events", "Recent stream status changes", INFO,
                                 f"{len(events)} recent transition(s)", events=events))

    # 6. Internet path from this PC --------------------------------------------------
    if probe_internet:
        snapshot = await network.probe_network(
            ingest_host=(telemetry or {}).get("url_host", ""), atem_ip=None
        )
        for probe, label in ((snapshot.gateway, "Church router"),
                             (snapshot.dns, "Internet name lookup"),
                             (snapshot.ingest, "Streaming server reachable from PC")):
            status = PASS if probe.ok else (WARN if probe.ok is None else FAIL)
            checks.append(_check(probe.name, label, status, probe.detail))
        if snapshot.gateway.ok is False:
            steps.append("This PC cannot reach the church router: check the router and the "
                         "network switch shared with the ATEM.")
        elif snapshot.dns.ok is False:
            steps.append("Internet name lookup fails from this PC: check the router's internet connection.")
        elif snapshot.ingest.ok is False:
            steps.append("The streaming server is unreachable from this PC: check the streaming "
                         "service's status page, or pick another ingest server.")

    worst = max((c["status"] for c in checks), key=lambda s: _ORDER.get(s, 0), default=PASS)
    overall = {FAIL: "problem", WARN: "attention", PASS: "ok", INFO: "ok"}[worst]
    if not steps:
        steps.append("No ATEM problems detected." if overall == "ok" else
                     "Review the warnings above.")
    # Keep order, drop duplicates.
    steps = list(dict.fromkeys(steps))
    return {"status": overall, "mock": mock, "checks": checks, "next_steps": steps}
