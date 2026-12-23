"""Real frame freshness and readiness for the named vision inputs
(WO-VISION-RTSP V01-V05, V09): a frame's age comes from its source, a cached
frame is never re-stamped, and a stale frame is not evidence."""

import asyncio
import threading
import time

import pytest
from _vision_fakes import (
    URL,
    EventLog,
    FakeStream,
    LogRecorder,
    StreamFactory,
    fast_backoff,
    numbered_frame,
    wait_for,
    wait_until,
)

from app.config import settings
from app.vision import frame_capture as fc
from app.vision import frame_source
from app.vision.frame_capture import (
    DeviceGrabber,
    FrameCaptureService,
    device_provider,
    stream_provider,
)
from app.vision.frame_source import RTSPSource
from app.vision.stream_capture import FramePacket, StreamRegistry


@pytest.fixture
def events(monkeypatch):
    log = EventLog()
    monkeypatch.setattr(fc, "event_bus", log)
    return log


@pytest.fixture
def registry():
    reg = StreamRegistry()
    yield reg
    reg.shutdown()


def packet(sequence=1, age=0.0, generation=1):
    return FramePacket(
        numbered_frame(sequence), sequence, generation, time.monotonic() - age, 64, 36
    )


def packet_provider(box):
    """A provider that keeps its frame between polls, like a stream owner."""

    def provide():
        return box["packet"].frame if box["packet"] else None

    provide.packet = lambda: box["packet"]
    return provide


def service_with(tag, provider, grace=10.0):
    svc = FrameCaptureService()
    svc.startup_grace_seconds = grace
    svc.register_input(tag, provider)
    return svc, svc._inputs[tag]


# -- V02: source timestamps and distinct sequence ids --------------------------------
async def test_cached_frame_never_refreshes_its_age(events):
    box = {"packet": packet(sequence=7, age=1.0)}
    svc, inp = service_with("camera_1", packet_provider(box))

    await svc._poll_once(inp)
    _, first = svc.get_frame("camera_1")
    for _ in range(5):  # the camera has stalled: every poll gets the same packet
        await svc._poll_once(inp)
    _, later = svc.get_frame("camera_1")

    assert first["sequence"] == later["sequence"] == 1  # stored once, not six times
    assert first["age"] >= 1.0 and later["age"] >= first["age"]
    assert len(inp.ring) == 1


async def test_new_packet_gets_a_new_sequence_and_its_own_capture_time(events):
    box = {"packet": packet(sequence=7, age=2.0)}
    svc, inp = service_with("camera_1", packet_provider(box))
    await svc._poll_once(inp)
    box["packet"] = packet(sequence=40, age=0.1)
    await svc._poll_once(inp)
    frame, meta = svc.get_frame("camera_1")
    assert meta["sequence"] == 2 and meta["age"] < 1.0 and meta["stale"] is False
    assert frame is box["packet"].frame


async def test_same_sequence_after_a_reconnect_is_a_new_frame(events):
    box = {"packet": packet(sequence=5, generation=1)}
    svc, inp = service_with("camera_1", packet_provider(box))
    await svc._poll_once(inp)
    box["packet"] = packet(sequence=5, generation=2)
    await svc._poll_once(inp)
    assert svc.get_frame("camera_1")[1]["sequence"] == 2


async def test_30hz_stream_is_sampled_independently_of_the_poll_rate(events, registry):
    factory = StreamFactory()
    provider = stream_provider(
        URL, registry=registry, capture_factory=factory, backoff=fast_backoff()
    )
    svc, inp = service_with("camera_1", provider)

    await svc._poll_once(inp)  # first poll acquires the stream
    assert wait_for(lambda: provider.packet() is not None)
    await svc._poll_once(inp)
    seen = provider.packet().sequence
    assert wait_for(lambda: provider.packet().sequence >= seen + 30)  # a second of camera frames
    await svc._poll_once(inp)

    _, meta = svc.get_frame("camera_1")
    assert meta["sequence"] == 2  # two samples stored
    assert factory.streams[0].grabbed >= 30  # while every frame was drained
    assert meta["age"] < 1.0 and meta["source"] == "rtsp"
    await svc.stop()


