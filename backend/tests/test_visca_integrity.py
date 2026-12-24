"""VISCA integrity (work order WO-PTZ, tests P01-P04).

P01  a read-only inquiry, not an open socket, makes the camera ready
P02  raw and Sony-header replies are matched to the request that caused them
P03  a lost ACK or completion never produces a second movement
P04  the HTTP-CGI fallback logs in with the configured scheme and is not a
     position readback

Every peer here is a fake in this process; no socket is opened.
"""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from _visca_fakes import (
    ACK,
    COMPLETION,
    ERROR_CANCELLED,
    FakeCamera,
    make_client,
    make_driver,
    make_udp_client,
    udp_reply,
    until,
)

from app.api import websocket as joystick_module
from app.cameras import ptz as ptz_module
from app.cameras import service as cameras
from app.cameras import visca as visca_module
from app.cameras.http_auth import build_http_auth
from app.cameras.ptz import PTZOpticsDriver
from app.cameras.visca import ViscaOutcome, ViscaOverIPClient
from app.events.bus import EventBus

PAN_TILT_INQUIRY = bytes([0x09, 0x06, 0x12])
RECALL = bytes([0x01, 0x04, 0x3F, 0x02])
ABSOLUTE = bytes([0x01, 0x06, 0x02])
PAN_TILT_DATA = visca_module._split_nibbles_16(0x0120) + visca_module._split_nibbles_16(0xFF80)
PAN_TILT_REPLY = bytes([0x90, 0x50]) + PAN_TILT_DATA + b"\xff"
ZOOM_REPLY = bytes([0x90, 0x50]) + visca_module._split_nibbles_16(0x2000) + b"\xff"


async def ready_client(camera: FakeCamera, **kwargs) -> ViscaOverIPClient:
    """A client the camera has already answered once."""
    client = make_client(camera, **kwargs)
    assert await client.connect()
    assert await client.verify()
    return client


def answer_inquiries(seq, payload):
    """UDP camera that answers the pan/tilt inquiry with a Sony header."""
    return [udp_reply(seq, PAN_TILT_REPLY)]


# -- P01: an inquiry, not an open socket, confirms readiness -------------------


async def test_p01_open_udp_socket_is_not_ready_until_the_camera_answers():
    client, transport = make_udp_client(answer_inquiries)
    assert client.connected is True, "the socket is open"
    assert client.ready is False, "but nothing has answered on it"
    health = client.health()
    assert health["verified"] is False and health["last_ok_age"] is None

    assert await client.verify() is True
    assert client.ready is True
    assert transport.sent[0][:2] == b"\x01\x10", "the probe is an inquiry"
    assert transport.sent[0][8:] == bytes([0x81]) + PAN_TILT_INQUIRY + b"\xff"
    health = client.health()
    assert health["verified"] is True
    assert health["last_inquiry_age"] is not None
    assert health["last_ack_age"] is None and health["last_completion_age"] is None


async def test_p01_open_transport_does_not_carry_commands_before_it_is_verified():
    camera = FakeCamera()
    client = make_client(camera)
    assert await client.connect()
    driver, cgi = make_driver(client)

    assert driver.control_mode() != "visca"
    assert await driver.drive(1, 0) is True
    cgi.assert_awaited_once_with("ptzcmd", "right", 12, 12)
    assert camera.sent == [], "nothing went out over the unverified VISCA link"
    await client.close()


async def test_p01_silent_camera_is_never_counted_as_reconnected():
    camera = FakeCamera()
    client = await ready_client(camera, outcomes=[True] * 50)
    camera.drop()
    assert await client.pan_tilt_drive(1, 0) is False

    camera.mode = "silent"  # every reopen succeeds; nothing ever answers
    await until(lambda: client.connect_attempts >= 5)
    assert client.reconnect_count == 0
    assert client.ready is False
    assert client._backoff == client.reconnect_max, "the backoff is not reset by a mere reopen"
    assert client.health()["last_error"] is not None

    camera.mode = "normal"
    await until(lambda: client.ready)
    assert client.reconnect_count == 1
    assert client._backoff == client.reconnect_initial
    assert client.reconnecting is False
    await client.close()


