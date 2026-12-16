"""Livestream health: rules, diagnosis, monitor events, mock faults, wiring."""

import asyncio

import pytest
from fastapi.testclient import TestClient

from app.atem.mock import MockAtemClient
from app.atem.service import AtemFeatureUnsupported, AtemService
from app.diagnostics import network
from app.diagnostics.monitor import EVENT_CRITICAL, EVENT_RECOVERED, EVENT_WARNING, StreamHealthMonitor
from app.diagnostics.stream_health import (
    CRITICAL,
    WARNING,
    NetworkProbe,
    NetworkSnapshot,
    StreamHealthEvaluator,
    StreamTelemetry,
    Thresholds,
    diagnose,
)
from app.health.registry import _livestream_component
from app.voice.events import from_bus


def sample(**overrides) -> StreamTelemetry:
    base = dict(
        supported=True, sdk_connected=True, is_streaming=True, state="streaming", error="none",
        cache_used=0.02, encoding_bitrate_bps=4_000_000, duration_frames=0, timecode="00:00:00:00",
        service_name="Restream.io", url_host="live.restream.io", key_configured=True,
    )
    base.update(overrides)
    return StreamTelemetry(**base)


def rules(findings):
    return {f.rule for f in findings}


HEALTHY_NET = NetworkSnapshot(
    gateway=NetworkProbe("gateway", True, "ok"),
    dns=NetworkProbe("dns", True, "ok"),
    ingest=NetworkProbe("ingest", True, "ok"),
    atem=NetworkProbe("atem", True, "ok"),
)


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------

def test_healthy_stream_has_no_findings():
    ev = StreamHealthEvaluator()
    for t in range(0, 60, 2):
        assert ev.observe(sample(duration_frames=t * 30), float(t)) == []


def test_off_air_is_never_a_problem_even_with_frozen_timer():
    ev = StreamHealthEvaluator()
    for t in range(0, 60, 2):
        assert ev.observe(sample(state="idle", is_streaming=False), float(t)) == []


def test_december_incident_replay_is_critical_and_blames_the_atem():
    """ON AIR, timer stuck at 00:00:00, cache climbing to 100%, PC internet fine."""
    ev = StreamHealthEvaluator()
    seen = {}
    for t in range(0, 31, 1):
        cache = min(1.0, 0.04 * t)
        found = ev.observe(sample(cache_used=cache, encoding_bitrate_bps=1_230_000), float(t))
        for f in found:
            seen.setdefault(f.rule, t)
    assert seen["ATEM-005"] == 15  # timer stalled for the full window
    assert seen["ATEM-002"] == 23  # 50% reached at t=13, held 10 s
    assert seen["ATEM-004"] == 25  # cache full
    final = ev.observe(sample(cache_used=1.0), 31.0)
    assert {f.severity for f in final} == {CRITICAL}
    diagnosis = diagnose(final, sample(cache_used=1.0), HEALTHY_NET)
    assert diagnosis.code == "ATEM_OUTBOUND_FAILURE"
    assert "power-cycle" in diagnosis.recommendation


def test_cache_critical_requires_sustained_level():
    ev = StreamHealthEvaluator(Thresholds(cache_critical=0.8, cache_critical_seconds=15))
    for t in range(0, 14):
        assert "ATEM-003" not in rules(ev.observe(sample(cache_used=0.85, duration_frames=t * 30), float(t)))
    # A dip below the threshold restarts the clock.
    ev.observe(sample(cache_used=0.3, duration_frames=14 * 30), 14.0)
    for t in range(15, 29):
        assert "ATEM-003" not in rules(ev.observe(sample(cache_used=0.85, duration_frames=t * 30), float(t)))
    assert "ATEM-003" in rules(ev.observe(sample(cache_used=0.85, duration_frames=30 * 30), 30.0))


def test_backpressure_when_timer_advances_but_cache_builds():
    ev = StreamHealthEvaluator()
    found = []
    for t in range(0, 12):
        found = ev.observe(sample(cache_used=0.6, duration_frames=t * 30), float(t))
    assert rules(found) == {"ATEM-002"} and found[0].severity == WARNING
    assert diagnose(found, sample(cache_used=0.6), None, ev.seconds_since_progress(11.0)).code == "UPLOAD_BACKPRESSURE"


