"""Missing audio is "unknown", never "silent" (work order WO-AUDIO, tests M01-M05).

M01  the meter feed refuses or drops: one alert per outage, bounded redial
M02  stale or missing meters do not end a song, a cue or the service
M04  real, measured silence still does
M05  recovery needs fresh meters; roles map to their own channels

(M03, the USB device, is in test_usb_capture.py.)
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import app.audio.audio_observer as observer_module
import app.mixer.service as mixer
from app.ai.prompt_builder import render_speaking
from app.audio.audio_observer import AudioObserver
from app.audio.yamaha_capture import configured_role_channels
from app.config import settings
from app.director.action_engine import ActionEngine
from app.director.action_models import DirectorAction, DirectorActionType
from app.director.service_end import ServiceEndRecognizer
from app.domain.observations import AudioObservation
from app.domain.service_context import ServiceContext
from app.events.bus import EventBus
from app.health import registry
from app.mixer.service import MixerService
from app.policy.engine import PolicyEngine
from app.services import timing


def meters(*pairs) -> str:
    return json.dumps({"type": "meters", "data": [{"channel": c, "rms_db": v} for c, v in pairs]})


@pytest.fixture
def clock(monkeypatch):
    """A clock the test moves by hand; ``asyncio.sleep`` in the mixer advances it."""
    now = {"t": 1000.0}
    monkeypatch.setattr(mixer.time, "monotonic", lambda: now["t"])

    async def sleep(seconds):
        now["t"] += seconds

    monkeypatch.setattr(mixer.asyncio, "sleep", sleep)
    monkeypatch.setattr(settings, "mixer_meter_stale_seconds", 1.0)
    monkeypatch.setattr(settings, "song_end_silence_db", -45.0)
    return now


def live_service(*pairs) -> MixerService:
    service = MixerService(mock=False)
    service._connected = True
    service._connected_at = mixer.time.monotonic()
    if pairs:
        service._ingest(meters(*pairs))
    return service


def keep_feeding(service: MixerService, clock: dict, levels):
    """Replace the mixer's sleep with one that also delivers the next meters."""
    readings = iter(levels)

    async def sleep(seconds):
        clock["t"] += seconds
        level = next(readings, None)
        if level is not None:
            service._ingest(meters((1, level)))

    return sleep


# -- M01: the feed refuses or drops ---------------------------------------------


class RefusingFeed:
    async def __aenter__(self):
        raise ConnectionRefusedError("refused")

    async def __aexit__(self, *args):
        pass


async def test_m01_refused_feed_alerts_once_and_backs_off(monkeypatch):
    import websockets

    bus = EventBus()
    monkeypatch.setattr(mixer, "event_bus", bus)
    queue = await bus.subscribe()
    monkeypatch.setattr(websockets, "connect", lambda url: RefusingFeed())
    monkeypatch.setattr(timing.random, "random", lambda: 0.0)  # no jitter: exact delays
    waits: list[float] = []

    async def sleep(seconds):
        waits.append(seconds)
        if len(waits) == 7:
            raise asyncio.CancelledError

    monkeypatch.setattr(mixer.asyncio, "sleep", sleep)
    warnings: list[str] = []
    monkeypatch.setattr(mixer.logger, "warning", lambda message, **fields: warnings.append(message))

    service = MixerService(mock=False)
    with pytest.raises(asyncio.CancelledError):
        await service._reader_loop()

    assert waits == [2.0, 4.0, 8.0, 16.0, 30.0, 30.0, 30.0], "doubles, then holds at the cap"
    events = [queue.get_nowait()["event"] for _ in range(queue.qsize())]
    assert events == ["MIXER_CONNECTION_FAILED", "PERCEPTION_DEGRADED"], "once per outage"
    assert len(warnings) == 2, "one for the lost feed, one for the stale meters"
    status = service.status()
    assert status["availability"] == "disconnected"
    assert status["reconnect_attempts"] == 6