async def test_p01_reconnect_probe_is_a_read_only_inquiry():
    camera = FakeCamera()
    client = await ready_client(camera, outcomes=[True, True])
    camera.drop()
    await client.get_zoom()  # notices the drop
    camera.sent.clear()

    await until(lambda: client.ready)
    assert camera.commands() == [PAN_TILT_INQUIRY]
    await client.close()


async def test_p01_driver_connect_moves_nothing(monkeypatch):
    """Connecting used to send a CGI ``ptzstop`` as its reachability probe."""
    camera = FakeCamera()
    client = make_client(camera)
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        return httpx.Response(200)

    monkeypatch.setattr(ptz_module, "ViscaOverIPClient", lambda *args, **kwargs: client)
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kwargs: real_client(transport=httpx.MockTransport(handler))
    )

    driver = PTZOpticsDriver()
    assert await driver.connect("camera.test") is True

    assert camera.commands() == [PAN_TILT_INQUIRY]
    assert requests == ["http://camera.test/"], "one GET of the web root, no CGI command"
    assert driver.control_mode() == "visca"
    assert driver.health()["http_cgi"]["probe_ok"] is True
    await driver.disconnect()


# -- P02: raw and Sony-header replies are matched to their request ------------


async def test_p02_sony_reply_with_a_wrong_length_field_is_discarded():
    def script(seq, payload):
        truncated = b"\x01\x11\x00\x0b" + seq.to_bytes(4, "big") + PAN_TILT_REPLY[:5]
        return [truncated, udp_reply(seq, PAN_TILT_REPLY)]

    client, _ = make_udp_client(script)
    assert await client.get_pan_tilt() == (0x0120, -128)
    assert client.malformed_discarded == 1
    assert client.stale_discarded == 0


async def test_p02_wrong_sequence_is_counted_and_does_not_verify():
    client, _ = make_udp_client(lambda seq, payload: [udp_reply(seq + 3, PAN_TILT_REPLY)])
    assert await client.verify() is False
    assert client.ready is False
    assert client.health()["stale_discarded"] == 1


async def test_p02_raw_framing_sends_bare_visca_and_reads_bare_replies():
    seen = []

    def script(seq, payload):
        seen.append(seq)
        return [PAN_TILT_REPLY] if payload[1] == 0x09 else [ACK, COMPLETION]

    client, transport = make_udp_client(script, udp_framing="raw")
    assert client.framing == "udp-raw"
    assert await client.verify() is True
    assert await client.zoom_drive(1, 2) is True
    assert transport.sent[0] == bytes([0x81]) + PAN_TILT_INQUIRY + b"\xff", "no Sony header"
    assert seen == [None, None]
    assert client._seq == 41, "no sequence number is spent on raw frames"


def test_p02_framing_has_to_be_named_explicitly():
    with pytest.raises(ValueError, match="udp_framing"):
        ViscaOverIPClient("camera.test", use_udp=True, udp_framing="auto")


async def test_p02_answer_to_another_inquiry_is_not_read_as_zoom():
    camera = FakeCamera()
    client = await ready_client(camera)
    camera.inject = [PAN_TILT_REPLY]  # a late pan/tilt answer is still in the pipe
    assert await client.get_zoom() == 0x2000
    assert client.stale_discarded == 1
    await client.close()


async def test_p02_reply_with_data_that_is_not_nibbles_is_no_position():
    camera = FakeCamera()
    client = await ready_client(camera)
    camera.inquiry_silent = True
    camera.inject = [bytes([0x90, 0x50, 0x00, 0x01, 0x7F, 0x00, 0xFF])]
    assert await client.get_zoom() is None
    await client.close()


async def test_p02_malformed_packet_is_dropped_and_the_real_ack_still_counts():
    camera = FakeCamera()
    client = await ready_client(camera)
    camera.inject = [bytes([0x00, 0x41, 0xFF]), b"\xff"]
    assert await client.pan_tilt_drive(1, 0) is True
    assert client.malformed_discarded == 2
    await client.close()