def test_early_cache_warning_with_frozen_timer_is_not_called_backpressure():
    ev = StreamHealthEvaluator()
    found = []
    for t in range(0, 11):
        found = ev.observe(sample(cache_used=0.6), float(t))
    assert rules(found) == {"ATEM-002"}  # stall rule not yet due (15 s)
    assert diagnose(found, sample(cache_used=0.6), None, ev.seconds_since_progress(10.0)).code == "STREAM_STALLING"


def test_stuck_connecting_is_critical_and_connect_time_is_not_a_stall():
    ev = StreamHealthEvaluator()
    for t in range(0, 19):
        assert ev.observe(sample(state="connecting", is_streaming=False), float(t)) == []
    assert rules(ev.observe(sample(state="connecting", is_streaming=False), 20.0)) == {"ATEM-007"}

    ev = StreamHealthEvaluator()
    for t in range(0, 10):
        ev.observe(sample(state="connecting", is_streaming=False), float(t))
    # Connected at t=10; timer starts moving by t=12. No stall despite 12 s on air.
    assert ev.observe(sample(duration_frames=0), 10.0) == []
    for t in range(12, 40, 2):
        assert ev.observe(sample(duration_frames=(t - 10) * 30), float(t)) == []


def test_telemetry_loss_only_matters_after_going_on_air():
    ev = StreamHealthEvaluator()
    for t in range(0, 30):
        assert ev.observe(None, float(t)) == []

    ev = StreamHealthEvaluator()
    ev.observe(sample(duration_frames=30), 0.0)
    assert ev.observe(None, 5.0) == []
    assert rules(ev.observe(None, 10.0)) == {"ATEM-011"}


def test_sdk_disconnect_while_on_air_is_critical():
    ev = StreamHealthEvaluator()
    ev.observe(sample(), 0.0)
    found = ev.observe(sample(sdk_connected=False), 1.0)
    assert rules(found) == {"ATEM-001"}
    assert diagnose(found, sample(), None).code == "ATEM_UNREACHABLE"


def test_sdk_error_severity():
    ev = StreamHealthEvaluator()
    assert ev.observe(sample(error="unknown"), 0.0)[0].severity == CRITICAL
    ev = StreamHealthEvaluator()
    assert ev.observe(sample(error="invalid_state"), 0.0)[0].severity == WARNING


@pytest.mark.parametrize("broken,code", [
    ("gateway", "LOCAL_NETWORK_FAILURE"),
    ("dns", "DNS_FAILURE"),
    ("ingest", "INGEST_UNREACHABLE"),
])
def test_diagnosis_follows_the_first_failing_network_layer(broken, code):
    probes = {name: NetworkProbe(name, name != broken, "x") for name in ("gateway", "dns", "ingest", "atem")}
    ev = StreamHealthEvaluator()
    findings = [f for t in range(0, 16) for f in ev.observe(sample(), float(t))]
    assert diagnose(findings, sample(), NetworkSnapshot(**probes)).code == code


def test_missing_stream_key_wins_the_diagnosis():
    ev = StreamHealthEvaluator()
    findings = [f for t in range(0, 16) for f in ev.observe(sample(key_configured=False), float(t))]
    assert diagnose(findings, sample(key_configured=False), HEALTHY_NET).code == "STREAM_KEY_MISSING"


def test_from_bridge_tolerates_bad_payloads():
    t = StreamTelemetry.from_bridge({"cache_used": "nope", "duration_frames": None, "recent_events": [1, {"state": "idle"}]})
    assert t.cache_used == 0.0 and t.duration_frames == 0 and t.recent_events == ({"state": "idle"},)
    assert StreamTelemetry.from_bridge({"cache_used": 7}).cache_used == 1.0
    assert "key" not in str(StreamTelemetry.from_bridge({}).summary()).replace("key_configured", "")


def test_thresholds_from_settings():
    class S:
        stream_cache_warn = 0.3
        stream_stall_seconds = 9

    th = Thresholds.from_settings(S())
    assert th.cache_warn == 0.3 and th.stall_seconds == 9.0 and th.cache_critical == 0.8


