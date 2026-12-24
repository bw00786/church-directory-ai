"""ATEM bridge session and address resolution (WO-ATEM, tests A01-A04).

Everything runs against a fake bridge (httpx MockTransport) and a fake ARP
table. No address here is a real one: 192.0.2.0/24 is the documentation range.
"""

import asyncio
import json

import httpx
import pytest
from fastapi import HTTPException

import app.atem.service as atem_module
from app.ai.prompt_builder import render_on_air
from app.api import atem as atem_api
from app.atem.resolver import AtemResolver, _arp_rows
from app.atem.service import AtemService
from app.config import settings
from app.director.context_sync import ContextSync
from app.domain.service_context import ServiceContext
from app.health import registry

SWITCHER = "192.0.2.20"
SWITCHER_MAC = "7c:2e:0d:00:00:01"
OTHER_BLACKMAGIC = "7c:2e:0d:00:00:02"
SAFE_PATHS = {"/status", "/connect", "/disconnect"}


class RecordingBus:
    def __init__(self):
        self.events = []

    def publish(self, message):
        self.events.append(message)

    def named(self, name):
        return [event for event in self.events if event["event"] == name]


class FakeBridge:
    """The C++ bridge's HTTP face. ``session`` is whether it holds a session
    with the switcher, which is a different thing from it answering."""

    def __init__(self):
        self.reachable = True
        self.session = False
        self.switcher_at = SWITCHER
        self.connect_status = 200
        self.connect_error = "ATEM connect failed: switcher did not respond"
        self.connect_makes_session = True
        self.status = {
            "program_input": 3,
            "preview_input": 1,
            "streaming": False,
            "recording": False,
            "transition_in_progress": False,
            "inputs": [
                {
                    "id": 3,
                    "name": "Cam 3",
                    "short_name": "C3",
                    "type": "HDMI",
                    "connected": True,
                    "program_tally": True,
                    "preview_tally": False,
                },
                {
                    "id": 1,
                    "name": "Cam 1",
                    "short_name": "C1",
                    "type": "HDMI",
                    "connected": True,
                    "program_tally": False,
                    "preview_tally": True,
                },
            ],
        }
        self.paths = []
        self.connect_targets = []

    def handle(self, request):
        path = request.url.path
        self.paths.append(path)
        if not self.reachable:
            raise httpx.ConnectError("refused by http://bridge.invalid:9", request=request)
        if path == "/status":
            return httpx.Response(200, json={**self.status, "connected": self.session})
        if path == "/connect":
            return self._connect(json.loads(request.content)["atem_ip"])
        if path == "/disconnect":
            self.session = False
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(500, json={"ok": False, "error": f"unexpected call {path}"})

    def _connect(self, target):
        self.connect_targets.append(target)
        if self.connect_status != 200 or target != self.switcher_at:
            status = self.connect_status if self.connect_status != 200 else 503
            return httpx.Response(status, json={"ok": False, "error": self.connect_error})
        self.session = self.connect_makes_session
        return httpx.Response(200, json={"ok": True})


@pytest.fixture
def bus(monkeypatch):
    recording = RecordingBus()
    monkeypatch.setattr(atem_module, "event_bus", recording)
    return recording


@pytest.fixture
def resolver(monkeypatch):
    """A real resolver over a fake ARP table; it pings nothing."""
    monkeypatch.setattr(settings, "atem_resolve_enabled", True)
    monkeypatch.setattr(settings, "atem_resolve_subnets", "192.0.2")
    monkeypatch.setattr(settings, "atem_resolve_oui", "7c:2e:0d")
    monkeypatch.setattr(settings, "atem_resolve_mac", "")
    monkeypatch.setattr(settings, "atem_ip", SWITCHER)
    found = AtemResolver()
    found.arp = {}

    async def no_ping():
        return None

    monkeypatch.setattr(found, "_ping_sweep", no_ping)
    monkeypatch.setattr(found, "_arp_table", lambda: dict(found.arp))
    monkeypatch.setattr(atem_module, "atem_resolver", found)
    return found