async def test_p02_late_ack_is_not_taken_for_the_next_commands_ack():
    """Without a sequence number a late ACK looks like the next command's ACK."""
    camera = FakeCamera()
    client = await ready_client(camera, max_consecutive_timeouts=5)
    camera.ack_delay = 0.08  # longer than the 0.05 s ACK window
    assert await client.pan_tilt_drive(1, 0) is False
    assert client.last_outcome is ViscaOutcome.NO_ACK

    await asyncio.sleep(0.1)  # the late ACK and completion are now waiting to be read
    camera.mode = "silent"
    assert await client.pan_tilt_drive(-1, 0) is False, "the old ACK must not answer this one"
    assert client.stale_discarded >= 1
    await client.close()


# -- P03: lost ACK / completion never moves the camera twice -------------------


async def test_p03_link_lost_after_ack_is_uncertain_and_never_replayed():
    camera = FakeCamera()
    client = await ready_client(camera)
    driver, cgi = make_driver(client)

    camera.mode = "ack_then_drop"
    assert await driver.move_to_preset(4) is False
    cgi.assert_not_called()
    assert client.last_outcome is ViscaOutcome.UNCERTAIN
    assert client.health()["uncertain_commands"] == 1
    health = driver.health()
    assert health["uncertain_commands"] == 1
    assert health["last_command"]["result"] == "uncertain"
    assert health["last_command"]["confirmed"] is False
    assert [c[:4] for c in camera.commands()].count(RECALL) == 1
    await client.close()


async def test_p03_save_preset_is_not_replayed_after_an_ack_either():
    camera = FakeCamera()
    client = await ready_client(camera)
    driver, cgi = make_driver(client)
    camera.mode = "ack_then_drop"
    assert await driver.save_preset(2) is False
    cgi.assert_not_called()
    await client.close()


async def test_p03_command_the_camera_never_acked_falls_back_exactly_once():
    camera = FakeCamera()
    client = await ready_client(camera)
    driver, cgi = make_driver(client)

    camera.mode = "silent"
    assert await driver.move_to_preset(3) is True
    cgi.assert_awaited_once_with("ptzcmd", "poscall", 3)
    assert client.last_outcome is ViscaOutcome.NO_ACK
    assert driver.health()["last_command"] == {
        "action": "recall",
        "path": "cgi",
        "result": "sent",
        "confirmed": False,
        "age": driver.health()["last_command"]["age"],
    }
    await client.close()


async def test_p03_completion_that_never_comes_is_accepted_and_counted():
    camera = FakeCamera()
    client = await ready_client(camera, completion_timeout=0.05)
    driver, cgi = make_driver(client)
    camera.completion_delay = 0.3
    assert await driver.move_to_preset(4) is True
    cgi.assert_not_called()
    assert client.last_outcome is ViscaOutcome.ACCEPTED
    assert client.health()["unconfirmed_completions"] == 1
    assert driver.health()["last_command"]["confirmed"] is False
    await client.close()


async def test_p03_error_about_an_earlier_command_does_not_refuse_this_one():
    """"Cancelled" can only concern a command the camera had accepted. Taking
    it for a refusal of the next one sent that one again over HTTP."""
    camera = FakeCamera()
    client = await ready_client(camera)
    driver, cgi = make_driver(client)
    camera.inject = [ERROR_CANCELLED]  # arrives ahead of this command's ACK

    assert await driver.move_to_preset(2) is True

    cgi.assert_not_called()
    assert client.last_outcome is ViscaOutcome.COMPLETED
    assert client.stale_discarded >= 1
    await client.close()


async def test_p03_error_after_the_ack_is_uncertain_and_never_replayed():
    camera = FakeCamera()
    client = await ready_client(camera)
    driver, cgi = make_driver(client)
    camera.mode = "ack_then_error"

    assert await driver.move_to_preset(4) is False

    cgi.assert_not_called()
    assert client.last_outcome is ViscaOutcome.UNCERTAIN
    assert client.health()["uncertain_commands"] == 1
    await client.close()


async def test_p03_error_on_another_socket_after_the_ack_is_not_this_commands():
    camera = FakeCamera()
    client = await ready_client(camera)
    driver, cgi = make_driver(client)
    camera.completion_delay = 0.06

    move = asyncio.create_task(driver.move_to_preset(4))
    await until(lambda: client.last_reply_at["ack"] is not None)
    camera.reader.feed_data(bytes([0x90, 0x62, 0x04, 0xFF]))  # socket 2; ours is 1

    assert await move is True
    assert client.last_outcome is ViscaOutcome.COMPLETED
    cgi.assert_not_called()
    await client.close()


