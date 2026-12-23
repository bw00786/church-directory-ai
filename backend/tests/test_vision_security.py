"""Security properties of the camera capture layer: no credential reaches a
log line, a status row or a request URL; only camera URLs reach the capture
backend; a bad reference or an oversized response is refused; and a stream
that stops during an outage recovers without a restart."""

import logging
import struct
import threading
import time

import httpx
import pytest
from _vision_fakes import (
    URL,
    FakeStream,
    LogRecorder,
    StreamFactory,
    fast_backoff,
    record_registrations,
    wait_for,
)
from test_vision_sources import JPEG, DigestCamera, fake_decode, install_cameras

from app.config import settings
from app.rig import profile as rig_mod
from app.rig.profile import RigProfile, RigProfileError
from app.vision import config as vision_config
from app.vision import frame_capture as fc
from app.vision import snapshot as snap
from app.vision import startup
from app.vision import stream_capture as sc
from app.vision.endpoints import mask_url, split_credentials

SECRET = "hunter2"


@pytest.fixture
def registered(monkeypatch):
    return record_registrations(monkeypatch)


@pytest.fixture(autouse=True)
def _reset_rig():
    rig_mod.install(None)
    yield
    rig_mod.install(None)


# -- credentials written into a snapshot URL -------------------------------------
def test_login_in_a_snapshot_url_is_sent_as_digest_and_never_in_the_url():
    camera = DigestCamera(password=SECRET)
    urls = []

    def handler(request):
        urls.append(str(request.url))
        return camera(request)

    source = snap.SnapshotSource(
        f"http://operator:{SECRET}@camera.test/snapshot.jpg",
        transport=httpx.MockTransport(handler),
        decode=fake_decode,
    )
    assert source() is not None
    assert camera.schemes() == ["", "Digest"]  # the challenge, then Digest: no Basic
    assert set(urls) == {"http://camera.test/snapshot.jpg"}
    assert SECRET not in repr(source.health())
    source.close()


def test_startup_moves_a_url_login_into_the_cameras_auth_scheme(registered):
    install_cameras(
        {
            "id": 1,
            "host": "10.0.0.1",
            "atem_input": 1,
            "vision_source": "snapshot",
            "snapshot_url": f"http://operator:{SECRET}@10.0.0.1/snapshot.jpg",
        }
    )
    startup._register_inputs()
    kind, url, auth = registered["inputs"]["camera_1"]
    assert (kind, url) == ("snapshot", "http://10.0.0.1/snapshot.jpg")
    assert isinstance(auth, httpx.DigestAuth)


def test_http_clients_do_not_log_request_lines():
    # httpx logs "HTTP Request: GET <url>" at INFO; a device URL can hold a login.
    from app.logging_config import setup_logging

    setup_logging(log_format=settings.log_format, log_level="INFO")
    for name in ("httpx", "httpcore"):
        assert logging.getLogger(name).getEffectiveLevel() >= logging.WARNING


@pytest.mark.parametrize(
    "url, clean, username, password",
    [
        ("http://camera.test/snapshot.jpg", "http://camera.test/snapshot.jpg", None, None),
        (
            "http://u:p%40ss@camera.test:8080/s.jpg?x=1",
            "http://camera.test:8080/s.jpg?x=1",
            "u",
            "p@ss",
        ),
        ("http://u@camera.test/s.jpg", "http://camera.test/s.jpg", "u", None),
    ],
)
def test_split_credentials(url, clean, username, password):
    assert split_credentials(url) == (clean, username, password)


# -- masking -----------------------------------------------------------------------
@pytest.mark.parametrize(
    "url, shown",
    [
        ("http://10.0.0.1/snapshot.jpg?usr=admin&pwd=" + SECRET, "http://10.0.0.1/snapshot.jpg"),
        (
            f"rtsp://10.0.0.1/user=admin&password={SECRET}&channel=1",
            "rtsp://10.0.0.1/user=***&password=***&channel=1",
        ),
        (f"rtsp://10.0.0.1:554/live/token={SECRET}", "rtsp://10.0.0.1:554/live/token=***"),
    ],
)
def test_logins_in_a_query_or_path_are_masked(url, shown):
    assert mask_url(url) == shown
    field = "rtsp_url" if url.startswith("rtsp") else "snapshot_url"
    profile = RigProfile.from_data(
        {"cameras": [{"id": 1, "host": "10.0.0.1", "atem_input": 1, field: url}]}
    )
    assert profile.masked()["cameras"][0][field] == shown
    assert SECRET not in repr(profile.masked())


@pytest.mark.parametrize(
    "device, shown", [(0, "0"), ("video0", "video0"), ("/dev/video2", "/dev/video2")]
)
def test_a_plain_capture_device_is_shown_as_is(device, shown):
    assert fc.device_label(device) == shown


def test_a_capture_device_url_is_shown_without_its_login():
    grabber = fc.DeviceGrabber(
        f"rtsp://enc:{SECRET}@192.0.2.12/live", capture_factory=lambda device: None
    )
    assert grabber.label == "rtsp://192.0.2.12/live"
    assert SECRET not in repr(grabber.health())