@pytest.fixture
async def rig(monkeypatch, bus, resolver):
    monkeypatch.setattr(settings, "atem_auto_detect", False)
    monkeypatch.setattr(settings, "enable_mock_atem", False)
    bridge = FakeBridge()
    service = AtemService()
    service._monitor_interval = 0.01
    service._retry_max_seconds = 0.04
    service._client = httpx.AsyncClient(transport=httpx.MockTransport(bridge.handle))
    try:
        yield service, bridge
    finally:
        await service.stop()


async def until(predicate):
    async def wait():
        while not predicate():
            await asyncio.sleep(0.005)

    await asyncio.wait_for(wait(), 2)


# -- A01: the bridge answering is not the switcher being connected ----------
async def test_a01_status_200_and_connect_503_is_hardware_disconnected(rig, bus, monkeypatch):
    service, bridge = rig
    bridge.connect_status = 503

    assert not await service.connect()

    assert service.session_state() == "hardware_disconnected"
    status = service.status()
    assert status["bridge_reachable"] is True
    assert status["connected"] is False
    assert status["state_fresh"] is False
    assert status["last_error"] == "ATEM connect failed: switcher did not respond"
    # The bridge still remembers a program input and a tally; none of it was
    # taken for the state of a switcher nobody is connected to.
    assert service._state is None
    assert not bus.named("PROGRAM_CHANGED")
    monkeypatch.setattr("app.dependencies.get_atem_service_instance", lambda: service)
    row = registry._atem()
    assert row["status"] == "down"
    assert row["detail"] == "not connected: bridge running, no switcher session"


async def test_a01_a_lost_session_clears_the_tally_and_announces_nothing(rig, bus):
    service, bridge = rig
    assert await service.connect()
    live = await service.get_state()
    assert live.inputs[0].program_tally and not live.stale

    # The switcher goes away. The bridge keeps answering, with what it last saw.
    bridge.session = False
    bridge.status["program_input"] = 1
    bus.events.clear()
    state = await service.get_state()

    assert state.connected is False
    assert state.stale is True
    assert not any(inp.program_tally or inp.preview_tally for inp in state.inputs)
    assert not bus.named("PROGRAM_CHANGED")
    assert not await service.is_connected()
    assert service.session_state() == "hardware_disconnected"
    # The last state read from a connected switcher is kept, not the memory.
    assert service._state.program_input == 3


@pytest.mark.parametrize("command", ["set_program", "set_preview"])
async def test_a01_the_call_that_finds_the_session_gone_sends_no_command(rig, command):
    service, bridge = rig
    assert await service.connect()
    bridge.session = False  # nothing has noticed yet: the service still thinks it is connected
    bridge.paths.clear()

    with pytest.raises(ConnectionError, match="ATEM not connected"):
        await getattr(service, command)(1)

    assert set(bridge.paths) <= SAFE_PATHS, "the state read found the loss; no /program or /preview followed"
    assert service.session_state() == "hardware_disconnected"


async def test_a01_connect_accepted_but_no_session_is_not_connected(rig):
    service, bridge = rig
    bridge.connect_makes_session = False

    assert not await service.connect()

    assert not await service.is_connected()
    assert (
        service.last_connect_error == "bridge accepted the connect but reports no switcher session"
    )
    assert service.session_state() == "hardware_disconnected"


async def test_a01_nothing_is_told_connected_before_the_status_confirms_it(rig, bus):
    service, bridge = rig
    bridge.connect_makes_session = False

    assert not await service.connect()

    # No "connected" then "disconnected" pair, and the bridge's memory of a
    # program input is not kept as the switcher's state.
    assert bus.named("ATEM_CONNECTION_CHANGED") == []
    assert service._state is None

    bridge.connect_makes_session = True
    assert await service.connect()
    changes = [event["payload"]["connected"] for event in bus.named("ATEM_CONNECTION_CHANGED")]
    assert changes == [True]
    assert service._state.program_input == 3