async def test_p03_late_completion_of_an_unacked_command_does_not_complete_the_next():
    camera = FakeCamera()
    client = await ready_client(camera, max_consecutive_timeouts=5, completion_timeout=0.05)
    camera.mode = "silent"
    assert await client.recall_preset(3) is ViscaOutcome.NO_ACK

    # The first recall did reach the camera; its completion turns up now.
    camera.mode = "normal"
    camera.inject = [COMPLETION]
    camera.completion_delay = 0.3  # this command's own completion is still far off
    outcome = await client.recall_preset(4)

    assert outcome is ViscaOutcome.ACCEPTED, "the other command's completion is not this one's"
    assert client.stale_discarded >= 1
    await client.close()


async def test_p03_transport_closed_under_a_sent_command_is_uncertain():
    camera = FakeCamera()
    client = await ready_client(camera, completion_timeout=1.0)
    driver, cgi = make_driver(client)
    camera.completion_delay = 0.5

    move = asyncio.create_task(driver.move_to_preset(4))
    await until(lambda: client.last_reply_at["ack"] is not None)
    await client.close()

    assert await move is False
    assert client.last_outcome is ViscaOutcome.UNCERTAIN
    cgi.assert_not_called()


async def test_udp_datagrams_nobody_is_reading_do_not_pile_up():
    loop = asyncio.get_running_loop()
    camera, _ = await loop.create_datagram_endpoint(
        asyncio.DatagramProtocol, local_addr=("127.0.0.1", 0)
    )
    port = camera.get_extra_info("sockname")[1]
    client = ViscaOverIPClient("127.0.0.1", port, use_udp=True)
    await client._open_udp()
    try:
        ours = client._udp_transport.get_extra_info("sockname")
        for _ in range(300):
            camera.sendto(ACK, ours)
        await until(lambda: client.stale_discarded > 0)

        assert client._udp_queue.qsize() <= visca_module._UDP_QUEUE_MAX
    finally:
        client._udp_transport.close()
        camera.close()


async def test_p03_completed_move_is_the_only_confirmed_result():
    camera = FakeCamera()
    client = await ready_client(camera)
    driver, _ = make_driver(client)
    assert await driver.move_to_preset(4) is True
    assert driver.health()["last_command"]["result"] == "completed"
    assert driver.health()["last_command"]["confirmed"] is True
    await client.close()


async def test_p03_owed_completion_is_forgotten_after_a_while(monkeypatch):
    camera = FakeCamera()
    client = await ready_client(camera, completion_timeout=0.02)
    monkeypatch.setattr(visca_module, "_STALE_COMPLETION_TTL", 0.05)
    camera.completion_delay = 5.0  # never arrives within the test
    assert await client.preset_recall(1) is True
    assert client._stale_completions == 1
    await asyncio.sleep(0.08)
    assert client._stale_completions == 0, "a completion that never came is not owed for ever"
    await client.close()


async def test_p03_cancelled_caller_leaves_the_exchange_to_finish():
    camera = FakeCamera()
    client = await ready_client(camera, completion_timeout=1.0)
    camera.completion_delay = 0.1

    recall = asyncio.create_task(client.preset_recall(5))
    await asyncio.sleep(0.03)  # ACKed, waiting for the completion
    recall.cancel()
    with pytest.raises(asyncio.CancelledError):
        await recall

    camera.completion_delay = 0.0
    # The abandoned exchange still reads its own completion, so the next
    # command is answered by its own replies.
    assert await client.get_pan_tilt() == (0x0120, -128)
    assert await client.pan_tilt_drive(1, 0) is True
    assert client._stale_completions == 0 and client.stale_discarded == 0
    await client.close()