# -- V09 / V03: stale and never-started inputs -----------------------------------------
async def test_stale_frame_is_kept_for_diagnostics_but_is_not_evidence(events):
    box = {"packet": packet(age=settings.vision_stall_seconds + 2.0)}
    svc, inp = service_with("camera_1", packet_provider(box))
    await svc._poll_once(inp)

    frame, meta = svc.get_frame("camera_1")
    assert frame is not None and meta["stale"] is True  # shown, labelled stale
    fresh, fresh_meta = svc.get_fresh_frame("camera_1")
    assert fresh is None and fresh_meta["stale"] is True
    assert svc.healthy("camera_1") is False and svc.effective_fps("camera_1") == 0.0
    assert svc.state("camera_1") == fc.STATE_STALE


async def test_input_that_never_delivers_alerts_once_after_the_grace(events):
    svc, inp = service_with("camera_1", lambda: None, grace=30.0)
    await svc._poll_once(inp)
    assert svc.state("camera_1") == fc.STATE_CONNECTING and events.names() == []

    svc.startup_grace_seconds = 0.0  # the grace has run out
    for _ in range(4):
        await svc._poll_once(inp)
    assert svc.state("camera_1") == fc.STATE_FAILED
    assert events.names() == ["PERCEPTION_DEGRADED"]
    assert events.messages[0]["payload"] == {
        "source": "vision:camera_1",
        "state": "failed",
        "reason": "failed",
    }


async def test_degraded_and_restored_are_published_once_each(events):
    box = {"packet": packet(sequence=1)}
    svc, inp = service_with("camera_1", packet_provider(box))
    await svc._poll_once(inp)
    assert svc.state("camera_1") == fc.STATE_READY and events.names() == []

    box["packet"] = packet(sequence=2, age=settings.vision_stall_seconds + 1.0)
    for _ in range(3):
        await svc._poll_once(inp)
    assert events.names() == ["PERCEPTION_DEGRADED"]

    box["packet"] = packet(sequence=3)
    for _ in range(3):
        await svc._poll_once(inp)
    assert events.names() == ["PERCEPTION_DEGRADED", "PERCEPTION_RESTORED"]
    assert events.messages[1]["payload"]["source"] == "vision:camera_1"


async def test_provider_failure_category_becomes_the_input_state(events):
    def provider():
        return None

    provider.health = lambda: {
        "source": "snapshot",
        "state": "auth_failed",
        "failure": "auth_failed",
    }
    svc, inp = service_with("camera_1", provider)
    await svc._poll_once(inp)
    assert svc.state("camera_1") == fc.STATE_AUTH_FAILED
    assert events.messages[0]["payload"]["reason"] == "auth_failed"
    assert svc.status()["camera_1"]["failure"] == "auth_failed"


async def test_frames_below_the_minimum_rate_are_degraded_not_ready(events):
    box = {"packet": packet(sequence=1, age=20.0)}
    svc, inp = service_with("camera_1", packet_provider(box))
    svc.stall_seconds = 60.0
    for sequence, age in ((1, 20.0), (2, 10.0), (3, 0.1)):
        box["packet"] = packet(sequence=sequence, age=age)
        await svc._poll_once(inp)
    assert 0.0 < svc.effective_fps("camera_1") < settings.vision_min_fps
    assert svc.state("camera_1") == fc.STATE_DEGRADED


