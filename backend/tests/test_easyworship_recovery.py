"""EasyWorship native control: addressing, pairing and command outcomes
(WO-EW, tests E01-E04).

Everything runs against a fake EasyWorship server on the loopback interface
and a fake mDNS answer. Addresses outside loopback are from the documentation
ranges and are never connected to.
"""

import asyncio
import json
import socket

import pytest
from _easyworship_fakes import FakeEasyWorship, make_driver
from fastapi import HTTPException

import app.easyworship.remote_protocol as rp
from app.api import easyworship as easyworship_api
from app.api.setup import ALLOWED_ENV_KEYS
from app.config import settings
from app.director.action_engine import _slide_detail
from app.easyworship.remote_protocol import EWServer, RemoteProtocolDriver, _Advertised, _same_host
from app.easyworship.service import EasyWorshipService, outcome_word
from app.health import registry

ELSEWHERE = "192.0.2.9"


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(settings, "easyworship_confirm_actions", True)
    monkeypatch.setattr(settings, "easyworship_confirm_timeout_seconds", 0.15)
    monkeypatch.setattr(settings, "easyworship_repeat_guard_seconds", 5.0)
    monkeypatch.setattr(settings, "easyworship_schedule_offset", 0)
    monkeypatch.setattr(settings, "slide_verify_enabled", False)
    monkeypatch.setattr(settings, "easyworship_remote_host", None)
    monkeypatch.setattr(settings, "easyworship_remote_port", None)
    monkeypatch.setattr(settings, "easyworship_remote_server_name", None)


@pytest.fixture
async def ew():
    server = FakeEasyWorship()
    await server.start()
    yield server
    await server.stop()


@pytest.fixture
def mdns(monkeypatch):
    """What mDNS answers. ``mdns.servers`` is the list; ``mdns.calls`` counts lookups."""

    class Answer:
        servers: list = []
        calls = 0

    async def discover(timeout, settle=0.0):
        Answer.calls += 1
        return list(Answer.servers)

    monkeypatch.setattr(rp, "discover_servers", discover)
    return Answer