async def test_p03_command_cancelled_while_queued_is_never_sent():
    camera = FakeCamera()
    client = await ready_client(camera, completion_timeout=1.0)
    camera.completion_delay = 0.1

    recall = asyncio.create_task(client.preset_recall(5))
    await asyncio.sleep(0.02)
    queued = asyncio.create_task(client.pan_tilt_drive(1, 0))  # waits for the lock
    await asyncio.sleep(0.01)
    queued.cancel()
    with pytest.raises(asyncio.CancelledError):
        await queued

    assert await recall is True
    await asyncio.sleep(0.02)
    assert [c[:3] for c in camera.commands()].count(bytes([0x01, 0x06, 0x01])) == 0
    await client.close()


async def test_p03_stop_goes_ahead_of_a_long_move():
    camera = FakeCamera()
    client = await ready_client(camera, completion_timeout=2.0)
    camera.completion_delay = 0.4  # a long preset move

    recall = asyncio.create_task(client.preset_recall(5))
    await asyncio.sleep(0.03)
    camera.completion_delay = 0.0
    started = time.monotonic()
    assert await client.pan_tilt_stop() is True
    assert time.monotonic() - started < 0.2, "the stop did not wait for the move to finish"

    assert await recall is True, "the move was accepted; only the wait was given up"
    assert client.health()["unconfirmed_completions"] == 0
    assert client.preempted_waits == 1

    await asyncio.sleep(0.45)  # the move's own completion arrives late
    assert await client.pan_tilt_drive(1, 0) is True
    assert client._stale_completions == 0
    await client.close()


async def test_p03_one_axis_move_is_not_sent_when_the_position_cannot_be_read():
    """It used to assume 0 for the other axis and drive the camera there."""
    camera = FakeCamera()
    client = await ready_client(camera)
    driver, cgi = make_driver(client)
    camera.inquiry_silent = True

    assert await driver.move_absolute(pan_deg=10.0) is False
    assert not any(c[:3] == ABSOLUTE for c in camera.commands())
    cgi.assert_not_called()

    camera.inquiry_silent = False
    assert await driver.move_absolute(pan_deg=10.0) is True
    sent = next(c for c in camera.commands() if c[:3] == ABSOLUTE)
    assert sent[5:9] == visca_module._split_nibbles_16(144), "pan 10 degrees"
    assert sent[9:13] == visca_module._split_nibbles_16(0xFF80), "tilt kept where it was"
    await client.close()


async def test_p03_stop_is_sent_on_both_paths_when_visca_does_not_confirm_it():
    camera = FakeCamera()
    client = await ready_client(camera, max_consecutive_timeouts=5)
    driver, cgi = make_driver(client)
    camera.mode = "silent"

    assert await driver.stop() is True
    assert [call.args[1] for call in cgi.await_args_list] == ["ptzstop", "zoomstop"]
    await client.close()


@pytest.fixture
async def service_and_events(monkeypatch):
    bus = EventBus()
    monkeypatch.setattr(cameras, "event_bus", bus)
    return cameras.CameraService(), await bus.subscribe()


async def test_p03_service_flags_the_uncertain_move_and_forgets_the_preset(service_and_events):
    service, queue = service_and_events
    camera = FakeCamera()
    client = await ready_client(camera)
    driver, cgi = make_driver(client)
    service.register_camera(7, "camera.test")
    service._drivers[7] = driver

    assert await service.move_to_preset(7, 2) is True
    assert service.get_current_preset(7) == 2

    camera.mode = "ack_then_drop"
    assert await service.move_to_preset(7, 4) is False
    assert service.get_current_preset(7) is None, "the camera is somewhere between two shots"
    assert queue.get_nowait() == {
        "event": "TOOL_EXECUTION_FAILED",
        "payload": {"camera_id": 7, "action": "camera_move_to_preset", "outcome": "uncertain"},
    }
    cgi.assert_not_called()
    await client.close()


async def test_p03_reconnecting_a_camera_closes_the_driver_it_replaces(
    service_and_events, monkeypatch
):
    service, _ = service_and_events
    service.register_camera(7, "camera.test", visca_framing="raw", http_auth="basic")
    built = []

    def build(**kwargs):
        driver = SimpleNamespace(
            options=kwargs, connect=AsyncMock(return_value=True), disconnect=AsyncMock()
        )
        built.append(driver)
        return driver

    monkeypatch.setattr(cameras, "PTZOpticsDriver", build)
    assert await service.connect_camera(7)
    assert await service.connect_camera(7)

    built[0].disconnect.assert_awaited_once()
    built[1].disconnect.assert_not_awaited()
    assert built[1].options["udp_framing"] == "raw"
    assert built[1].options["auth_scheme"] == "basic"


