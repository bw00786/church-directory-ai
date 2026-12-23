"""Single-owner camera stream capture (WO-VISION-RTSP V01, V02, V04, V05, V08)."""

import threading

import pytest
from _vision_fakes import (
    URL,
    FakeStream,
    LogRecorder,
    StreamFactory,
    fast_backoff,
    frame_number,
    wait_for,
)

from app.vision import stream_capture as sc
from app.vision.endpoints import mask_url, with_credentials
from app.vision.stream_capture import Backoff, StreamOwner, StreamRegistry

SECRET = "s3cr3t-pw"
SECRET_URL = f"rtsp://operator:{SECRET}@camera.test:554/2?token=abc"


def make_owner(factory, **options):
    options.setdefault("backoff", fast_backoff())
    options.setdefault("idle_sleep", 0.0005)
    return StreamOwner(URL, capture_factory=factory, **options)


@pytest.fixture
def owner_of():
    """Build owners that are always stopped at the end of the test."""
    owners = []

    def build(factory, **options):
        owner = make_owner(factory, **options)
        owners.append(owner)
        return owner

    yield build
    for owner in owners:
        for stream in getattr(owner._factory, "streams", []):
            stream.gate.set()
        owner.stop(1.0)


# -- V02: latest frame, sequence and timestamps -----------------------------------
def test_publishes_the_newest_frame_not_the_oldest_buffered(owner_of):
    factory = StreamFactory()
    owner = owner_of(factory, publish_hz=5.0)
    assert owner.latest() is None  # nothing before start
    owner.start()
    assert wait_for(lambda: owner.latest() is not None and factory.streams[0].grabbed >= 60)

    first = owner.latest()
    assert wait_for(lambda: owner.latest().sequence > first.sequence)
    packet = owner.latest()
    stream = factory.streams[0]
    # Every camera frame was drained, but only one per publish interval decoded.
    assert stream.grabbed >= 60 and stream.retrieved < stream.grabbed
    assert packet.sequence == frame_number(
        packet.frame
    )  # the slot holds the frame it says it holds
    assert (packet.width, packet.height) == (64, 36)
    assert packet.generation == 1


def test_cached_packet_is_never_restamped(owner_of):
    factory = StreamFactory()
    owner = owner_of(factory)
    owner.start()
    assert wait_for(lambda: owner.latest() is not None)
    assert factory.streams[0].stall()  # the camera stops sending
    held = owner.latest()
    assert owner.latest() is held and owner.latest().captured_at == held.captured_at
    assert held.age(held.captured_at + 7.5) == 7.5  # age keeps growing from the capture time


def test_published_frame_is_read_only(owner_of):
    owner = owner_of(StreamFactory())
    owner.start()
    assert wait_for(lambda: owner.latest() is not None)
    with pytest.raises(ValueError):
        owner.latest().frame[0, 0, 0] = 1


# -- V04: timeouts, reconnect and backoff ------------------------------------------
def test_backoff_doubles_to_the_cap_and_resets():
    backoff = Backoff(initial=2.0, maximum=30.0, jitter=0.0)
    assert [backoff.next() for _ in range(6)] == [2.0, 4.0, 8.0, 16.0, 30.0, 30.0]
    backoff.reset()
    assert backoff.next() == 2.0


def test_backoff_jitter_stays_within_bounds():
    low = Backoff(initial=2.0, jitter=0.25, rng=lambda: 0.0)
    high = Backoff(initial=2.0, jitter=0.25, rng=lambda: 1.0)
    assert low.next() == pytest.approx(1.5) and high.next() == pytest.approx(2.5)


def test_transient_open_failure_recovers_with_backoff(owner_of):
    factory = StreamFactory(RuntimeError(f"cannot open {SECRET_URL}"), FakeStream(opened=False))
    owner = owner_of(factory)
    owner.start()
    assert wait_for(lambda: owner.state == sc.STATE_READY)
    assert len(factory.opened_urls) == 3  # two failures, then the stream
    assert owner.reconnects == 2
    assert owner.status()["failure"] is None


def test_permanent_open_failure_keeps_retrying_without_a_frame(owner_of):
    factory = StreamFactory(default=lambda: FakeStream(opened=False))
    owner = owner_of(factory, backoff=Backoff(initial=0.01, maximum=0.02, jitter=0.0))
    owner.start()
    assert wait_for(lambda: owner.reconnects >= 3)
    assert owner.latest() is None
    status = owner.status()
    assert status["state"] == sc.STATE_CONNECTING and status["failure"] == "open_failed"
    assert all(stream.released for stream in factory.streams[:-1])
    # Backoff, not a tight loop: 3 retries cannot have taken thousands of opens.
    assert len(factory.opened_urls) < 50


def test_read_failure_invalidates_the_slot_and_reconnects_with_a_new_generation(owner_of):
    factory = StreamFactory(FakeStream(fail_after=40))
    owner = owner_of(factory, max_read_failures=3)
    owner.start()
    assert wait_for(lambda: owner.latest() is not None)
    before = owner.latest()
    assert wait_for(lambda: owner.status()["generation"] == 2 and owner.latest() is not None)
    after = owner.latest()
    assert factory.streams[0].released is True
    assert after.generation == 2 and after.sequence > before.sequence  # never reused
    assert owner.reconnects >= 1


