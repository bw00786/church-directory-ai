"""ATEM troubleshooting: layered diagnosis, operator-approved fixes, assistant tools."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.agents import assistant_tools
from app.agents.assistant import ASSISTANT_SYSTEM_PROMPT
from app.atem.service import AtemService
from app.diagnostics import atem_troubleshoot, remediation
from app.diagnostics.stream_health import NetworkProbe, NetworkSnapshot
from app.events.bus import EventBus
from app.policy.permissions import Permission

HEALTHY_REPORT = {
    "level": "ok", "unsupported": None, "rules": [], "recent_status_events": [],
    "diagnosis": {"code": "HEALTHY", "summary": "Livestream healthy.", "recommendation": ""},
    "telemetry": {"on_air": True, "timecode": "00:10:00:00", "cache_used": 0.02,
                  "key_configured": True, "url_host": "live.restream.io"},
}


def report(**overrides):
    out = {**HEALTHY_REPORT, **overrides}
    if "telemetry" in overrides and overrides["telemetry"] is not None:
        out["telemetry"] = {**HEALTHY_REPORT["telemetry"], **overrides["telemetry"]}
    return out


@pytest.fixture
def monitor_report(monkeypatch):
    current = {"value": report()}
    monkeypatch.setattr(atem_troubleshoot.stream_health_monitor, "report", lambda: current["value"])
    return current


def real_atem(connected=False, error=None):
    return SimpleNamespace(
        mock=False, bridge_url="http://127.0.0.1:8090", _last_ip="192.168.4.39",
        last_connect_error=error, is_connected=AsyncMock(return_value=connected),
    )


def by_id(result):
    return {c["id"]: c for c in result["checks"]}


# ---------------------------------------------------------------------------
# Layered diagnosis
# ---------------------------------------------------------------------------

async def test_healthy_mock_atem(monitor_report):
    atem = AtemService(mock=True)
    try:
        await atem.connect()
        result = await atem_troubleshoot.troubleshoot_atem(atem, probe_internet=False)
    finally:
        await atem._client.aclose()
    checks = by_id(result)
    assert result["status"] == "ok" and result["mock"] is True
    assert checks["bridge"]["status"] == "info" and checks["sdk"]["status"] == "pass"
    assert checks["stream"]["status"] == "pass" and checks["stream_key"]["status"] == "pass"
    assert result["next_steps"] == ["No ATEM problems detected."]


async def test_bridge_not_running(monkeypatch, monitor_report):
    async def dead(atem, timeout=2.0):
        return False, "atem-bridge is not answering"

    monkeypatch.setattr(atem_troubleshoot, "_bridge_alive", dead)
    monkeypatch.setattr(atem_troubleshoot.network, "ping", AsyncMock(return_value=NetworkProbe("atem", True, "ok")))
    monitor_report["value"] = report(telemetry=None)
    result = await atem_troubleshoot.troubleshoot_atem(real_atem(), probe_internet=False)
    assert result["status"] == "problem"
    assert by_id(result)["bridge"]["status"] == "fail"
    assert result["next_steps"][0].startswith("Start the ATEM bridge")


@pytest.mark.parametrize("outcome,ok,text", [
    ("up", True, "answering"),
    ("500", False, "HTTP 500"),
    ("refused", False, "not answering"),
])
async def test_bridge_alive_check(monkeypatch, outcome, ok, text):
    def handler(request):
        assert request.url.path == "/health"
        if outcome == "refused":
            raise httpx.ConnectError("refused")
        return httpx.Response(200 if outcome == "up" else 500, json={"ok": True})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(atem_troubleshoot.httpx, "AsyncClient",
                        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    result_ok, detail = await atem_troubleshoot._bridge_alive(SimpleNamespace(bridge_url="http://127.0.0.1:8090"))
    assert result_ok is ok and text in detail


@pytest.mark.parametrize("error,ping_ok,expected", [
    ("ATEM connect failed: Incompatible ATEM firmware", True, "firmware"),
    ("ATEM connect failed: No response from ATEM", False, "rescan_address=true"),
    ("ATEM connect failed: State sync timed out", True, "request_atem_reconnect"),
])
async def test_switcher_session_down_steps(monkeypatch, monitor_report, error, ping_ok, expected):
    async def alive(atem, timeout=2.0):
        return True, "ok"

    monkeypatch.setattr(atem_troubleshoot, "_bridge_alive", alive)
    monkeypatch.setattr(atem_troubleshoot.network, "ping",
                        AsyncMock(return_value=NetworkProbe("atem", ping_ok, "probe")))
    monitor_report["value"] = report(telemetry=None)
    result = await atem_troubleshoot.troubleshoot_atem(real_atem(error=error), probe_internet=False)
    checks = by_id(result)
    assert checks["sdk"]["status"] == "fail" and checks["sdk"]["last_connect_error"] == error
    assert checks["atem_ping"]["last_connected_ip"] == "192.168.4.39"
    assert any(expected in step for step in result["next_steps"])


async def test_stalled_stream_offers_restart_then_power_cycle(monkeypatch, monitor_report):
    atem = AtemService(mock=True)
    monitor_report["value"] = report(
        level="critical",
        rules=[{"rule": "ATEM-005"}, {"rule": "ATEM-003"}],
        diagnosis={"code": "ATEM_OUTBOUND_FAILURE", "summary": "ATEM stream not getting out.",
                   "recommendation": "Stop the stream, check the ATEM's network settings, then power-cycle the ATEM."},
        recent_status_events=[{"timestamp": 1, "state": "streaming", "error": "none"}],
    )
    try:
        await atem.connect()
        result = await atem_troubleshoot.troubleshoot_atem(atem, probe_internet=False)
    finally:
        await atem._client.aclose()
    checks = by_id(result)
    assert result["status"] == "problem"
    assert checks["stream"]["diagnosis_code"] == "ATEM_OUTBOUND_FAILURE"
    assert checks["stream"]["rules"] == ["ATEM-005", "ATEM-003"]
    assert checks["stream_events"]["events"][0]["state"] == "streaming"
    assert any("request_restart_stream" in s for s in result["next_steps"])


async def test_missing_key_and_old_bridge_steps(monitor_report):
    atem = AtemService(mock=True)
    monitor_report["value"] = report(
        unsupported="ATEM bridge has no /stream/diagnostics endpoint; rebuild atem-bridge",
        telemetry={"on_air": False, "key_configured": False},
    )
    try:
        await atem.connect()
        result = await atem_troubleshoot.troubleshoot_atem(atem, probe_internet=False)
    finally:
        await atem._client.aclose()
    checks = by_id(result)
    assert checks["telemetry"]["status"] == "warn" and checks["stream_key"]["status"] == "fail"
    steps = " ".join(result["next_steps"])
    assert "Rebuild and restart atem-bridge" in steps
    assert "never handles stream keys" in steps


async def test_internet_path_failure_is_reported(monkeypatch, monitor_report):
    snapshot = NetworkSnapshot(gateway=NetworkProbe("gateway", False, "192.168.4.1 did not answer"),
                               dns=NetworkProbe("dns", False, "x"), ingest=NetworkProbe("ingest", False, "x"))
    probe = AsyncMock(return_value=snapshot)
    monkeypatch.setattr(atem_troubleshoot.network, "probe_network", probe)
    atem = AtemService(mock=True)
    try:
        await atem.connect()
        result = await atem_troubleshoot.troubleshoot_atem(atem)
    finally:
        await atem._client.aclose()
    assert by_id(result)["gateway"]["status"] == "fail"
    assert any("cannot reach the church router" in s for s in result["next_steps"])
    probe.assert_awaited_once_with(ingest_host="live.restream.io", atem_ip=None)


async def test_connect_error_is_recorded_from_the_bridge(monkeypatch):
    from app.atem import service as service_module

    atem = AtemService(mock=False)
    atem.auto_detect = False
    atem.mock = False
    monkeypatch.setattr(service_module.atem_resolver, "resolve", AsyncMock(return_value="192.168.4.39"))
    response = httpx.Response(503, json={"ok": False, "error": "ATEM connect failed: Incompatible ATEM firmware"})
    monkeypatch.setattr(atem._client, "post", AsyncMock(return_value=response))
    try:
        assert await atem.connect("192.168.4.39") is False
        assert atem.last_connect_error == "ATEM connect failed: Incompatible ATEM firmware"
        monkeypatch.setattr(atem._client, "post", AsyncMock(side_effect=httpx.ConnectError("refused")))
        await atem.connect("192.168.4.39")
        assert atem.last_connect_error.startswith("bridge unreachable")
    finally:
        await atem._client.aclose()


# ---------------------------------------------------------------------------
# Remediation
# ---------------------------------------------------------------------------

async def test_reconnect_with_rescan(monkeypatch):
    from app.atem import resolver

    resolve = AsyncMock(return_value="192.168.4.77")
    monkeypatch.setattr(resolver.atem_resolver, "resolve", resolve)
    atem = SimpleNamespace(disconnect=AsyncMock(return_value=True), connect=AsyncMock(return_value=True),
                           _last_ip="192.168.4.77", last_connect_error=None)
    result = await remediation.reconnect_atem(atem, rescan_address=True)
    resolve.assert_awaited_once_with(force=True)
    atem.connect.assert_awaited_once_with("192.168.4.77")
    assert result == {"ok": True, "connected": True, "atem_ip": "192.168.4.77", "rescanned": True}

    atem.connect = AsyncMock(return_value=False)
    atem.last_connect_error = "No response from ATEM"
    failed = await remediation.reconnect_atem(atem)
    atem.connect.assert_awaited_once_with(None)
    assert failed["ok"] is False and failed["error"] == "No response from ATEM"


async def test_restart_stream_on_mock_atem():
    atem = AtemService(mock=True)
    try:
        await atem.connect()
        await atem.start_stream()
        result = await remediation.restart_stream(atem, poll_seconds=0.01, settle_seconds=0)
        assert result["ok"] is True and result["restarted"] is True
        assert (await atem.get_state()).streaming is True
    finally:
        await atem._client.aclose()


async def test_restart_stream_refuses_to_start_if_never_idle():
    atem = SimpleNamespace(
        stop_stream=AsyncMock(return_value=True),
        get_stream_telemetry=AsyncMock(return_value={"state": "stopping", "is_streaming": True}),
        start_stream=AsyncMock(return_value=True),
    )
    result = await remediation.restart_stream(atem, idle_timeout=0.05, poll_seconds=0.01, settle_seconds=0)
    assert result["ok"] is False and "did not stop" in result["error"]
    atem.start_stream.assert_not_awaited()

    atem.stop_stream = AsyncMock(return_value=False)
    assert (await remediation.restart_stream(atem))["ok"] is False


# ---------------------------------------------------------------------------
# Assistant tools and confirmation flow
# ---------------------------------------------------------------------------

@pytest.fixture
def confirmation_bus(monkeypatch):
    bus = EventBus()
    monkeypatch.setattr(assistant_tools, "event_bus", bus)
    monkeypatch.setattr(assistant_tools, "pending_actions", {})
    return bus


@pytest.mark.parametrize("allowed", [True, False])
async def test_restart_stream_requires_confirmation_and_both_permissions(monkeypatch, confirmation_bus, allowed):
    restart = AsyncMock(return_value={"ok": True, "restarted": True})
    monkeypatch.setattr(remediation, "restart_stream", restart)
    policy = SimpleNamespace(check_permission=Mock(return_value=allowed))
    monkeypatch.setattr(assistant_tools, "get_policy_engine_instance", lambda: policy)
    monkeypatch.setattr(assistant_tools, "get_atem_service_instance", Mock(return_value="atem"))

    pending = json.loads(assistant_tools.request_restart_stream.invoke({}))
    restart.assert_not_awaited()
    outcome = await assistant_tools.execute_pending(pending["pending_confirmation"])
    assert outcome["ok"] is allowed
    if allowed:
        restart.assert_awaited_once_with("atem")
        assert [c.args[0] for c in policy.check_permission.call_args_list] == [
            Permission.STOP_STREAM, Permission.START_STREAM]
    else:
        restart.assert_not_awaited()


async def test_reconnect_request_passes_rescan_flag(monkeypatch, confirmation_bus):
    reconnect = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(remediation, "reconnect_atem", reconnect)
    monkeypatch.setattr(assistant_tools, "get_atem_service_instance", Mock(return_value="atem"))
    pending = json.loads(assistant_tools.request_atem_reconnect.invoke({"rescan_address": True}))
    assert "rediscovering" in pending["description"]
    reconnect.assert_not_awaited()
    assert (await assistant_tools.execute_pending(pending["pending_confirmation"]))["ok"] is True
    reconnect.assert_awaited_once_with("atem", True)


async def test_troubleshoot_tool_returns_json(monkeypatch, monitor_report):
    atem = AtemService(mock=True)
    monkeypatch.setattr(assistant_tools, "get_atem_service_instance", lambda: atem)
    try:
        await atem.connect()
        result = json.loads(await assistant_tools.troubleshoot_atem.ainvoke({"check_internet": False}))
    finally:
        await atem._client.aclose()
    assert result["status"] == "ok" and result["checks"]


def test_stream_incidents_tool_limits_and_trims(monkeypatch):
    from app.diagnostics.monitor import stream_health_monitor

    incidents = [{"id": f"stream-{i}", "samples": list(range(30))} for i in range(8)]
    monkeypatch.setattr(stream_health_monitor, "incident_history", lambda: [dict(i) for i in incidents])
    result = json.loads(assistant_tools.get_stream_incidents.invoke({"limit": 3}))
    assert result["count"] == 3 and len(result["incidents"][0]["samples"]) == 10


async def test_network_tool_skips_atem_ping_for_mock(monkeypatch):
    probe = AsyncMock(return_value=NetworkSnapshot())
    monkeypatch.setattr("app.diagnostics.network.probe_network", probe)
    monkeypatch.setattr(assistant_tools, "get_atem_service_instance", lambda: SimpleNamespace(mock=True))
    json.loads(await assistant_tools.check_network_path.ainvoke({}))
    assert probe.await_args.kwargs["atem_ip"] is None


def test_tools_are_registered_and_described_in_the_prompt():
    query = {t.name for t in assistant_tools.QUERY_TOOLS}
    control = {t.name for t in assistant_tools.CONTROL_TOOLS}
    new_query = {"troubleshoot_atem", "get_livestream_health", "get_stream_incidents",
                 "check_network_path", "run_stream_preflight"}
    new_control = {"request_restart_stream", "request_atem_reconnect"}
    assert new_query <= query and new_control <= control
    for name in new_query | new_control:
        assert name in ASSISTANT_SYSTEM_PROMPT
    assert "never ask for" in ASSISTANT_SYSTEM_PROMPT


def test_troubleshoot_api(monitor_report):
    from fastapi.testclient import TestClient

    from app.dependencies import get_atem_service
    from app.main import app

    atem = AtemService(mock=True)
    app.dependency_overrides[get_atem_service] = lambda: atem
    try:
        client = TestClient(app)
        client.post("/atem/connect")
        body = client.get("/atem/troubleshoot", params={"check_internet": False}).json()
    finally:
        app.dependency_overrides.pop(get_atem_service, None)
    assert body["status"] == "ok" and {c["id"] for c in body["checks"]} >= {"bridge", "sdk", "stream"}