# -- joystick dead-man switch ---------------------------------------------------


class FakeSocket:
    def __init__(self):
        self.sent: list[dict] = []

    async def send_json(self, message: dict) -> None:
        self.sent.append(message)


@pytest.fixture
def joystick(monkeypatch):
    service = SimpleNamespace(
        drive_camera=AsyncMock(return_value=True), stop_camera=AsyncMock(return_value=True)
    )
    monkeypatch.setattr(joystick_module, "camera_service", service)
    socket = FakeSocket()
    return joystick_module._JoystickSession(socket, 1), service, socket


async def test_p03_dead_man_stays_armed_when_a_drive_was_not_confirmed(joystick):
    """The drive may have reached the camera although its ACK was lost."""
    session, service, socket = joystick
    service.drive_camera.return_value = False
    await session.handle({"action": "drive", "pan": 1})
    assert session.armed is True
    assert socket.sent[-1] == {"ok": False, "action": "drive", "moving": False}

    await session.deadman_stop()
    service.stop_camera.assert_awaited_once_with(1)
    assert session.armed is False
    assert socket.sent[-1] == {"type": "timeout_stop", "ok": True}


async def test_p03_dead_man_retries_a_failed_stop_a_bounded_number_of_times(joystick):
    session, service, socket = joystick
    await session.handle({"action": "drive", "tilt": -1})
    service.stop_camera.return_value = False

    for _ in range(joystick_module._DEADMAN_STOP_RETRIES):
        await session.deadman_stop()
        assert session.armed is True
    await session.deadman_stop()
    assert session.armed is False, "it gives up after the last retry"
    assert service.stop_camera.await_count == joystick_module._DEADMAN_STOP_RETRIES + 1


async def test_p03_unconfirmed_stop_keeps_the_switch_armed_and_closing_stops_again(joystick):
    session, service, socket = joystick
    await session.handle({"action": "drive", "zoom": 1})
    service.stop_camera.return_value = False
    await session.handle({"action": "stop"})
    assert session.armed is True

    service.stop_camera.return_value = True
    await session.close()
    assert service.stop_camera.await_count == 2
    assert session.armed is False


async def test_p03_closing_keeps_asking_for_a_stop_until_one_is_confirmed(joystick, monkeypatch):
    """Nothing more arrives on a closed socket, so close is the last chance."""
    monkeypatch.setattr(joystick_module, "_CLOSE_STOP_PAUSE_SECONDS", 0)
    session, service, socket = joystick
    await session.handle({"action": "drive", "pan": 1})
    service.stop_camera.side_effect = [OSError("link down"), False, True]

    await session.close()

    assert service.stop_camera.await_count == 3
    assert session.armed is False


async def test_p03_closing_gives_up_after_the_retries_and_stays_armed(joystick, monkeypatch):
    monkeypatch.setattr(joystick_module, "_CLOSE_STOP_PAUSE_SECONDS", 0)
    session, service, socket = joystick
    await session.handle({"action": "drive", "pan": 1})
    service.stop_camera.return_value = False

    await session.close()

    assert service.stop_camera.await_count == joystick_module._DEADMAN_STOP_RETRIES + 1
    assert session.armed is True


async def test_p03_closing_an_idle_session_sends_nothing(joystick):
    session, service, socket = joystick

    await session.close()

    service.stop_camera.assert_not_awaited()


async def test_p03_released_stick_disarms_and_unknown_actions_are_refused(joystick):
    session, service, socket = joystick
    await session.handle({"action": "drive", "pan": 1})
    await session.handle({"action": "drive", "pan": 0, "tilt": 0, "zoom": 0})
    assert session.armed is False
    await session.handle({"action": "keepalive"})
    assert socket.sent[-1] == {"ok": True, "action": "keepalive", "moving": False}
    await session.handle({"action": "spin"})
    assert socket.sent[-1] == {"ok": False, "error": "unknown action: spin"}
    await session.close()
    service.stop_camera.assert_not_awaited()


# -- P04: authorized HTTP-CGI fallback -----------------------------------------