async def test_status_reports_source_resolution_and_freshness(events, registry):
    provider = stream_provider(
        URL, registry=registry, capture_factory=StreamFactory(), backoff=fast_backoff()
    )
    svc, inp = service_with("camera_1", provider)
    svc.mark_unavailable("camera_2", fc.STATE_DISABLED, "vision_source is disabled")
    await svc._poll_once(inp)
    assert wait_for(lambda: provider.packet() is not None)
    await svc._poll_once(inp)

    status = svc.status()
    row = status["camera_1"]
    assert row["state"] == "ready" and row["healthy"] is True
    assert row["source"] == "rtsp" and row["endpoint"] == "rtsp://camera.test:554/2"
    assert row["resolution"] == "64x36" and row["sequence"] == 1
    assert row["age"] is not None and row["last_success"] and row["reconnects"] == 0
    assert status["camera_2"]["state"] == "disabled"
    assert svc.state("camera_2") == "disabled" and svc.state("camera_9") == "unknown"
    await svc.stop()


def test_ring_is_capped_by_bytes_as_well_as_frames(monkeypatch):
    monkeypatch.setattr(settings, "vision_ring_max_mb", 1)
    svc = FrameCaptureService()
    one_frame = numbered_frame(1, width=640, height=360).nbytes  # ~0.66 MiB
    for number in range(10):
        svc.push_frame("camera_1", numbered_frame(number, width=640, height=360))
    inp = svc._inputs["camera_1"]
    assert len(inp.ring) == 1 and inp.ring_bytes == one_frame
    assert inp.ring_bytes <= 1024 * 1024


# -- V05: re-register, stop, restart ------------------------------------------------------
async def test_replaced_input_cannot_write_a_late_frame(events):
    release = threading.Event()

    def slow_provider():
        release.wait(2.0)
        return numbered_frame(99)

    svc, old = service_with("camera_1", slow_provider)
    reading = asyncio.create_task(svc._poll_once(old))
    await asyncio.sleep(0.01)
    svc.register_input("camera_1", lambda: None)  # reload while the old read is in flight
    release.set()
    await reading
    assert svc.get_frame("camera_1")[0] is None
    assert old.latest is None


async def test_stop_and_unregister_close_the_stream_and_restart_reopens(events, registry):
    factory = StreamFactory()
    provider = stream_provider(
        URL, registry=registry, capture_factory=factory, backoff=fast_backoff()
    )
    svc = FrameCaptureService()
    svc.register_input("camera_1", provider, hz=200)
    await svc.start()
    assert await wait_until(lambda: len(factory.streams) == 1)
    owner = registry.acquire(URL)
    registry.release(owner)

    await svc.stop()
    assert owner.running is False and factory.streams[0].released is True
    assert svc._inputs["camera_1"]._task is None

    await svc.start()  # polling again re-acquires the stream
    assert await wait_until(lambda: len(factory.opened_urls) == 2)

    await svc.unregister_input("camera_1")
    assert svc.has_input("camera_1") is False and registry.status() == []
    await svc.stop()


# -- V01: one owner with the legacy manager and the named input -----------------------------
async def test_named_input_and_legacy_source_share_one_capture(events, registry, monkeypatch):
    monkeypatch.setattr(frame_source, "cv2", object())  # RTSPSource only checks that OpenCV exists
    factory = StreamFactory()
    provider = stream_provider(
        URL, registry=registry, capture_factory=factory, backoff=fast_backoff()
    )
    svc, inp = service_with("camera_1", provider)
    await svc._poll_once(inp)
    legacy = RTSPSource(1, URL, sample_hz=3, registry=registry)
    await legacy.connect()
    await legacy.connect()  # idempotent

    assert registry.references(URL) == 2 and len(factory.opened_urls) == 1
    assert wait_for(lambda: provider.packet() is not None)
    await svc._poll_once(inp)
    frame, metadata = await legacy.get_frame()
    assert frame is not None and (metadata.width, metadata.height) == (64, 36)
    assert metadata.camera_id == 1 and metadata.source == legacy.source_name
    assert svc.get_frame("camera_1")[0] is not None

    await legacy.disconnect()
    assert provider.packet() is not None or wait_for(
        lambda: provider.packet() is not None
    )  # still served
    await svc.stop()
    assert registry.status() == [] and factory.streams[0].released is True