# -- only camera URLs reach the capture backend ----------------------------------
@pytest.mark.parametrize(
    "value",
    [
        "file:///etc/passwd",
        "concat:/etc/passwd|/etc/hosts",
        "/dev/video0",
        "pipe:0",
        "http://169.254.169.254/latest/meta-data",
        f"tcp://viewer:{SECRET}@10.0.0.1:22",
        "rtsp:///stream-with-no-host",
    ],
)
def test_rig_refuses_a_stream_url_that_is_not_rtsp_without_repeating_it(value):
    with pytest.raises(RigProfileError) as error:
        RigProfile.from_data(
            {"cameras": [{"id": 1, "host": "10.0.0.1", "atem_input": 1, "rtsp_url": value}]}
        )
    message = str(error.value)
    assert "cameras[0].rtsp_url" in message and "rtsp://" in message
    assert value not in message and SECRET not in message


def test_rig_accepts_rtsp_and_rtsps_and_refuses_a_non_http_snapshot_url():
    for url in ("rtsp://10.0.0.1:554/2", "rtsps://camera.test/1"):
        RigProfile.from_data(
            {"cameras": [{"id": 1, "host": "10.0.0.1", "atem_input": 1, "rtsp_url": url}]}
        )
    with pytest.raises(RigProfileError) as error:
        RigProfile.from_data(
            {
                "cameras": [
                    {
                        "id": 1,
                        "host": "10.0.0.1",
                        "atem_input": 1,
                        "snapshot_url": "file:///etc/passwd",
                    }
                ]
            }
        )
    assert "cameras[0].snapshot_url" in str(error.value) and "/etc/passwd" not in str(error.value)


def test_a_rejected_password_is_not_repeated_in_the_validation_message():
    with pytest.raises(RigProfileError) as error:
        RigProfile.from_data(
            {"cameras": [{"id": 1, "host": "10.0.0.1", "atem_input": 1, "rtsp_password": 12345678}]}
        )
    assert "cameras[0].rtsp_password" in str(error.value) and "12345678" not in str(error.value)


def test_env_stream_setting_that_is_not_rtsp_is_ignored_and_reported_once(monkeypatch):
    log = LogRecorder()
    monkeypatch.setattr(vision_config, "logger", log)
    monkeypatch.setattr(vision_config, "_refused", set())
    configured = vision_config.VisionSettings(
        camera_1_rtsp_url="file:///etc/passwd", camera_2_rtsp_url="rtsp://10.0.0.2:554/2"
    )
    assert configured.rtsp_url(1) is None and configured.rtsp_url(1) is None
    assert configured.rtsp_url(2) == "rtsp://10.0.0.2:554/2"
    assert len(log.calls) == 1 and log.calls[0][2] == {"setting": "CAMERA_1_RTSP_URL"}
    assert "/etc/passwd" not in log.text()


class _RecordingCv2:
    CAP_FFMPEG = 1900

    def __init__(self):
        self.opened = []

    def VideoCapture(self, *args):
        self.opened.append(args)
        return FakeStream()


@pytest.mark.parametrize(
    "value", ["file:///etc/passwd", "/dev/video0", "concat:a|b", "http://10.0.0.1/x"]
)
def test_the_rtsp_factory_never_hands_anything_else_to_ffmpeg(monkeypatch, value):
    fake = _RecordingCv2()
    monkeypatch.setattr(sc, "cv2", fake)
    with pytest.raises(ValueError) as error:
        sc.rtsp_capture_factory()(value)
    assert fake.opened == [] and value not in str(error.value)


# -- "${VAR}" that is not set ----------------------------------------------------------
@pytest.mark.parametrize(
    "mode, fields, named",
    [
        (
            "rtsp",
            {
                "rtsp_url": "rtsp://10.0.0.1:554/2",
                "rtsp_username": "viewer",
                "rtsp_password": "${CAM_PW_UNSET}",
            },
            "rtsp_password: ${CAM_PW_UNSET}",
        ),
        (
            "snapshot",
            {"username": "admin", "password": "${CAM_PW_UNSET}"},
            "password: ${CAM_PW_UNSET}",
        ),
    ],
)
def test_an_unset_secret_reference_is_a_fault_not_an_empty_password(
    registered, monkeypatch, mode, fields, named
):
    monkeypatch.delenv("CAM_PW_UNSET", raising=False)
    install_cameras({"id": 1, "host": "10.0.0.1", "atem_input": 1, "vision_source": mode, **fields})
    startup._register_inputs()
    assert "camera_1" not in registered["inputs"]
    state, reason = registered["unavailable"]["camera_1"]
    assert state == "failed" and named in reason


def test_a_set_secret_reference_is_used(registered, monkeypatch):
    monkeypatch.setenv("CAM_PW_SET", "s3cret")
    install_cameras(
        {
            "id": 1,
            "host": "10.0.0.1",
            "atem_input": 1,
            "vision_source": "snapshot",
            "username": "admin",
            "password": "${CAM_PW_SET}",
        }
    )
    startup._register_inputs()
    assert registered["inputs"]["camera_1"][0] == "snapshot" and not registered["unavailable"]