DIGEST_CHALLENGE = 'Digest realm="camera", nonce="0a1b2c3d", qop="auth", algorithm=SHA-256'


class FakeCgi:
    """The camera's web server: accepts a Digest login, records what it was sent."""

    def __init__(self, accept: bool = True):
        self.accept = accept
        self.logins: list[str] = []
        self.paths: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        login = request.headers.get("Authorization", "")
        self.logins.append(login.split(" ", 1)[0])
        if self.accept and login.startswith("Digest "):
            self.paths.append(request.url.raw_path.decode())
            return httpx.Response(200)
        return httpx.Response(401, headers={"WWW-Authenticate": DIGEST_CHALLENGE})


def cgi_driver(server: FakeCgi, scheme: str = "digest") -> PTZOpticsDriver:
    driver = PTZOpticsDriver(auth_scheme=scheme)
    driver._host = "camera.test"
    driver._client = httpx.AsyncClient(
        transport=httpx.MockTransport(server),
        auth=build_http_auth("operator", "sample-pass", scheme),
    )
    return driver


async def test_p04_fallback_recall_answers_the_digest_challenge():
    server = FakeCgi()
    driver = cgi_driver(server)

    assert await driver.move_to_preset(3) is True
    assert server.paths == ["/cgi-bin/ptzctrl.cgi?ptzcmd&poscall&3"]
    assert server.logins == ["", "Digest"], "one challenge, one authorized request"
    last = driver.health()["last_command"]
    assert (last["path"], last["result"], last["confirmed"]) == ("cgi", "sent", False)
    await driver.disconnect()


async def test_p04_rejected_digest_login_is_never_retried_as_basic():
    server = FakeCgi(accept=False)
    driver = cgi_driver(server)

    assert await driver.move_to_preset(3) is False
    assert await driver.stop() is False
    assert "Basic" not in server.logins
    health = driver.health()["http_cgi"]
    assert health["auth_rejected"] == 3
    assert health["auth_scheme"] == "digest" and health["basic_auth"] is False
    await driver.disconnect()


async def test_p04_basic_is_used_only_when_it_is_the_configured_scheme():
    server = FakeCgi(accept=False)
    driver = cgi_driver(server, scheme="basic")
    assert await driver.move_to_preset(1) is False
    assert server.logins == ["Basic"]
    assert driver.health()["http_cgi"]["basic_auth"] is True
    await driver.disconnect()


async def test_p04_rejected_login_is_reported_once_and_without_the_login(monkeypatch):
    lines: list[tuple] = []
    monkeypatch.setattr(
        ptz_module.logger, "warning", lambda message, **fields: lines.append((message, fields))
    )
    server = FakeCgi(accept=False)
    driver = cgi_driver(server)
    await driver.move_to_preset(1)
    await driver.move_to_preset(2)

    assert len(lines) == 1
    text = repr(lines)
    assert "sample-pass" not in text and "operator" not in text and "nonce" not in text
    await driver.disconnect()


async def test_p04_http_status_is_reachability_not_a_position():
    driver = cgi_driver(FakeCgi())
    status = await driver.get_status()
    assert status["connected"] is True, "the web server answered"
    assert status["control_path"] == "http"
    assert status["position_known"] is False, "which says nothing about where the camera points"
    assert (status["pan"], status["tilt"], status["zoom"]) == (0.0, 0.0, 0.0)
    assert driver.control_mode() == "cgi"
    await driver.disconnect()


# -- configuration reaches the driver ------------------------------------------


def test_camera_framing_and_login_scheme_come_from_the_rig_profile():
    from app.rig.profile import CameraSpec

    spec = CameraSpec(
        id=2,
        host="camera.test",
        atem_input=2,
        visca_udp=True,
        visca_framing="raw",
        snapshot_auth="basic",
    )
    service = cameras.CameraService()
    profile = SimpleNamespace(cameras=[spec])
    assert cameras.register_from_profile(service, profile, connect=False) == [2]
    assert service._cameras[2]["visca_framing"] == "raw"
    assert service._cameras[2]["http_auth"] == "basic"

    with pytest.raises(ValueError):
        CameraSpec(id=2, host="camera.test", atem_input=2, visca_framing="guess")