# ---------------------------------------------------------------------------
# Monitor
# ---------------------------------------------------------------------------

class FakeAtem:
    mock = False
    _last_ip = "192.168.4.39"

    def __init__(self):
        self.data = sample().__dict__ | {"recent_events": []}
        self.error = None

    async def get_stream_telemetry(self):
        if self.error:
            raise self.error
        return dict(self.data)


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


@pytest.fixture
def rig():
    atem, clock, published, probes = FakeAtem(), Clock(), [], []

    async def probe(**kwargs):
        probes.append(kwargs)
        return HEALTHY_NET

    monitor = StreamHealthMonitor(atem_provider=lambda: atem, probe=probe, clock=clock, publish=published.append)
    return monitor, atem, clock, published, probes


async def advance(monitor, atem, clock, seconds, step=2.0, **data):
    end = clock.now + seconds
    while clock.now < end:
        atem.data.update(data)
        await monitor.poll_once()
        clock.now += step


async def test_monitor_raises_critical_once_probes_network_and_recovers(rig):
    monitor, atem, clock, published, probes = rig
    await advance(monitor, atem, clock, 40, cache_used=0.9, duration_frames=0)
    events = [m["event"] for m in published]
    assert published[0]["payload"]["diagnosis"]["code"] == "STREAM_STALLING"
    # 90% cache warns at 10 s, then the frozen timer goes critical at 15 s.
    assert events == [EVENT_WARNING, EVENT_CRITICAL]
    critical = next(m for m in published if m["event"] == EVENT_CRITICAL)["payload"]
    assert critical["component"] == "livestream"
    assert critical["diagnosis"]["code"] == "ATEM_OUTBOUND_FAILURE"
    assert probes == [{"ingest_host": "live.restream.io", "atem_ip": "192.168.4.39"}]
    assert "source" not in critical  # would hijack the voice resource key

    # Recovery: timer moves again and the cache drains.
    frames = 0
    for _ in range(3):
        frames += 60
        await advance(monitor, atem, clock, 2, cache_used=0.01, duration_frames=frames)
    recovered = [m for m in published if m["event"] == EVENT_RECOVERED]
    assert [m["payload"]["resolves"] for m in recovered] == ["stream_stalled", "stream_degraded"]
    assert monitor.level is None
    [incident] = monitor.incident_history()
    assert incident["peak_level"] == CRITICAL and incident["ended_at"] and "ATEM-005" in incident["rules_seen"]


async def test_monitor_warning_then_critical_then_clear_resolves_both(rig):
    monitor, atem, clock, published, _ = rig
    frames = 0
    for _ in range(7):  # 14 s at 60% with the timer moving -> warning
        frames += 60
        await advance(monitor, atem, clock, 2, cache_used=0.6, duration_frames=frames)
    assert [m["event"] for m in published] == [EVENT_WARNING]
    assert published[0]["payload"]["diagnosis"]["code"] == "UPLOAD_BACKPRESSURE"
    await advance(monitor, atem, clock, 2, cache_used=1.0, duration_frames=frames + 60)
    assert published[-1]["event"] == EVENT_CRITICAL
    await advance(monitor, atem, clock, 2, cache_used=0.0, duration_frames=frames + 120)
    assert sorted(m["payload"]["resolves"] for m in published if m["event"] == EVENT_RECOVERED) == [
        "stream_degraded", "stream_stalled",
    ]


async def test_monitor_reports_old_bridge_as_unsupported(rig):
    monitor, atem, clock, published, _ = rig
    atem.error = AtemFeatureUnsupported("no /stream/diagnostics")
    report = await monitor.poll_once()
    assert report["unsupported"] and report["level"] == "ok" and published == []
    assert _livestream_component(report)["status"] == "degraded"


async def test_monitor_survives_bridge_errors_and_flags_stale_telemetry(rig):
    monitor, atem, clock, published, _ = rig
    await advance(monitor, atem, clock, 4, duration_frames=30)
    atem.error = ConnectionError("bridge gone")
    await advance(monitor, atem, clock, 12)
    assert published[-1]["event"] == EVENT_CRITICAL
    assert published[-1]["payload"]["rules"][0]["rule"] == "ATEM-011"