async def test_a01_unreachable_bridge_is_reported_without_its_address(rig, monkeypatch):
    service, bridge = rig
    bridge.reachable = False

    assert not await service.connect()

    assert service.session_state() == "bridge_unreachable"
    assert service.last_connect_error == "bridge unreachable: ConnectError"
    monkeypatch.setattr("app.dependencies.get_atem_service_instance", lambda: service)
    assert registry._atem()["detail"] == "not connected: ATEM bridge not answering"


async def test_a01_bridge_error_text_is_one_bounded_printable_line(rig):
    service, bridge = rig
    bridge.connect_status = 503
    bridge.connect_error = "SDK said:\r\n\x1b[31m" + "E" * 5000

    assert not await service.connect()

    error = service.last_connect_error
    assert len(error) <= 200
    assert error.isprintable()
    assert error.startswith("SDK said: [31mEEE")


async def test_a01_readiness_row_holds_no_address_or_error_text(rig, monkeypatch):
    service, bridge = rig
    bridge.connect_status = 503
    bridge.connect_error = f"cannot reach {SWITCHER}"
    await service.connect()
    monkeypatch.setattr("app.dependencies.get_atem_service_instance", lambda: service)

    row = json.dumps(registry._atem())

    assert SWITCHER not in row
    assert "cannot reach" not in row


async def test_a01_bridge_identity_is_exposed_when_the_bridge_reports_it(rig):
    service, bridge = rig
    bridge.status.update(
        bridge_version="1.4.0", sdk_version="9.8", capabilities={"audio_mute": False}
    )
    assert await service.connect()

    status = service.status()

    assert status["bridge"] == {"bridge_version": "1.4.0", "sdk_version": "9.8"}
    assert status["capabilities"] == {"audio_mute": False}
    assert status["session_state"] == "connected"
    assert status["state_fresh"] is True
    assert status["state_age_seconds"] is not None


# -- the API says the same thing ---------------------------------------------
async def test_status_api_is_503_with_the_reason_not_500(rig):
    service, bridge = rig
    bridge.connect_status = 503
    await service.connect()

    with pytest.raises(HTTPException) as refused:
        await atem_api.get_status(service)

    assert refused.value.status_code == 503
    assert "no session with the switcher" in refused.value.detail


async def test_status_api_does_not_serve_a_remembered_program_as_current(rig):
    service, bridge = rig
    assert await service.connect()
    bridge.session = False  # lost between the connection check and the read

    with pytest.raises(HTTPException) as refused:
        await atem_api.get_status(service)

    assert refused.value.status_code == 503


async def test_status_api_marks_the_simulated_switcher():
    service = AtemService(mock=True)
    try:
        await service.connect()
        body = await atem_api.get_status(service)
        assert body["mock"] is True
        assert body["session_state"] == "mock"
        assert body["connected"] is True
    finally:
        await service._client.aclose()


async def test_status_api_says_live_for_a_real_session(rig):
    service, bridge = rig
    await service.connect()

    body = await atem_api.get_status(service)

    assert body["mock"] is False
    assert body["session_state"] == "connected"
    assert body["stale"] is False


async def test_connect_api_passes_on_the_cleaned_bridge_error(rig):
    service, bridge = rig
    bridge.connect_status = 503

    with pytest.raises(HTTPException) as refused:
        await atem_api.connect(service)

    assert refused.value.status_code == 503
    assert refused.value.detail == "ATEM connect failed: switcher did not respond"


async def test_session_api_reports_the_parts_separately(rig):
    service, bridge = rig
    bridge.connect_status = 503
    await service.connect()

    body = await atem_api.session(service)

    assert body["session_state"] == "hardware_disconnected"
    assert body["bridge_reachable"] is True
    assert body["resolver"]["configured_ip"] == SWITCHER
    assert body["resolver"]["confidence"] in {"unverified", "none"}