async def test_legacy_source_returns_each_frame_once_and_nothing_stale(registry, monkeypatch):
    monkeypatch.setattr(frame_source, "cv2", object())
    factory = StreamFactory()
    owner = registry.acquire(URL, capture_factory=factory, backoff=fast_backoff())
    source = RTSPSource(1, URL, registry=registry)
    await source.connect()
    assert wait_for(lambda: owner.latest() is not None)
    assert factory.streams[0].stall()  # no new frames from here on

    frame, _ = await source.get_frame()
    assert frame is not None
    assert await source.get_frame() == (None, None)  # same frame: not handed out twice

    monkeypatch.setattr(settings, "vision_stall_seconds", 0.0)
    source._last_key = None
    assert await source.get_frame() == (None, None)  # too old to analyse
    factory.streams[0].gate.set()
    await source.disconnect()
    registry.release(owner)


async def test_legacy_source_without_a_connection_has_no_frame():
    assert await RTSPSource(1, URL).get_frame() == (None, None)


async def test_legacy_source_error_does_not_reveal_credentials(registry, monkeypatch):
    monkeypatch.setattr(frame_source, "cv2", object())
    secret_url = "rtsp://operator:hunter2@camera.test:554/2"
    factory = StreamFactory()
    registry.acquire(
        secret_url, capture_factory=factory
    )  # the fake capture, shared with the source
    source = RTSPSource(1, secret_url, registry=registry)
    await source.connect()
    assert wait_for(lambda: len(factory.streams) == 1 and factory.streams[0].grabbed > 0)
    assert factory.streams[0].stall()
    monkeypatch.setattr(registry, "release", lambda owner: False)  # the worker would not stop
    log = LogRecorder()
    monkeypatch.setattr(frame_source, "logger", log)
    await source.disconnect()  # reported, not raised: the caller has other sources to release
    assert log.count("error", "RTSP stream did not stop cleanly") == 1
    assert "hunter2" not in log.text() and "camera.test:554/2" in log.text()
    factory.streams[0].gate.set()


# -- capture devices (program / slides taps) ------------------------------------------------
async def test_device_frame_is_stamped_when_grabbed_not_when_polled(events):
    stream = FakeStream()
    provider = device_provider(0, capture_factory=lambda device: stream)
    svc, inp = service_with("program", provider)
    try:
        await svc._poll_once(inp)  # starts the grab thread
        assert wait_for(lambda: stream.grabbed > 0)
        await svc._poll_once(inp)
        _, first = svc.get_frame("program")
        assert stream.stall()  # the HDMI tap freezes mid-read
        started = time.monotonic()
        for _ in range(3):
            await svc._poll_once(inp)
        _, later = svc.get_frame("program")
        assert time.monotonic() - started < 2.0  # the reader is not held by the blocked read
        assert later["sequence"] == first["sequence"]  # the cached frame was not re-stamped
        assert later["age"] >= first["age"]
        assert svc.status()["program"]["source"] == "device"
    finally:
        stream.gate.set()
        await svc.stop()


def test_device_that_will_not_open_is_logged_once(monkeypatch):
    log = LogRecorder()
    monkeypatch.setattr(fc, "logger", log)
    attempts = []

    def factory(device):
        attempts.append(device)
        return FakeStream(opened=False)

    grabber = DeviceGrabber("# cv2 device index/name", capture_factory=factory, reopen_delay=0.001)
    grabber.start()
    try:
        assert wait_for(lambda: len(attempts) >= 5)
        assert (
            grabber.health()["state"] == "failed" and grabber.health()["failure"] == "open_failed"
        )
        assert grabber.packet() is None
    finally:
        grabber.stop()
    assert log.count("warning", "Capture device not opened; retrying with backoff") == 1


# -- V09: consumers reject stale frames --------------------------------------------------------
class CountingDetector:
    provider = "yolo"

    def __init__(self):
        self.calls = 0

    def detect(self, frame):
        self.calls += 1
        return [(0.5, 0.5, 0.2, 0.4)]


def bright_frame(offset=0.0):
    import numpy as np

    gray = np.tile(np.arange(100, dtype=np.float32), (100, 1)) + offset
    return np.stack([gray, gray, gray], axis=2)