def test_slot_is_empty_while_the_stream_is_down(owner_of):
    factory = StreamFactory(FakeStream(fail_after=20), default=lambda: FakeStream(opened=False))
    owner = owner_of(
        factory, max_read_failures=2, backoff=Backoff(initial=0.01, maximum=0.02, jitter=0.0)
    )
    owner.start()
    assert wait_for(lambda: owner.state == sc.STATE_RECONNECTING)
    assert owner.latest() is None  # the last good frame is not served as current
    assert owner.status()["failure"] in ("read_failed", "open_failed")


def test_undecodable_frames_are_rejected_and_force_a_reconnect(owner_of):
    factory = StreamFactory(FakeStream(bad_frames=True))
    owner = owner_of(factory, max_read_failures=3)
    owner.start()
    assert wait_for(lambda: owner.state == sc.STATE_READY)
    assert owner.invalid_frames >= 3
    assert owner.latest().generation == 2


def test_outage_is_logged_once_not_per_attempt(owner_of, monkeypatch):
    log = LogRecorder()
    monkeypatch.setattr(sc, "logger", log)
    factory = StreamFactory(default=lambda: FakeStream(opened=False))
    owner = owner_of(factory)
    owner.start()
    assert wait_for(lambda: owner.reconnects >= 10)
    assert log.count("warning", "Vision stream unavailable; retrying") == 1


# -- V05: shutdown and reload -------------------------------------------------------
def test_stop_joins_the_worker_and_releases_the_capture(owner_of):
    factory = StreamFactory()
    owner = owner_of(factory)
    owner.start()
    assert wait_for(lambda: owner.latest() is not None)
    assert owner.stop() is True
    assert owner.running is False and owner.state == sc.STATE_STOPPED
    assert factory.streams[0].released is True
    assert owner.latest() is None
    assert owner.stop() is True  # idempotent


def test_restart_opens_once_more_with_a_new_generation(owner_of):
    factory = StreamFactory()
    owner = owner_of(factory)
    owner.start()
    assert owner.start() is True  # already running: no second worker
    assert wait_for(lambda: owner.latest() is not None)
    owner.stop()
    owner.start()
    assert wait_for(lambda: owner.latest() is not None)
    assert len(factory.opened_urls) == 2 and owner.latest().generation == 2


def test_blocked_worker_is_reported_and_cannot_publish_late(owner_of):
    factory = StreamFactory()
    owner = owner_of(factory)
    owner.start()
    assert wait_for(lambda: owner.latest() is not None)
    stream = factory.streams[0]
    assert stream.stall()  # the backend blocks inside a native read
    worker = owner._thread

    assert owner.stop(timeout=0.05) is False  # did not stop: say so
    status = owner.status()
    assert status["state"] == sc.STATE_FAILED and status["failure"] == "worker_blocked"
    assert owner.start() is False  # no second connection to the same camera
    assert len(factory.opened_urls) == 1

    stream.gate.set()  # the native call finally returns
    worker.join(2.0)
    assert not worker.is_alive()
    assert owner.latest() is None  # the revoked worker published nothing
    assert owner.start() is True  # and the stream can be opened again


# -- V01: one owner per stream -------------------------------------------------------
def test_registry_shares_one_owner_per_url():
    factory = StreamFactory()
    registry = StreamRegistry()
    try:
        first = registry.acquire(URL, capture_factory=factory, backoff=fast_backoff())
        second = registry.acquire(URL, capture_factory=StreamFactory())
        assert first is second and registry.references(URL) == 2
        assert wait_for(lambda: first.latest() is not None)
        assert len(factory.opened_urls) == 1  # one socket, two readers

        assert registry.release(first) is True
        assert first.running is True  # the other reader still holds it
        assert registry.release(second) is True
        assert first.running is False and registry.references(URL) == 0
        assert registry.status() == []
    finally:
        registry.shutdown()


def test_registry_keeps_separate_owners_for_separate_streams():
    registry = StreamRegistry()
    try:
        one = registry.acquire(URL, capture_factory=StreamFactory())
        two = registry.acquire("rtsp://camera.test:554/1", capture_factory=StreamFactory())
        assert one is not two and len(registry.status()) == 2
    finally:
        registry.shutdown()
    assert one.running is False and two.running is False


def test_registry_keeps_a_blocked_owner_so_the_stream_is_not_reopened():
    factory = StreamFactory()
    registry = StreamRegistry()
    owner = registry.acquire(URL, capture_factory=factory)
    assert wait_for(lambda: owner.latest() is not None)
    stream = factory.streams[0]
    assert stream.stall()
    try:
        assert registry.release(owner, timeout=0.05) is False
        again = registry.acquire(URL, capture_factory=StreamFactory())
        assert again is owner and len(factory.opened_urls) == 1
        assert again.state == sc.STATE_FAILED
    finally:
        stream.gate.set()
        registry.shutdown()