# -- A02: which device is the switcher after a DHCP move ---------------------
def test_a02_arp_output_is_read_in_both_formats():
    windows = """
Interface: 192.0.2.5 --- 0x7
  Internet Address      Physical Address      Type
  192.0.2.20            7c-2e-0d-00-00-01     dynamic
  192.0.2.255           ff-ff-ff-ff-ff-ff     static
"""
    unix = """
? (192.0.2.21) at 7c:2e:d:0:0:2 on en0 ifscope [ethernet]
? (192.0.2.22) at (incomplete) on en0 ifscope [ethernet]
"""
    assert _arp_rows(windows)["192.0.2.20"] == SWITCHER_MAC
    # macOS drops the leading zero of an octet; it is put back.
    assert _arp_rows(unix) == {"192.0.2.21": "7c:2e:0d:00:00:02"}


def test_a02_a_mac_printed_without_leading_zeros_still_matches(resolver, monkeypatch):
    monkeypatch.setattr(settings, "atem_resolve_mac", "")
    assert resolver._matches("7c:2e:d:0:0:2"), "the maker's prefix 7c:2e:0d"

    monkeypatch.setattr(settings, "atem_resolve_mac", "7C-2E-0D-00-00-02")
    assert resolver._matches("7c:2e:d:0:0:2")
    assert not resolver._matches("7c:2e:d:0:0:3")


async def test_a02_a_single_prefix_match_is_used_but_marked_low_confidence(resolver):
    resolver.arp = {"192.0.2.44": SWITCHER_MAC, "192.0.2.9": "00:11:22:33:44:55"}

    assert await resolver.resolve(force=True) == "192.0.2.44"

    found = resolver.describe()
    assert found["match"] == "oui_prefix"
    assert found["confidence"] == "low"
    assert found["resolved_ip"] == "192.0.2.44"


async def test_a02_two_devices_with_the_makers_prefix_are_ambiguous(resolver, monkeypatch):
    monkeypatch.setattr(settings, "atem_ip", "")
    resolver.arp = {"192.0.2.44": SWITCHER_MAC, "192.0.2.45": OTHER_BLACKMAGIC}

    assert await resolver.resolve(force=True) is None

    found = resolver.describe()
    assert found["match"] == "ambiguous"
    assert found["confidence"] == "none"
    assert [candidate["ip"] for candidate in found["candidates"]] == ["192.0.2.44", "192.0.2.45"]


async def test_a02_the_configured_mac_picks_the_switcher_among_several(resolver, monkeypatch):
    monkeypatch.setattr(settings, "atem_resolve_mac", "7C-2E-0D-00-00-01")
    resolver.arp = {"192.0.2.44": SWITCHER_MAC, "192.0.2.45": OTHER_BLACKMAGIC}

    assert await resolver.resolve(force=True) == "192.0.2.44"

    found = resolver.describe()
    assert found["match"] == "exact_mac"
    assert found["confidence"] == "high"


async def test_a02_a_match_outside_the_configured_subnets_is_ignored(resolver, monkeypatch):
    monkeypatch.setattr(settings, "atem_ip", "")
    resolver.arp = {"198.51.100.7": SWITCHER_MAC}

    assert await resolver.resolve(force=True) is None
    assert resolver.describe()["candidates"] == []


async def test_a02_the_switcher_is_followed_to_its_new_address(rig, resolver):
    service, bridge = rig
    bridge.switcher_at = "192.0.2.61"
    resolver.arp = {"192.0.2.61": SWITCHER_MAC}

    assert await service.connect()

    assert bridge.connect_targets == [SWITCHER, "192.0.2.61"]
    assert service.status()["last_connected_ip"] == "192.0.2.61"
    assert service.status()["resolver"]["match"] == "oui_prefix"


async def test_a02_an_ambiguous_scan_does_not_connect_to_a_guess(rig, resolver):
    service, bridge = rig
    bridge.switcher_at = "192.0.2.61"
    resolver.arp = {"192.0.2.61": SWITCHER_MAC, "192.0.2.62": OTHER_BLACKMAGIC}

    assert not await service.connect()

    assert bridge.connect_targets == [SWITCHER]  # the configured address only
    assert service.status()["resolver"]["match"] == "ambiguous"