async def test_m01_redial_delay_is_jittered(monkeypatch):
    import websockets

    monkeypatch.setattr(mixer.event_bus, "publish", lambda message: None)
    monkeypatch.setattr(websockets, "connect", lambda url: RefusingFeed())
    monkeypatch.setattr(timing.random, "random", lambda: 1.0)
    sleep = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(mixer.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await MixerService(mock=False)._reader_loop()
    sleep.assert_awaited_once_with(2.0 * (1 + mixer.RECONNECT_JITTER))


def test_m01_malformed_frames_are_counted_and_never_become_silence(clock):
    service = live_service((1, -20.0))
    for frame in (
        "not json",
        "null",
        "[1, 2]",
        json.dumps({"type": "meters", "data": "loud"}),
        json.dumps(
            {"type": "meters", "data": [None, {"channel": 2}, {"channel": 3, "rms_db": "x"}]}
        ),
        json.dumps({"type": "meters", "data": [{"channel": 4, "rms_db": float("nan")}]}),
    ):
        service._ingest(frame)

    assert service.status()["malformed_frames"] == 8
    assert service.levels() == {1: -20.0}, "a meter without a level is not a reading of -90"
    assert service.channel_state(2) == "unknown"
    assert service.connected, "a bad frame does not drop the feed"


# -- M02: stale or missing is unknown, not silent --------------------------------


def test_m02_stale_channel_is_unknown_and_keeps_its_number_only_for_display(clock):
    service = live_service((1, -20.0))
    assert service.channel_state(1) == "active"
    assert service.channel_level(1) == -20.0

    clock["t"] += 2.0  # older than the 1 s limit
    assert service.channel_level(1) is None
    assert service.channel_available(1) is False
    assert service.channel_state(1) == "unknown"
    assert service.channel_active(1) is False
    assert service.channel_rms(1) == -90.0, "a number for old callers, not evidence"
    assert service.availability() == "stale"


def test_m02_connected_feed_that_never_sends_meters_becomes_stale(clock):
    service = live_service()
    assert service.availability() == "no_meters"
    assert service.stale is False, "it has only just connected"
    assert registry._mixer()["status"] in {
        "ok",
        "mock",
        "down",
        "degraded",
    }  # singleton; shape only

    clock["t"] += 1.5
    assert service.stale is True
    assert service.availability() == "stale"


def test_m02_readiness_is_not_green_for_an_open_socket_without_meters(clock, monkeypatch):
    service = live_service()
    monkeypatch.setattr(mixer, "mixer_service", service)
    row = registry._mixer()
    assert row["status"] == "degraded"
    assert row["detail"] == "meter feed connected; no meters received yet"

    service._ingest(meters((1, -30.0)))
    assert registry._mixer()["status"] == "ok"


async def test_m02_feed_lost_in_the_middle_of_a_song_does_not_end_it(clock):
    service = live_service((1, -10.0))  # the band is playing
    # ...and then the feed says nothing more for the rest of the wait.
    ended = await service.wait_for_song_end([1], hold_seconds=1.0, max_wait_seconds=10.0)
    assert ended is False


async def test_m02_song_that_was_never_heard_does_not_end(clock):
    service = live_service()
    assert await service.wait_for_song_end([1], hold_seconds=0.5, max_wait_seconds=5.0) is False


async def test_m02_a_gap_in_the_meters_restarts_the_silence_hold(clock, monkeypatch):
    service = live_service((1, -10.0))
    # Quiet for 0.8 s, then 2 s with no meters at all, then quiet again for 0.6 s:
    # 1.4 s of measured silence in total, but never 1.0 s without a gap.
    levels = [-80.0] * 4 + [None] * 10 + [-80.0] * 3 + [-10.0] * 40
    monkeypatch.setattr(mixer.asyncio, "sleep", keep_feeding(service, clock, levels))
    assert await service.wait_for_song_end([1], hold_seconds=1.0, max_wait_seconds=8.0) is False


def test_m02_observer_records_unavailable_not_stopped(monkeypatch):
    bus_events: list[dict] = []
    monkeypatch.setattr(observer_module.event_bus, "publish", bus_events.append)
    context = ServiceContext()
    monkeypatch.setattr(observer_module, "service_context", context)
    monkeypatch.setattr(settings, "speech_active_db", -40.0)
    monkeypatch.setattr(settings, "speech_silence_hold_seconds", 0.0)
    observer = AudioObserver()

    observer._observe_meter(1, "pastor", -20.0)
    assert context.speaking_roles["pastor"]["speaking"] is True
    spoke_at = context.speaking_roles["pastor"]["last_spoke_at"]

    for _ in range(3):  # the meters go away while the pastor is mid-sentence
        observer._observe_meter(1, "pastor", None)

    names = [event["event"] for event in bus_events]
    assert names == ["AUDIO_STARTED", "AUDIO_UNAVAILABLE"], "no AUDIO_STOPPED, and only one notice"
    assert bus_events[-1]["payload"]["available"] is False
    entry = context.speaking_roles["pastor"]
    assert entry["speaking"] is False and entry["available"] is False
    assert entry["last_spoke_at"] == spoke_at, "losing the audio is not the moment he stopped"
    assert context.silent_for("pastor") is None
    assert context.audio_available("pastor") is False
    assert observer.speaking_roles["pastor"]["available"] is False
    assert 1 not in observer._meter_vads, "the VAD starts clean when meters return"

    observer._observe_meter(1, "pastor", -20.0)
    assert [event["event"] for event in bus_events][-1] == "AUDIO_STARTED"
    assert context.speaking_roles["pastor"] == {**entry, "speaking": True, "available": True} | {
        "since": context.speaking_roles["pastor"]["since"],
        "last_spoke_at": context.speaking_roles["pastor"]["last_spoke_at"],
    }


def test_m02_prompt_says_unknown_instead_of_silent():
    from datetime import datetime, timezone

    snapshot = {
        "speaking_roles": {
            "pastor": {"speaking": False, "available": False, "last_spoke_at": 10.0},
            "liturgist": {"speaking": False, "available": True, "last_spoke_at": None},
        }
    }
    lines = render_speaking(snapshot, datetime.now(timezone.utc))
    assert lines[0] == "- pastor: UNKNOWN (no audio for this role; not evidence of silence)"
    assert lines[1] == "- liturgist: silent (has not spoken)"


def cut_action() -> DirectorAction:
    return DirectorAction(
        type=DirectorActionType.ATEM_CUT, target="2", confidence=0.9, reason="test"
    )


def test_m02_ai_cut_is_held_when_the_on_air_role_has_no_audio(monkeypatch):
    import app.director.action_engine as action_engine

    context = ServiceContext()
    context.current_camera_role = "pastor"
    monkeypatch.setattr(action_engine, "service_context", context)
    monkeypatch.setattr(settings, "ai_cut_speech_boundary_seconds", 0.8, raising=False)
    engine = ActionEngine(PolicyEngine())

    assert engine._speech_boundary_hold(cut_action(), 100.0) is None, "no audio entry: as before"

    context.set_speaking("pastor", False)
    assert engine._speech_boundary_hold(cut_action(), 100.0) is None, "measured quiet: a boundary"

    context.set_speaking("pastor", False, available=False)
    assert engine._speech_boundary_hold(cut_action(), 100.0) == (
        "speech boundary unknown: no audio for pastor"
    )

    urgent = cut_action()
    urgent.parameters["urgent"] = True
    assert engine._speech_boundary_hold(urgent, 100.0) is None, "an urgent action is not held"


@pytest.fixture
def service_end(monkeypatch):
    monkeypatch.setattr(settings, "service_end_enabled", True)
    monkeypatch.setattr(settings, "service_end_silence_seconds", 45.0)
    now = {"t": 0.0}
    recognizer = ServiceEndRecognizer(now=lambda: now["t"])
    recognizer.arm("benediction")
    return recognizer, now


def test_m02_service_does_not_end_while_no_audio_can_be_heard(service_end):
    recognizer, now = service_end
    for roles in ({}, None, {"pastor": {"speaking": False, "available": False}}):
        recognizer.observe_audio(roles)
        now["t"] += 300.0
        assert recognizer.evaluate() is None, "five minutes of nothing heard is not quiet"

    # The audio comes back: quiet is measured from now, not from the benediction.
    recognizer.observe_audio({"pastor": {"speaking": False, "available": True}})
    now["t"] += 44.0
    recognizer.observe_audio({"pastor": {"speaking": False, "available": True}})
    assert recognizer.evaluate() is None
    now["t"] += 2.0
    recognizer.observe_audio({"pastor": {"speaking": False, "available": True}})
    assert recognizer.evaluate() is not None


# -- M04: real silence still works ------------------------------------------------


async def test_m04_measured_silence_ends_the_song(clock, monkeypatch):
    service = live_service((1, -10.0))
    levels = [-10.0] * 5 + [-80.0] * 50
    monkeypatch.setattr(mixer.asyncio, "sleep", keep_feeding(service, clock, levels))
    assert await service.wait_for_song_end([1], hold_seconds=1.0, max_wait_seconds=30.0) is True


def test_m04_measured_silence_stops_speech_after_the_hold(monkeypatch):
    bus_events: list[dict] = []
    monkeypatch.setattr(observer_module.event_bus, "publish", bus_events.append)
    monkeypatch.setattr(observer_module, "service_context", ServiceContext())
    monkeypatch.setattr(settings, "speech_active_db", -40.0)
    monkeypatch.setattr(settings, "speech_silence_hold_seconds", 0.0)
    observer = AudioObserver()
    observer._observe_meter(1, "pastor", -20.0)
    observer._observe_meter(1, "pastor", -80.0)
    observer._observe_meter(1, "pastor", -80.0)
    assert [event["event"] for event in bus_events] == ["AUDIO_STARTED", "AUDIO_STOPPED"]
    assert bus_events[-1]["payload"]["available"] is True


def test_m04_service_ends_after_heard_quiet_and_voice_restarts_the_wait(service_end):
    recognizer, now = service_end
    quiet = {"pastor": {"speaking": False, "available": True}}
    talking = {"pastor": {"speaking": True, "available": True}}

    now["t"] += 40.0
    recognizer.observe_audio(talking)  # VAD, not only a transcript, counts as voice
    now["t"] += 40.0
    recognizer.observe_audio(quiet)
    assert recognizer.evaluate() is None, "only 40 s since the last voice"
    now["t"] += 6.0
    recognizer.observe_audio(quiet)
    proposal = recognizer.evaluate()
    assert proposal is not None and "sustained quiet" in proposal.reason


def test_m04_recognizer_that_is_never_told_about_audio_behaves_as_before(service_end):
    recognizer, now = service_end
    now["t"] += 46.0
    assert recognizer.evaluate() is not None


# -- M05: recovery and role mapping -----------------------------------------------


def test_m05_recovery_needs_fresh_meters_not_just_a_socket(clock, monkeypatch):
    published: list[dict] = []
    monkeypatch.setattr(mixer.event_bus, "publish", published.append)
    service = live_service((1, -20.0))
    service._feed_lost("ConnectionClosed")
    assert [m["event"] for m in published] == ["MIXER_CONNECTION_FAILED", "PERCEPTION_DEGRADED"]
    assert service.levels() == {}, "the last level is not served as live"

    service._connected = True  # the socket is open again; nothing has arrived
    service._connected_at = clock["t"]
    assert service.channel_state(1) == "unknown"
    assert [m["event"] for m in published][-1] == "PERCEPTION_DEGRADED"

    service._ingest(meters((1, -18.0)))
    assert published[-1]["event"] == "PERCEPTION_RESTORED"
    assert service.channel_state(1) == "active"
    assert service.status()["reconnect_attempts"] == 0

    service._feed_lost("ConnectionClosed")  # a second outage is reported again
    assert [m["event"] for m in published][-2:] == [
        "MIXER_CONNECTION_FAILED",
        "PERCEPTION_DEGRADED",
    ]


def test_m05_each_role_reads_its_own_channel(clock, monkeypatch):
    monkeypatch.setattr(settings, "mixer_pastor_channel", 1)
    monkeypatch.setattr(settings, "mixer_liturgist_channel", 2)
    monkeypatch.setattr(settings, "mixer_vocalist_channel", 3)
    monkeypatch.setattr(settings, "mixer_congregation_channel", 8)
    bus_events: list[dict] = []
    monkeypatch.setattr(observer_module.event_bus, "publish", bus_events.append)
    context = ServiceContext()
    monkeypatch.setattr(observer_module, "service_context", context)
    monkeypatch.setattr(settings, "speech_active_db", -40.0)

    service = live_service((1, -20.0), (2, -70.0), (3, -15.0))  # nothing for channel 8
    observer = AudioObserver()
    for role_channel in configured_role_channels():
        observer._observe_meter(
            role_channel.channel, role_channel.role, service.channel_level(role_channel.channel)
        )

    by_role = {
        role: (entry["speaking"], entry["available"])
        for role, entry in context.speaking_roles.items()
    }
    assert by_role == {
        "pastor": (True, True),
        "liturgist": (False, True),
        "vocalist": (True, True),
        "congregation": (False, False),
    }
    assert sorted(context.active_speakers()) == ["pastor", "vocalist"]


def test_observation_is_available_unless_it_says_otherwise():
    assert AudioObservation(channel=1, speaker_role="pastor", speaking=True).available is True


def test_meters_with_numbers_no_desk_has_are_malformed_not_stored(clock):
    service = live_service((1, -20.0))
    service._ingest(
        json.dumps(
            {
                "type": "meters",
                "data": [
                    {"channel": float("inf"), "rms_db": -10.0},
                    {"channel": 10**9, "rms_db": -10.0},
                    {"channel": -1, "rms_db": -10.0},
                ],
            }
        )
    )

    assert service.status()["malformed_frames"] == 3
    assert service.levels() == {1: -20.0}


def test_the_feed_address_is_logged_without_a_login():
    from app.vision.endpoints import mask_url

    assert mask_url("ws://operator:hunter2@192.0.2.30:9000/ws?token=abc") == "ws://192.0.2.30:9000/ws"


async def test_a_failed_observation_pass_leaves_speech_unknown_and_the_loop_alive(monkeypatch):
    bus_events: list[dict] = []
    monkeypatch.setattr(observer_module.event_bus, "publish", bus_events.append)
    context = ServiceContext()
    monkeypatch.setattr(observer_module, "service_context", context)
    monkeypatch.setattr(settings, "speech_active_db", -40.0)
    monkeypatch.setattr(settings, "mgx_usb_enabled", False)
    monkeypatch.setattr(
        observer_module,
        "configured_role_channels",
        lambda: [SimpleNamespace(channel=1, role="pastor")],
    )
    observer = AudioObserver()
    observer.poll_seconds = 0.01
    observer._observe_meter(1, "pastor", -20.0)
    assert context.speaking_roles["pastor"]["speaking"] is True

    passes = {"n": 0}

    async def failing(mixer):
        passes["n"] += 1
        raise RuntimeError("meter read at ws://192.0.2.30:9000 failed")

    monkeypatch.setattr(observer, "_observe_once", failing)
    observer._running = True
    task = asyncio.create_task(observer._run())
    await asyncio.sleep(0.08)
    observer._running = False
    await task

    assert passes["n"] >= 3, "one bad pass does not end observation"
    entry = context.speaking_roles["pastor"]
    assert entry["speaking"] is False and entry["available"] is False
    assert context.audio_available("pastor") is False
    names = [event["event"] for event in bus_events]
    assert names == ["AUDIO_STARTED", "AUDIO_UNAVAILABLE"], "unknown, not stopped, and said once"