# -- oversized responses -----------------------------------------------------------
def test_a_body_over_the_limit_is_dropped_without_being_kept():
    declared = httpx.Response(200, content=b"x" * 11, headers={"content-type": "image/jpeg"})
    assert snap.read_capped(declared, limit=10) is None
    streamed = httpx.Response(200, content=iter([b"x" * 6, b"x" * 6]))  # no content-length
    assert snap.read_capped(streamed, limit=10) is None
    assert snap.read_capped(httpx.Response(200, content=b"x" * 10), limit=10) == b"x" * 10


def test_a_body_that_keeps_arriving_past_the_deadline_times_out():
    with pytest.raises(TimeoutError):
        snap.read_capped(httpx.Response(200, content=b"x" * 10), deadline=0.0, clock=lambda: 1.0)


PNG_HEADER = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR"
JPEG_APP0 = b"\xff\xd8\xff\xe0" + struct.pack(">H", 4) + b"\x00\x00"


def _png(width, height):
    return PNG_HEADER + struct.pack(">II", width, height) + b"\x08\x02\x00\x00\x00"


def _jpeg(width, height):
    return JPEG_APP0 + b"\xff\xc0" + struct.pack(">HBHH", 17, 8, height, width) + b"\x03" * 10


@pytest.mark.parametrize(
    "image, size", [(_png(1920, 1080), (1920, 1080)), (_jpeg(3840, 2160), (3840, 2160))]
)
def test_image_size_is_read_from_the_header(image, size):
    assert snap.image_dimensions(image) == size
    assert snap.image_dimensions(JPEG) is None and snap.image_dimensions(b"") is None


@pytest.mark.parametrize("image", [_png(60000, 60000), _jpeg(65535, 65535)])
def test_an_image_that_declares_a_huge_size_is_refused_before_decoding(image):
    decoded = []
    response = httpx.Response(200, content=image, headers={"content-type": "image/png"})
    frame, failure = snap.classify_response(response, lambda body: decoded.append(body))
    assert (frame, failure) == (None, "too_large") and decoded == []


def test_a_large_snapshot_is_reported_and_not_a_frame():
    source = snap.SnapshotSource(
        "http://camera.test/snapshot.jpg",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200, content=_png(60000, 60000), headers={"content-type": "image/png"}
            )
        ),
        decode=fake_decode,
    )
    assert source() is None
    assert source.health()["failure"] == "too_large" and source.health()["state"] == "failed"
    source.close()


# -- stopping and restarting a stream ----------------------------------------------
def test_a_stop_outlasts_one_bounded_open():
    owner = sc.StreamOwner(URL, capture_factory=sc.rtsp_capture_factory(timeout_ms=5000))
    assert owner.stop_timeout == 6.0
    assert (
        sc.StreamOwner(URL, capture_factory=StreamFactory()).stop_timeout == sc.STOP_TIMEOUT_SECONDS
    )


def test_a_reader_restarts_a_worker_once_the_blocked_one_has_gone(monkeypatch):
    log = LogRecorder()
    monkeypatch.setattr(sc, "logger", log)
    factory = StreamFactory()
    owner = sc.StreamOwner(URL, capture_factory=factory, backoff=fast_backoff())
    owner.start()
    assert wait_for(lambda: owner.latest() is not None)
    assert factory.streams[0].stall()
    assert owner.stop(timeout=0.05) is False  # the worker is inside the backend
    assert owner.status()["failure"] == "worker_blocked"
    assert owner.ensure_running() is False and owner.ensure_running() is False
    assert log.count("error", "Vision stream worker is blocked in the capture backend") == 1
    factory.streams[0].gate.set()  # the backend returns; the old worker exits
    assert wait_for(lambda: owner.ensure_running())
    assert wait_for(lambda: owner.latest() is not None and len(factory.streams) == 2)
    assert owner.stop() is True


def test_a_dropped_owner_is_never_started_again():
    registry = sc.StreamRegistry()
    owner = registry.acquire(URL, capture_factory=StreamFactory(), backoff=fast_backoff())
    assert wait_for(lambda: owner.running)
    assert registry.release(owner) is True
    assert owner.ensure_running() is False and owner.start() is False and not owner.running


def test_one_camera_stopping_does_not_hold_up_another():
    registry = sc.StreamRegistry()
    stuck = StreamFactory()
    slow = registry.acquire(URL, capture_factory=stuck, backoff=fast_backoff())
    assert wait_for(lambda: slow.latest() is not None) and stuck.streams[0].stall()
    releasing = threading.Thread(target=registry.release, args=(slow, 1.0))
    releasing.start()
    started = time.monotonic()
    other = registry.acquire(
        "rtsp://camera-b.test/2", capture_factory=StreamFactory(), backoff=fast_backoff()
    )
    assert time.monotonic() - started < 0.5 and registry.status() is not None
    stuck.streams[0].gate.set()
    releasing.join(3.0)
    assert not releasing.is_alive()
    registry.release(other)
    registry.shutdown()