# ---------------------------------------------------------------------------
# Health row, voice, mock faults, preflight, API
# ---------------------------------------------------------------------------

def test_health_component_rows():
    base = {"running": True, "level": "ok", "diagnosis": {"code": "HEALTHY", "summary": ""}}
    on_air = sample(cache_used=0.03, timecode="00:10:00:00").summary()
    assert _livestream_component({**base, "telemetry": on_air})["status"] == "ok"
    no_key = sample(state="idle", is_streaming=False, key_configured=False).summary()
    assert _livestream_component({**base, "telemetry": no_key})["detail"] == "no stream key configured on the ATEM"
    crit = {**base, "level": "critical", "telemetry": on_air,
            "diagnosis": {"code": "ATEM_OUTBOUND_FAILURE", "summary": "s"}}
    assert _livestream_component(crit)["status"] == "down"


def test_voice_mapping():
    crit = from_bus({"event": "LIVESTREAM_CRITICAL", "payload": {"component": "livestream"}})
    assert crit.event_type == "stream_stalled" and crit.critical and crit.resource == "livestream"
    warn = from_bus({"event": "LIVESTREAM_WARNING", "payload": {"component": "livestream"}})
    assert warn.event_type == "stream_degraded" and warn.hardware_failure
    done = from_bus({"event": "LIVESTREAM_RECOVERED", "payload": {"component": "livestream", "resolves": "stream_stalled"}})
    assert done.resolved and done.event_type == "stream_stalled" and done.resource == "livestream"


async def test_mock_outbound_blocked_fault_freezes_timer_and_fills_cache(monkeypatch):
    import app.atem.mock as mock_module

    now = [100.0]
    monkeypatch.setattr(mock_module.time, "monotonic", lambda: now[0])
    client = MockAtemClient()
    await client.connect("x")
    await client.start_stream()
    now[0] = 110.0
    healthy = await client.stream_diagnostics()
    assert healthy["duration_frames"] == 300 and healthy["cache_used"] < 0.1
    client.simulate_stream_fault("outbound_blocked")
    now[0] = 140.0
    stuck = await client.stream_diagnostics()
    assert stuck["duration_frames"] == 300 and stuck["cache_used"] == 1.0 and stuck["state"] == "streaming"
    with pytest.raises(ValueError):
        client.simulate_stream_fault("bogus")


async def test_atem_service_telemetry_requires_connection():
    atem = AtemService(mock=True)
    try:
        with pytest.raises(ConnectionError):
            await atem.get_stream_telemetry()
        await atem.connect()
        data = await atem.get_stream_telemetry()
        assert data["supported"] is True and data["state"] == "idle"
    finally:
        await atem._client.aclose()


async def test_preflight_flags_missing_key(monkeypatch):
    from app.diagnostics import preflight

    async def fake_probe(**kwargs):
        return HEALTHY_NET

    monkeypatch.setattr(preflight.network, "probe_network", fake_probe)
    atem = AtemService(mock=True)
    try:
        await atem.connect()
        atem._mock_client.simulate_stream_fault("key_missing")
        result = await preflight.run_preflight(atem)
    finally:
        await atem._client.aclose()
    by_id = {c["id"]: c for c in result["checks"]}
    assert result["status"] == "fail"
    assert by_id["stream_key"]["status"] == "fail"
    assert by_id["ingest"]["status"] == "pass"
    assert by_id["on_air"]["status"] == "warn"  # off air: PC checks can't prove the ATEM's path