def perception_loop_with(monkeypatch, frames):
    """A PerceptionLoop reading ``frames`` (tag -> (frame, meta)) with no roles."""
    from app.vision import perception as perc

    recorded = []
    monkeypatch.setattr(perc.frame_capture, "get_frame", lambda tag: frames.get(tag, (None, {})))
    monkeypatch.setattr(perc.service_context, "record_vision", recorded.append)
    loop = perc.PerceptionLoop()
    loop._roles = []
    loop.detector = CountingDetector()
    return loop, recorded


async def test_perception_reports_no_evidence_for_a_stale_frame(monkeypatch):
    frames = {"program": (bright_frame(), {"stale": True, "age": 9.5, "sequence": 4})}
    loop, recorded = perception_loop_with(monkeypatch, frames)
    await loop.tick_once()
    obs = recorded[0]
    assert loop.detector.calls == 0  # an old picture is not analysed
    assert obs.frame_health == "no_frame" and obs.stale is True
    assert obs.person_present is False and obs.frame_age == 9.5 and obs.frame_sequence == 4


async def test_perception_records_which_frame_it_analysed(monkeypatch):
    frames = {"program": (bright_frame(), {"stale": False, "age": 0.2, "sequence": 12})}
    loop, recorded = perception_loop_with(monkeypatch, frames)
    await loop.tick_once()
    obs = recorded[0]
    assert obs.frame_health == "ok" and obs.person_present is True
    assert (obs.frame_sequence, obs.frame_age, obs.stale) == (12, 0.2, False)


async def test_perception_does_not_reanalyse_or_call_the_same_frame_frozen(monkeypatch):
    frames = {"program": (bright_frame(), {"stale": False, "age": 0.2, "sequence": 12})}
    loop, recorded = perception_loop_with(monkeypatch, frames)
    await loop.tick_once()
    await loop.tick_once()  # no new frame arrived between ticks
    assert loop.detector.calls == 1
    assert [o.frame_health for o in recorded] == ["ok", "ok"]

    frames["program"] = (bright_frame(), {"stale": False, "age": 0.1, "sequence": 13})
    await loop.tick_once()  # a new frame with the identical picture is frozen
    assert recorded[-1].frame_health == "frozen" and loop.detector.calls == 2

    frames["program"] = (
        bright_frame(offset=40.0)[:, ::-1],
        {"stale": False, "age": 0.1, "sequence": 14},
    )
    await loop.tick_once()
    assert recorded[-1].frame_health == "ok"


def test_ptz_verification_ignores_a_stale_frame(monkeypatch):
    from app.vision import verification

    frames = {
        "camera_1": (bright_frame(), {"stale": True}),
        "program": (bright_frame(), {"stale": True}),
    }
    monkeypatch.setattr(verification.frame_capture, "get_frame", lambda tag: frames[tag])
    verifier = verification.PtzVerifier()
    verifier._detector = CountingDetector()
    assert verifier._observe("pastor", 1, on_program=True) is None  # -> "unverified"
    assert verifier._detector.calls == 0

    frames["program"] = (bright_frame(), {"stale": False})
    assert verifier._observe("pastor", 1, on_program=True) is not None


def test_slide_ocr_treats_a_stale_frame_as_unknown(monkeypatch):
    from app.director import slide_text_source
    from app.easyworship import slide_verification as sv

    reads = []
    monkeypatch.setattr(sv.slide_ocr, "read", lambda frame: reads.append(frame))
    monkeypatch.setattr(sv.frame_capture, "get_frame", lambda tag: (object(), {"stale": True}))
    assert sv.SlideVerifier().current_text() is None and reads == []

    segments = []
    monkeypatch.setattr(
        slide_text_source.slide_ocr, "read_segments", lambda frame: segments.append(frame) or []
    )
    monkeypatch.setattr(slide_text_source, "_ocr_cache", (float("-inf"), []))
    slide_text_source._read_slides_feed()
    assert segments == [None]