async def test_a02_retries_back_off_and_say_when_the_next_one_is(rig):
    service, bridge = rig
    bridge.connect_status = 503
    await service.start()
    await until(lambda: service.status()["connect_attempts"] >= 3)

    status = service.status()
    assert status["next_retry_in"] is not None
    assert 0 <= status["next_retry_in"] <= service._retry_max_seconds * 1.2
    before = status["connect_attempts"]
    await asyncio.sleep(0.03)
    # At the ceiling a wait is 40-48 ms: at most one more attempt fits in 30 ms.
    assert service.status()["connect_attempts"] - before <= 1


# -- A03: state from before an outage is not passed off as current ----------
async def test_a03_state_age_grows_and_freshness_drops_when_the_session_is_lost(rig):
    service, bridge = rig
    assert await service.connect()
    assert service.status()["state_fresh"] is True

    bridge.session = False
    await service.get_state()
    await asyncio.sleep(0.11)

    status = service.status()
    assert status["state_fresh"] is False
    assert status["state_age_seconds"] >= 0.1


async def test_a03_switching_from_simulated_to_real_announces_nothing(monkeypatch, bus, resolver):
    monkeypatch.setattr(settings, "atem_auto_detect", True)
    monkeypatch.setattr(settings, "enable_mock_atem", False)
    bridge = FakeBridge()
    bridge.reachable = False
    service = AtemService()
    service._client = httpx.AsyncClient(transport=httpx.MockTransport(bridge.handle))
    try:
        assert await service.connect()
        assert service.mock and service.session_state() == "mock"
        await service.start_stream()  # the simulated switcher is "streaming"
        await service.get_state()

        bridge.reachable = True
        bus.events.clear()
        async with service._connection_lock:
            assert await service._connect()

        assert not service.mock
        assert service.session_state() == "connected"
        assert not bus.named("STREAM_FAILURE")
        assert not bus.named("PROGRAM_CHANGED")
    finally:
        await service._client.aclose()


def test_a03_the_director_is_told_program_and_preview_are_last_known():
    context = ServiceContext()
    context.set_program(3)
    context.set_preview(1)

    assert context.set_atem_link(False)
    lines = render_on_air(context.snapshot())

    assert context.current_atem_program == 3  # the camera on air is still on air
    assert lines[0] == "ATEM program input: 3 (last known; ATEM link is down)"
    assert lines[1] == "ATEM preview input: 1 (last known; ATEM link is down)"
    assert context.set_atem_link(True)
    assert render_on_air(context.snapshot())[0] == "ATEM program input: 3"


def test_a03_a_connection_event_marks_the_context(monkeypatch):
    import app.director.context_sync as sync_module

    context = ServiceContext()
    monkeypatch.setattr(sync_module, "service_context", context)
    sync = ContextSync()

    sync._on_atem_connection({"connected": False, "previous": True})
    assert context.atem_state_current is False
    sync._on_atem_connection({"connected": True, "previous": False})
    assert context.atem_state_current is True


# -- A04: recovering the control link never touches the outputs --------------
async def test_a04_an_outage_and_recovery_send_no_output_commands(rig, bus):
    service, bridge = rig
    await service.start()
    await until(lambda: bridge.session)
    bridge.session = False  # switcher power-cycled
    await until(lambda: bridge.session)
    bridge.reachable = False  # then the bridge itself
    await until(lambda: service.session_state() == "bridge_unreachable")
    bridge.reachable = True
    bridge.session = False
    await until(lambda: service.session_state() == "connected")

    assert set(bridge.paths) <= SAFE_PATHS
    assert "/disconnect" not in bridge.paths
    assert not bus.named("STREAM_FAILURE")  # nothing was streaming


async def test_a04_a_stream_that_was_on_air_is_reported_not_restarted(rig, bus):
    service, bridge = rig
    bridge.status["streaming"] = True
    await service.start()
    await until(lambda: service._state is not None and service._state.streaming)

    bridge.session = False
    bridge.connect_status = 503
    await until(lambda: bool(bus.named("STREAM_FAILURE")))
    await asyncio.sleep(0.05)

    assert len(bus.named("STREAM_FAILURE")) == 1
    assert set(bridge.paths) <= SAFE_PATHS