def test_fastest_consumer_sets_the_publish_rate():
    owner = make_owner(StreamFactory(), publish_hz=1.0)
    assert owner._publish_interval == pytest.approx(1.0 / sc.MIN_PUBLISH_HZ)
    owner.raise_publish_hz(20.0)
    assert owner._publish_interval == pytest.approx(0.05)
    owner.raise_publish_hz(2.0)  # a slower reader never lowers it
    assert owner._publish_interval == pytest.approx(0.05)


# -- V08: credential redaction --------------------------------------------------------
def test_mask_url_drops_userinfo_and_query():
    assert mask_url(SECRET_URL) == "rtsp://camera.test:554/2"
    assert (
        mask_url("http://[fe80::1]:8080/snapshot.jpg?pw=x") == "http://[fe80::1]:8080/snapshot.jpg"
    )
    assert mask_url(None) is None
    assert SECRET not in (mask_url("not a url with " + SECRET) or "")


@pytest.mark.parametrize(
    "url",
    [
        "http://operator:c@mera-pw#1@camera.test/snapshot.jpg",  # "#" starts a fragment
        "rtsp://operator:12/ss@camera.test:554/2",  # "/" starts the path
        "rtsp://operator:1?w@camera.test:554/2",  # "?" starts the query
        "rtsp://operator:pa/ss@camera.test:554/2",
    ],
)
def test_mask_url_shows_nothing_when_an_unencoded_password_breaks_the_url(url):
    masked = mask_url(url)
    assert masked == "<unparseable endpoint>"


def test_mask_url_handles_an_at_sign_inside_the_userinfo():
    assert mask_url("rtsp://operator:p@ss@camera.test:554/2") == "rtsp://camera.test:554/2"


def test_with_credentials_encodes_and_never_overrides():
    assert with_credentials(URL, "op", "p@ss:w/rd") == "rtsp://op:p%40ss%3Aw%2Frd@camera.test:554/2"
    assert with_credentials(URL, None, "ignored") == URL
    assert with_credentials(SECRET_URL, "other", "pw") == SECRET_URL


def test_credentials_never_reach_logs_status_or_thread_names(monkeypatch):
    log = LogRecorder()
    monkeypatch.setattr(sc, "logger", log)
    factory = StreamFactory(RuntimeError(f"ffmpeg: cannot open {SECRET_URL}"))
    owner = StreamOwner(
        SECRET_URL, capture_factory=factory, backoff=fast_backoff(), idle_sleep=0.0005
    )
    owner.start()
    try:
        assert wait_for(lambda: owner.state == sc.STATE_READY)
        assert factory.opened_urls[0] == SECRET_URL  # the backend still gets the real URL
        exposed = (
            log.text() + repr(owner.status()) + " ".join(t.name for t in threading.enumerate())
        )
        assert SECRET not in exposed and "token=abc" not in exposed
        assert "camera.test:554/2" in exposed
    finally:
        owner.stop()


# -- RTSP capture options ---------------------------------------------------------------
class _FakeCv2:
    CAP_FFMPEG = 1900
    CAP_PROP_OPEN_TIMEOUT_MSEC = 53
    CAP_PROP_READ_TIMEOUT_MSEC = 54

    def __init__(self):
        self.calls = []

    def VideoCapture(self, *args):
        self.calls.append(args)
        return FakeStream()


def test_rtsp_factory_uses_ffmpeg_tcp_and_bounded_timeouts(monkeypatch):
    fake = _FakeCv2()
    monkeypatch.setattr(sc, "cv2", fake)
    monkeypatch.delenv(sc.RTSP_TRANSPORT_ENV, raising=False)
    sc.rtsp_capture_factory(timeout_ms=5000)(URL)
    assert fake.calls == [(URL, 1900, [53, 5000, 54, 5000])]
    assert sc.bounded_reads_supported() is True
    import os

    assert os.environ[sc.RTSP_TRANSPORT_ENV] == "rtsp_transport;tcp"


def test_rtsp_factory_keeps_an_operator_set_transport(monkeypatch):
    monkeypatch.setattr(sc, "cv2", _FakeCv2())
    monkeypatch.setenv(sc.RTSP_TRANSPORT_ENV, "rtsp_transport;udp")
    sc.rtsp_capture_factory()(URL)
    import os

    assert os.environ[sc.RTSP_TRANSPORT_ENV] == "rtsp_transport;udp"


def test_rtsp_factory_reports_unbounded_reads_on_an_old_build(monkeypatch):
    class OldCv2:
        CAP_FFMPEG = 1900

        def __init__(self):
            self.calls = []

        def VideoCapture(self, *args):
            self.calls.append(args)
            return FakeStream()

    old = OldCv2()
    monkeypatch.setattr(sc, "cv2", old)
    sc.rtsp_capture_factory()(URL)
    assert old.calls == [(URL, 1900)]
    assert sc.bounded_reads_supported() is False


def test_rtsp_factory_needs_opencv(monkeypatch):
    monkeypatch.setattr(sc, "cv2", None)
    with pytest.raises(RuntimeError, match="opencv-python is required"):
        sc.rtsp_capture_factory()(URL)