def test_api_endpoints_and_fault_simulation_guard():
    from app.dependencies import get_atem_service
    from app.main import app

    mock_service = AtemService(mock=True)
    real_service = AtemService(mock=False)
    real_service.auto_detect = False
    app.dependency_overrides[get_atem_service] = lambda: mock_service
    try:
        client = TestClient(app)
        client.post("/atem/connect")
        assert client.get("/atem/stream/diagnostics").status_code == 200
        assert "incidents" in client.get("/atem/stream/incidents").json()
        assert client.post("/atem/stream/simulate-fault", json={"fault": "slow_upload"}).json()["ok"] is True
        assert client.post("/atem/stream/simulate-fault", json={"fault": "bogus"}).status_code == 400
        app.dependency_overrides[get_atem_service] = lambda: real_service
        assert client.post("/atem/stream/simulate-fault", json={"fault": "none"}).status_code == 409
    finally:
        app.dependency_overrides.pop(get_atem_service, None)


# ---------------------------------------------------------------------------
# Network probes (local only)
# ---------------------------------------------------------------------------

async def test_tcp_probe_reaches_a_listening_port_and_reports_a_closed_one():
    server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        ok = await network.tcp_connect("ingest", "127.0.0.1", ports=(port,), timeout_s=2)
    finally:
        server.close()
        await server.wait_closed()
    assert ok.ok is True
    closed = await network.tcp_connect("ingest", "127.0.0.1", ports=(port,), timeout_s=2)
    assert closed.ok is False
    assert (await network.tcp_connect("ingest", "")).ok is None


async def test_dns_probe():
    assert (await network.resolve("dns", "localhost", timeout_s=2)).ok is True
    assert (await network.resolve("dns", "nonexistent.invalid", timeout_s=3)).ok is False


def test_ping_command_per_platform(monkeypatch):
    monkeypatch.setattr(network.sys, "platform", "win32")
    assert network._ping_command("1.2.3.4", 3)[:3] == ["ping", "-n", "1"]
    monkeypatch.setattr(network.sys, "platform", "darwin")
    assert network._ping_command("1.2.3.4", 3)[-2:] == ["3000", "1.2.3.4"]


# ---------------------------------------------------------------------------
# Predictive cache warning (ATEM-008)
# ---------------------------------------------------------------------------

def test_cache_filling_fast_warns_before_it_is_full():
    """December pattern: ~4%/s. The ETA warning should beat ATEM-002 by many seconds."""
    ev = StreamHealthEvaluator()
    first = {}
    for t in range(0, 26):
        for f in ev.observe(sample(cache_used=min(1.0, 0.04 * t), duration_frames=t * 30), float(t)):
            first.setdefault(f.rule, t)
    assert first["ATEM-008"] == 6          # 24% and full in ~19 s
    assert first["ATEM-008"] < first["ATEM-002"]
    trend = ev.cache_trend()
    assert trend["rate_per_second"] == pytest.approx(0.04, abs=0.001)


def test_flat_or_slow_cache_does_not_trigger_eta_warning():
    ev = StreamHealthEvaluator()
    for t in range(0, 30):
        assert "ATEM-008" not in rules(ev.observe(sample(cache_used=0.45, duration_frames=t * 30), float(t)))
    assert ev.cache_trend()["seconds_to_full"] is None

    ev = StreamHealthEvaluator()  # 0.05%/s: full in ~25 min, not an emergency
    for t in range(0, 30):
        cache = 0.25 + 0.0005 * t
        assert "ATEM-008" not in rules(ev.observe(sample(cache_used=cache, duration_frames=t * 30), float(t)))


def test_eta_needs_enough_history_and_resets_off_air():
    ev = StreamHealthEvaluator()
    ev.observe(sample(cache_used=0.3), 0.0)
    ev.observe(sample(cache_used=0.5, duration_frames=60), 2.0)
    assert ev.cache_trend() == {"rate_per_second": None, "seconds_to_full": None}
    ev.observe(sample(state="idle", is_streaming=False), 3.0)
    assert ev.cache_trend()["rate_per_second"] is None


async def test_report_carries_trend_and_level_since(rig):
    monitor, atem, clock, published, _ = rig
    frames = 0
    for t in range(10):
        frames += 60
        await advance(monitor, atem, clock, 2, cache_used=min(1.0, 0.2 + 0.04 * t), duration_frames=frames)
    report = monitor.report()
    assert report["cache_trend"]["seconds_to_full"] is not None or report["level"] == "critical"
    assert report["level_since"] is not None
    assert "cache_trend" in published[0]["payload"]