def closed_port() -> int:
    """A loopback port nothing is listening on."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def unpinned(**kwargs) -> RemoteProtocolDriver:
    options = dict(uid="u", device_name="pytest", discovery_seconds=0.1, connect_timeout=0.5)
    options.update(kwargs)
    return RemoteProtocolDriver(**options)


async def started(driver) -> EasyWorshipService:
    service = EasyWorshipService(driver=driver)
    await service.start()
    return service


def readiness_row(monkeypatch, service) -> dict:
    monkeypatch.setattr("app.easyworship.service.easyworship_service", service)
    return registry._easyworship()


# -- E01: no mDNS ------------------------------------------------------------
async def test_e01_nothing_advertised_and_nothing_pinned_is_not_found(mdns, monkeypatch):
    driver = unpinned()

    assert await driver._open_once() is False

    info = driver.connection_info()
    assert info["stage"] == "not_found"
    assert info["discovery"]["result"] == "none"
    assert info["last_error"] == "no EasyWorship remote server is advertised on the network"
    row = readiness_row(monkeypatch, EasyWorshipService(driver=driver))
    assert row["status"] == "down"
    assert row["detail"] == "RemoteProtocolDriver: no EasyWorship server found"


async def test_e01_a_pinned_endpoint_works_with_no_mdns_at_all(ew, mdns):
    driver = make_driver(ew, discovery_seconds=5)
    try:
        assert await driver.connect() is True

        assert mdns.calls == 0
        info = driver.connection_info()
        assert info["stage"] == "paired"
        assert info["endpoint_source"] == "pinned"
        assert info["service_answering"] is True
    finally:
        await driver.disconnect()


async def test_e01_discovery_trouble_is_warned_about_once_per_outage(mdns, monkeypatch):
    warnings = []
    monkeypatch.setattr(rp.logger, "warning", lambda message, **fields: warnings.append(message))
    driver = unpinned()

    for _ in range(4):
        await driver._open_once()

    assert warnings == ["EasyWorship remote server not resolved via mDNS"]


# -- E02: the pinned endpoint ------------------------------------------------
async def test_e02_a_pinned_endpoint_is_never_replaced_by_another_machine(mdns, monkeypatch):
    dead = closed_port()
    attempts = []

    async def refuse(host, port, **kwargs):
        attempts.append((host, port))
        raise ConnectionRefusedError("refused")

    monkeypatch.setattr(asyncio, "open_connection", refuse)
    # Another machine advertises itself, under the very name that is configured.
    mdns.servers = [EWServer(ELSEWHERE, 5555, "Sanctuary", "other-pc.local.", (ELSEWHERE,))]
    driver = RemoteProtocolDriver(
        "127.0.0.1",
        dead,
        uid="u",
        server_name="Sanctuary",
        discovery_seconds=0.1,
        connect_timeout=0.5,
    )

    for _ in range(4):
        assert await driver._open_once() is False

    assert set(attempts) == {("127.0.0.1", dead)}
    assert (driver.host, driver.port) == ("127.0.0.1", dead)
    info = driver.connection_info()
    assert info["stage"] == "service_unreachable"
    assert info["last_error"] == "connect failed: ConnectionRefusedError"
    assert info["named_server_elsewhere"] is True  # reported, not followed


async def test_e02_a_stale_pinned_port_is_refreshed_from_the_same_machine(ew, mdns):
    dead = closed_port()
    mdns.servers = [EWServer("127.0.0.1", ew.port, "Sanctuary")]
    driver = RemoteProtocolDriver(
        "127.0.0.1",
        dead,
        uid="u",
        discovery_seconds=0.1,
        connect_timeout=0.5,
        pair_timeout=2.0,
        backoff=(0.02,),
    )
    try:
        assert await driver.connect() is True

        info = driver.connection_info()
        assert info["endpoint_source"] == "pinned_host"
        assert (info["host"], info["port"]) == ("127.0.0.1", ew.port)
        assert info["pinned_port"] == dead  # what the operator wrote is untouched
        assert mdns.calls == 1  # the pinned address was tried first, on its own
    finally:
        await driver.disconnect()


async def test_e02_with_discovery_off_a_pinned_endpoint_is_simply_retried(mdns):
    dead = closed_port()
    driver = RemoteProtocolDriver(
        "127.0.0.1", dead, uid="u", discovery_seconds=0, connect_timeout=0.5
    )

    for _ in range(3):
        assert await driver._open_once() is False

    assert mdns.calls == 0
    assert (driver.host, driver.port) == ("127.0.0.1", dead)


async def test_e02_a_pinned_host_takes_only_its_own_port_from_mdns(ew, mdns, monkeypatch):
    monkeypatch.setattr(settings, "easyworship_remote_host", "127.0.0.1")
    mdns.servers = [
        EWServer(ELSEWHERE, 1, "Another room"),
        EWServer("127.0.0.1", ew.port, "Sanctuary", "worship-pc.local."),
    ]
    driver = unpinned(pair_timeout=2.0)
    try:
        assert await driver.connect() is True

        info = driver.connection_info()
        assert info["endpoint_source"] == "pinned_host"
        assert (info["host"], info["port"]) == ("127.0.0.1", ew.port)
        assert info["server_name"] == "Sanctuary"
    finally:
        await driver.disconnect()


async def test_e02_a_pinned_host_that_is_not_advertised_is_not_swapped(mdns, monkeypatch):
    monkeypatch.setattr(settings, "easyworship_remote_host", "127.0.0.1")
    mdns.servers = [EWServer(ELSEWHERE, 1, "Another room")]
    driver = unpinned()

    assert await driver._open_once() is False

    assert driver.host == "127.0.0.1"
    assert driver.connection_info()["discovery"]["result"] == "no_match"


def test_e02_a_pinned_host_name_matches_the_advertised_host_name():
    server = EWServer(ELSEWHERE, 1, "Sanctuary", "WORSHIP-PC.local.")

    assert _same_host("worship-pc", server)
    assert _same_host("Worship-PC.local", server)
    assert _same_host(ELSEWHERE, server)
    assert not _same_host("other-pc", server)
    assert not _same_host("Sanctuary", server)  # the service name proves nothing


def test_e02_a_pin_on_any_of_a_machines_addresses_matches():
    server = EWServer("192.0.2.10", 1, "Sanctuary", "", ("192.0.2.10", "192.0.2.11"))

    assert _same_host("192.0.2.11", server)
    assert not _same_host("192.0.2.12", server)


# -- several servers advertised ----------------------------------------------
async def test_several_servers_and_no_name_configured_is_ambiguous(ew, mdns, monkeypatch):
    mdns.servers = [
        EWServer("127.0.0.1", ew.port, "Chapel"),
        EWServer("127.0.0.1", ew.port, "Sanctuary"),
    ]
    driver = unpinned()

    assert await driver._open_once() is False

    assert ew.connections == 0  # no command channel is opened to a guess
    info = driver.connection_info()
    assert info["stage"] == "ambiguous"
    assert [server["name"] for server in info["discovery"]["servers"]] == ["Chapel", "Sanctuary"]
    row = readiness_row(monkeypatch, EasyWorshipService(driver=driver))
    assert row["detail"].endswith("several EasyWorship servers advertised; none chosen")


async def test_several_servers_the_configured_name_chooses(ew, mdns):
    mdns.servers = [EWServer(ELSEWHERE, 1, "Chapel"), EWServer("127.0.0.1", ew.port, "Sanctuary")]
    driver = unpinned(server_name="Sanctuary", pair_timeout=2.0)
    try:
        assert await driver.connect() is True
        assert driver.connection_info()["server_name"] == "Sanctuary"
    finally:
        await driver.disconnect()


def test_several_servers_the_one_paired_with_before_is_kept():
    driver = unpinned()
    driver._paired_server = "Sanctuary"
    servers = [EWServer(ELSEWHERE, 1, "Chapel"), EWServer("127.0.0.1", 2, "Sanctuary")]

    chosen, result = driver._select(servers)

    assert chosen.name == "Sanctuary"
    assert result == "found"


async def test_the_browse_collects_every_server_that_resolves():
    class Info:
        answers = {
            "Chapel._ezwremote._tcp.local.": ("192.0.2.10", 5001, "chapel-pc.local."),
            "Sanctuary._ezwremote._tcp.local.": ("192.0.2.11", 5002, "worship-pc.local."),
        }

        def __init__(self, service_type, name):
            self._answer = self.answers.get(name)

        async def async_request(self, zeroconf, timeout_ms):
            return self._answer is not None

        def parsed_addresses(self):
            return [self._answer[0]]

        @property
        def port(self):
            return self._answer[1]

        @property
        def server(self):
            return self._answer[2]

    added = object()
    seen = _Advertised(None, Info, added)
    for name in (*Info.answers, "Gone._ezwremote._tcp.local."):
        seen.on_change(None, rp.MDNS_SERVICE_TYPE, name, added)
    seen.on_change(None, rp.MDNS_SERVICE_TYPE, "Removed._ezwremote._tcp.local.", object())
    await asyncio.wait_for(seen.first.wait(), 1)
    await asyncio.sleep(0)

    assert seen.servers() == [
        EWServer("192.0.2.10", 5001, "Chapel", "chapel-pc.local.", ("192.0.2.10",)),
        EWServer("192.0.2.11", 5002, "Sanctuary", "worship-pc.local.", ("192.0.2.11",)),
    ]


async def test_the_wizard_lookup_honours_the_server_name(mdns):
    mdns.servers = [
        EWServer("192.0.2.10", 5001, "Chapel"),
        EWServer("192.0.2.11", 5002, "Sanctuary"),
    ]

    assert await rp.discover_easyworship(0.1, "sanctuary") == ("192.0.2.11", 5002, "Sanctuary")
    assert await rp.discover_easyworship(0.1, "Nowhere") is None
    assert await rp.discover_easyworship(0.1) == ("192.0.2.10", 5001, "Chapel")


def test_the_wizard_may_save_the_port_and_the_server_name():
    assert {"EASYWORSHIP_REMOTE_PORT", "EASYWORSHIP_REMOTE_SERVER_NAME"} <= ALLOWED_ENV_KEYS


# -- E03: pairing and command read-back --------------------------------------
async def test_e03_pairing_denied_sends_nothing_and_does_not_storm(monkeypatch):
    server = FakeEasyWorship(pair=False)
    await server.start()
    driver = make_driver(server, connect_timeout=0.2, pair_timeout=0.1, pair_retry_seconds=0.02)
    service = await started(driver)
    try:
        await asyncio.sleep(0.5)

        # 0.02, 0.04, 0.08, ... between requests; unpaced it would be about 40.
        assert 2 <= server.pair_requests <= 7
        assert await service.next_slide() is False
        assert service.last_result()["outcome"] == "not_sent"
        assert server.sent("nextSlide") == 0
        info = service.status()["connection"]
        assert info["stage"] == "not_paired"
        assert info["pairing"] == "not_paired"
        assert info["service_answering"] is True
        assert info["last_error"].startswith("not paired")
        row = readiness_row(monkeypatch, service)
        assert "this device is not paired" in row["detail"]
    finally:
        await service.stop()
        await server.stop()


async def test_e03_a_command_while_unpaired_does_not_ask_to_pair_again():
    server = FakeEasyWorship(pair=False)
    await server.start()
    driver = make_driver(server, connect_timeout=0.2, pair_timeout=0.1)
    try:
        await driver.connect()
        asked = server.pair_requests

        for _ in range(5):
            assert await driver.send_action("next_slide") is False
        await asyncio.sleep(0.05)

        assert server.pair_requests == asked
        assert driver.last_send == "not_sent"
    finally:
        await driver.disconnect()
        await server.stop()


async def test_e03_a_server_that_hangs_up_unpaired_is_retried_less_and_less():
    server = FakeEasyWorship(pair=False, close_unpaired=True)
    await server.start()
    driver = make_driver(
        server,
        connect_timeout=0.5,
        pair_timeout=0.05,
        pair_retry_seconds=0.05,
        backoff=(0.02, 0.04, 0.08, 0.16, 0.32),
    )
    try:
        await driver.connect()
        await asyncio.sleep(0.6)

        # At the first step's pace this would be about 30 connections.
        assert 2 <= server.connections <= 8
        assert driver.connection_info()["retry_attempts"] >= 2
    finally:
        await driver.disconnect()
        await server.stop()


async def test_e03_no_answer_to_the_pairing_request_is_reported_as_such():
    server = FakeEasyWorship(pair=None)
    await server.start()
    driver = make_driver(server, connect_timeout=0.2, pair_timeout=0.1)
    try:
        assert await driver.connect() is False
        info = driver.connection_info()
        assert info["pairing"] == "awaiting_answer"
        assert info["stage"] == "not_paired"
    finally:
        await driver.disconnect()
        await server.stop()


async def test_e03_a_command_is_confirmed_by_the_position_read_back(ew):
    driver = make_driver(ew)
    service = await started(driver)
    try:
        await driver.wait_for(lambda s: s.slide_no == 1, 1.0)

        assert await service.next_slide() is True

        result = service.last_result()
        assert (result["action"], result["outcome"]) == ("next_slide", "confirmed")
        assert service.status()["remote_state"]["slide_no"] == 2
    finally:
        await service.stop()


async def test_e03_a_late_confirmation_is_uncertain_and_the_repeat_is_held(ew):
    ew.status_delay = 0.4  # longer than the confirmation wait
    driver = make_driver(ew)
    service = await started(driver)
    try:
        await driver.wait_for(lambda s: s.slide_no == 1, 1.0)

        assert await service.next_slide() is False
        assert service.last_result()["outcome"] == "uncertain"
        # The operator presses again. EasyWorship did act on the first one.
        assert await service.next_slide() is False
        assert service.last_result()["outcome"] == "suppressed"
        assert ew.sent("nextSlide") == 1

        # The late status arrives: the first press is seen to have worked.
        assert await driver.wait_for(lambda s: s.slide_no == 2, 1.0)
        ew.status_delay = 0.0
        assert await service.next_slide() is True
        assert ew.slide_no == 3  # not 4: nothing was sent twice
    finally:
        await service.stop()


async def test_e03_position_is_forgotten_when_the_link_drops(ew):
    ew.status_on_pair = False
    driver = make_driver(ew)
    try:
        await driver.connect()
        driver._apply_status({"pres_no": 4, "slide_no": 2, "imagehash": "abc"})
        assert driver.state.slide_no == 2

        await ew.drop_clients()
        assert await driver.wait_for(lambda s: not s.connected, 1.0)

        assert driver.state.pres_no is None
        assert driver.state.slide_no is None
        assert driver.state.imagehash is None
    finally:
        await driver.disconnect()


# -- E04: an uncertain command is not sent twice -----------------------------
async def test_e04_disconnected_mid_command_is_uncertain_and_never_replayed(ew):
    ew.drop_on = "nextSlide"
    driver = make_driver(ew)
    service = await started(driver)
    try:
        await driver.wait_for(lambda s: s.slide_no == 1, 1.0)

        assert await service.next_slide() is False

        result = service.last_result()
        assert result["outcome"] == "uncertain"
        assert "connection was lost" in result["detail"]
        # The link comes back by itself. The command is not sent again.
        assert await driver.wait_for(lambda s: s.paired and s.slide_no == 2, 2.0)
        await asyncio.sleep(0.1)
        assert ew.sent("nextSlide") == 1
        assert ew.slide_no == 2
    finally:
        await service.stop()


async def test_e04_a_command_with_no_link_fails_at_once_and_is_never_sent_late(ew):
    driver = make_driver(ew, backoff=(0.3,))
    service = await started(driver)
    try:
        await ew.drop_clients()
        assert await driver.wait_for(lambda s: not s.connected, 1.0)

        loop = asyncio.get_running_loop()
        began = loop.time()
        assert await service.next_slide() is False
        assert loop.time() - began < 0.1  # not held while the link is remade

        assert service.last_result()["outcome"] == "not_sent"
        assert await driver.wait_for(lambda s: s.paired, 2.0)
        await asyncio.sleep(0.1)
        assert ew.sent("nextSlide") == 0
    finally:
        await service.stop()


async def test_e04_the_slide_can_be_recovered_with_an_absolute_jump(ew):
    ew.push_status = False  # EasyWorship moves but never says so
    driver = make_driver(ew)
    service = await started(driver)
    try:
        await driver.wait_for(lambda s: s.slide_no == 1, 1.0)
        assert await service.next_slide() is False
        assert await service.next_slide() is False  # held
        assert ew.sent("nextSlide") == 1

        # An absolute jump cannot overshoot, so it is never held.
        ew.push_status = True
        assert await service.goto_slide(2) is True
        assert service.last_result()["outcome"] == "confirmed"
        assert ew.slide_no == 2
        # Position has been read back: relative moves are allowed again.
        assert await service.next_slide() is True
        assert ew.slide_no == 3
    finally:
        await service.stop()


async def test_e04_the_hold_on_a_repeat_expires(ew, monkeypatch):
    monkeypatch.setattr(settings, "easyworship_repeat_guard_seconds", 0.05)
    ew.push_status = False
    driver = make_driver(ew)
    service = await started(driver)
    try:
        await driver.wait_for(lambda s: s.slide_no == 1, 1.0)
        assert await service.next_slide() is False
        await asyncio.sleep(0.06)

        await service.next_slide()

        assert ew.sent("nextSlide") == 2
        assert service.last_result()["outcome"] == "uncertain"
    finally:
        await service.stop()


async def test_e04_a_different_move_is_not_held(ew):
    ew.push_status = False
    driver = make_driver(ew)
    service = await started(driver)
    try:
        await driver.wait_for(lambda s: s.slide_no == 1, 1.0)
        assert await service.next_slide() is False

        await service.action("prev_slide")

        assert ew.sent("prevSlide") == 1
    finally:
        await service.stop()


async def test_e04_a_command_cut_off_part_way_is_uncertain_not_unsent():
    class Writer:
        def __init__(self):
            self.lines = []

        def write(self, data):
            if len(self.lines) == 1:
                raise ConnectionResetError("reset by 192.0.2.9")
            self.lines.append(data)

        async def drain(self):
            return None

    driver = RemoteProtocolDriver("127.0.0.1", 1, uid="u", discovery_seconds=0)
    driver.state.paired = True
    driver._writer = Writer()

    assert await driver.send_action("next_item") is False  # two messages; the second fails

    assert len(driver._writer.lines) == 1
    assert driver.last_send == "uncertain"


async def test_e04_one_announcement_per_failure(ew, monkeypatch):
    import app.easyworship.service as service_module

    events = []
    monkeypatch.setattr(
        service_module.event_bus, "publish", lambda message: events.append(message["event"])
    )
    ew.push_status = False
    driver = make_driver(ew)
    service = await started(driver)
    try:
        await driver.wait_for(lambda s: s.paired, 1.0)
        events.clear()
        await service.next_slide()  # sent, not confirmed
        await service.next_slide()  # held
        failures = [name for name in events if name != "EASYWORSHIP_STATE"]
        assert failures == ["EASYWORSHIP_UNCONFIRMED", "EASYWORSHIP_COMMAND_FAILED"]
    finally:
        await service.stop()


# -- what callers are told ---------------------------------------------------
class RecordedService:
    def __init__(self, outcome, connected=True):
        self._result = {"action": "next_slide", "outcome": outcome, "detail": "why"}
        self.connected = connected

    def last_result(self):
        return dict(self._result)

    async def next_slide(self):
        return False


@pytest.mark.parametrize(
    "outcome,connected,code",
    [
        ("not_sent", False, 503),
        ("not_sent", True, 502),  # refused for another reason, e.g. an unknown item
        ("suppressed", True, 409),
        ("uncertain", True, 502),
        ("failed", True, 502),
    ],
)
async def test_the_api_says_whether_a_command_may_be_repeated(
    monkeypatch, outcome, connected, code
):
    monkeypatch.setattr(easyworship_api, "easyworship_service", RecordedService(outcome, connected))

    with pytest.raises(HTTPException) as refused:
        await easyworship_api.next_slide()

    assert refused.value.status_code == code
    assert refused.value.detail == f"EasyWorship next_slide {outcome.replace('_', ' ')}: why"


@pytest.mark.parametrize(
    "outcome,words,executed",
    [
        ("not_sent", "not sent", False),
        ("suppressed", "suppressed", False),
        ("uncertain", "uncertain", True),  # may have happened: not proposed again
        ("failed", "failed", True),
        ("confirmed", "failed", True),  # e.g. rolled into the next item and stepped back
    ],
)
def test_the_ai_director_does_not_count_an_unsent_slide_as_executed(outcome, words, executed):
    service = RecordedService(outcome)

    detail = _slide_detail("next_slide", False, service)

    assert detail == f"easyworship next_slide ({words})"
    assert detail.executed is executed
    assert outcome_word(False, service) == words


def test_slide_details_for_a_done_command_and_for_a_service_without_outcomes():
    assert _slide_detail("next_item", True, object()) == "easyworship next_item (ok)"
    assert _slide_detail("next_item", False, object()) == "easyworship next_item (failed)"
    assert outcome_word(True, object()) == "ok"
    assert outcome_word(False, object()) == "failed"


async def test_the_readiness_row_holds_no_address_or_name(mdns, monkeypatch):
    dead = closed_port()
    mdns.servers = [EWServer(ELSEWHERE, 1, "Sanctuary", "worship-pc.local.")]
    driver = RemoteProtocolDriver(
        "127.0.0.1", dead, uid="u", discovery_seconds=0.1, connect_timeout=0.5
    )
    await driver._open_once()

    row = json.dumps(readiness_row(monkeypatch, EasyWorshipService(driver=driver)))

    assert "service not answering" in row
    for private in ("127.0.0.1", str(dead), ELSEWHERE, "Sanctuary", "worship-pc"):
        assert private not in row


async def test_the_first_position_report_is_not_taken_for_a_confirmation():
    server = FakeEasyWorship(slides_per_item=1)  # next_slide cannot move
    server.status_delay = 0.0
    await server.start()
    driver = make_driver(server)
    service = EasyWorshipService(driver=driver)
    try:
        await service.start()
        # Sent the moment pairing completes, before the first status is read.
        assert await service.next_slide() is False
        assert service.last_result()["outcome"] == "uncertain"
    finally:
        await service.stop()
        await server.stop()


def test_the_public_camera_row_holds_no_address():
    row = registry._camera_component(
        [
            {
                "camera_id": 1,
                "name": "Front",
                "host": "192.0.2.31",
                "connected": True,
                "reachable": True,
            }
        ]
    )

    assert row["status"] == "ok"
    assert row["cameras"] == [
        {"camera_id": 1, "name": "Front", "connected": True, "reachable": True}
    ]


def test_a_failing_readiness_probe_does_not_publish_its_error_text():
    def probe():
        raise OSError("cannot reach 192.0.2.31:1259")

    row = registry._safe("cameras", probe)

    assert row == {"status": "degraded", "detail": "probe failed: OSError"}


async def test_pairing_requests_are_paced_across_reconnects():
    """A server that hangs up on an unpaired client is not asked afresh on
    every reconnect: each request can raise a prompt at the EasyWorship PC."""
    server = FakeEasyWorship(pair=False, close_unpaired=True)
    await server.start()
    driver = make_driver(
        server, connect_timeout=0.2, pair_timeout=0.05, pair_retry_seconds=0.1, backoff=(0.02,)
    )
    try:
        await driver.connect()
        await asyncio.sleep(0.6)

        # Waits of 0.1, 0.2, 0.4 s between requests, however often it reconnects.
        assert server.pair_requests <= 4
    finally:
        await driver.disconnect()
        await server.stop()


def test_a_status_with_a_non_finite_position_is_not_a_position():
    driver = RemoteProtocolDriver("127.0.0.1", 1, uid="u", discovery_seconds=0)
    driver._apply_status({"pres_no": 3, "slide_no": 2})

    driver._apply_status({"pres_no": float("inf"), "slide_no": float("nan"), "pres_rowid": True})

    assert (driver.state.pres_no, driver.state.slide_no, driver.state.pres_rowid) == (3, 2, None)


async def test_the_link_asks_the_os_to_notice_a_dead_peer(ew):
    import socket

    driver = make_driver(ew)
    try:
        await driver.connect()
        sock = driver._writer.get_extra_info("socket")
        assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) != 0
    finally:
        await driver.disconnect()
