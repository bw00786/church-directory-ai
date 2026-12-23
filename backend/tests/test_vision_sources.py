"""Camera frame sources and their configuration (WO-VISION-RTSP V06-V08,
WO-CONFIG C01-C04): the Digest snapshot provider, per-camera source selection,
rig/.env precedence, blank capture settings and vision readiness."""

import hashlib
import re

import httpx
import numpy as np
import pytest
from _vision_fakes import EventLog, LogRecorder

from app.cameras.http_auth import build_http_auth
from app.config import Settings, settings
from app.health import registry as health
from app.rig import profile as rig_mod
from app.rig.profile import RigProfile
from app.vision import frame_capture as fc
from app.vision import snapshot as snap
from app.vision import startup
from app.vision.config import VisionSettings
from app.vision.snapshot import snapshot_provider

USER, PASSWORD = "operator", "c@mera-pw#1"
SNAPSHOT_URL = "http://camera.test/snapshot.jpg"
JPEG = b"\xff\xd8\xff\xe0fake-jpeg-bytes\xff\xd9"
REALM, NONCE = "PTZ Camera", "f3a1c0de"


def fake_decode(body: bytes):
    """Stand-in for cv2.imdecode: only bytes with a JPEG header are an image."""
    return np.zeros((36, 64, 3), dtype=np.uint8) if body.startswith(b"\xff\xd8") else None


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class DigestCamera:
    """A camera that answers like the church's: SHA-256 Digest, qop=auth."""

    def __init__(self, body=JPEG, content_type="image/jpeg", password=PASSWORD):
        self.body = body
        self.content_type = content_type
        self.password = password
        self.authorizations = []  # the Authorization header of every request, "" when absent

    def __call__(self, request: httpx.Request) -> httpx.Response:
        header = request.headers.get("authorization")
        self.authorizations.append(header or "")
        if header is None or not self._accepts(request, header):
            challenge = f'Digest realm="{REALM}", nonce="{NONCE}", algorithm=SHA-256, qop="auth"'
            return httpx.Response(401, headers={"WWW-Authenticate": challenge})
        return httpx.Response(200, content=self.body, headers={"content-type": self.content_type})

    def _accepts(self, request: httpx.Request, header: str) -> bool:
        if not header.startswith("Digest "):
            return False
        fields = {
            key: quoted or bare
            for key, quoted, bare in re.findall(r'(\w+)=(?:"([^"]*)"|([^,\s]+))', header)
        }
        ha1 = sha256(f"{fields['username']}:{REALM}:{self.password}")
        ha2 = sha256(f"{request.method}:{fields['uri']}")
        expected = sha256(f"{ha1}:{NONCE}:{fields['nc']}:{fields['cnonce']}:{fields['qop']}:{ha2}")
        return (
            fields["algorithm"] == "SHA-256"
            and fields["qop"] == "auth"
            and fields["response"] == expected
        )

    def schemes(self):
        return [header.split(" ")[0] for header in self.authorizations]


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def provider_for(handler, auth=(USER, PASSWORD), **options):
    options.setdefault("decode", fake_decode)
    return snapshot_provider(SNAPSHOT_URL, auth, httpx.MockTransport(handler), **options)


# -- V06: Digest SHA-256 and response validation ---------------------------------------
def test_digest_sha256_challenge_then_image():
    camera = DigestCamera()
    provide = provider_for(camera)
    frame = provide()
    assert frame is not None and frame.shape == (36, 64, 3)
    # The first 401 is the challenge, not a failure; the retry carries Digest.
    assert camera.schemes() == ["", "Digest"]
    assert provide.health()["state"] == "ready" and provide.health()["failure"] is None
    provide.close()


def test_tuple_credentials_are_sent_as_digest_never_basic():
    camera = DigestCamera()
    provide = provider_for(camera)
    for _ in range(3):
        assert provide() is not None
    assert "Basic" not in camera.schemes()
    assert PASSWORD not in " ".join(camera.authorizations)
    provide.close()


def test_wrong_password_is_a_final_401_with_no_downgrade_and_a_cooldown():
    camera = DigestCamera(password="the-real-one")
    clock = Clock()
    provide = provider_for(camera, clock=clock)

    assert provide() is None
    health_row = provide.health()
    assert health_row["state"] == "auth_failed" and health_row["failure"] == "auth_failed"
    sent = len(camera.authorizations)
    assert camera.schemes() == ["", "Digest"]  # challenged once, answered once, never Basic

    for _ in range(20):  # 20 more polls: the camera is not asked again
        assert provide() is None
    assert len(camera.authorizations) == sent
    assert provide.health()["next_retry_seconds"] > 0

    clock.now += 400.0  # past the cooldown: one more attempt
    assert provide() is None
    assert len(camera.authorizations) == sent + 2 and "Basic" not in camera.schemes()
    provide.close()


def test_correct_password_after_a_rejection_recovers():
    camera = DigestCamera(password="rotated")
    clock = Clock()
    provide = provider_for(camera, clock=clock)
    assert provide() is None
    camera.password = PASSWORD  # the camera is fixed
    clock.now += 400.0
    assert provide() is not None
    assert provide.health() == {
        "source": "snapshot",
        "endpoint": SNAPSHOT_URL,
        "state": "ready",
        "failure": None,
        "last_error": None,
        "reconnects": 1,
        "next_retry_seconds": None,
    }
    provide.close()


def test_zero_byte_200_is_rejected_before_decoding():
    decoded = []
    provide = provider_for(DigestCamera(body=b""), decode=lambda body: decoded.append(body))
    assert provide() is None
    assert decoded == []  # nothing was handed to the decoder
    assert provide.health()["state"] == "empty_response"
    provide.close()


@pytest.mark.parametrize(
    "response, failure, state",
    [
        (
            httpx.Response(
                200, content=b"<html>login</html>", headers={"content-type": "text/html"}
            ),
            "invalid_mime",
            "failed",
        ),
        (
            httpx.Response(200, content=b"not-a-jpeg", headers={"content-type": "image/jpeg"}),
            "invalid_image",
            "failed",
        ),
        (httpx.Response(404), "not_found", "failed"),
        (httpx.Response(403), "forbidden", "auth_failed"),
        (httpx.Response(503), "http_503", "failed"),
        (
            httpx.Response(302, headers={"location": "http://elsewhere.test/snapshot.jpg"}),
            "redirect_refused",
            "failed",
        ),
    ],
)
def test_unusable_responses_are_classified(response, failure, state):
    provide = provider_for(lambda request: response, auth=None)
    assert provide() is None
    assert (provide.health()["failure"], provide.health()["state"]) == (failure, state)
    provide.close()


def test_credentials_do_not_follow_a_redirect_to_another_origin():
    hosts = []

    def handler(request):
        hosts.append(request.url.host)
        return httpx.Response(302, headers={"location": "http://elsewhere.test/snapshot.jpg"})

    provide = provider_for(handler)
    assert provide() is None
    assert hosts == ["camera.test"]
    provide.close()


def test_timeout_is_classified_and_the_connection_is_dropped():
    def handler(request):
        raise httpx.ReadTimeout("camera too slow")

    provide = provider_for(handler, auth=None)
    assert provide() is None
    assert provide.health()["failure"] == "timeout"
    provide.close()


def test_real_jpeg_decodes_and_a_corrupt_one_does_not():
    cv2 = pytest.importorskip("cv2")
    ok, encoded = cv2.imencode(".jpg", np.full((36, 64, 3), 120, dtype=np.uint8))
    assert ok
    good = encoded.tobytes()
    assert snap.decode_image(good).shape == (36, 64, 3)
    assert (
        snap.decode_image(good[: len(good) // 4]) is None
        or snap.decode_image(b"\xff\xd8garbage") is None
    )
    assert snap.decode_image(b"\xff\xd8garbage") is None
    assert snap.decode_image(b"") is None


def test_failures_are_logged_once_and_never_with_secrets(monkeypatch):
    log = LogRecorder()
    monkeypatch.setattr(snap, "logger", log)
    camera = DigestCamera(password="the-real-one")
    provide = snapshot_provider(
        "http://operator:url-secret@camera.test/snapshot.jpg?pwd=query-secret",
        (USER, PASSWORD),
        httpx.MockTransport(camera),
        decode=fake_decode,
        clock=Clock(),
    )
    for _ in range(5):
        provide()
    assert log.count("warning", "Camera snapshot unusable") == 1
    exposed = log.text() + repr(provide.health())
    for secret in (PASSWORD, "url-secret", "query-secret", NONCE, "Digest"):
        assert secret not in exposed
    assert provide.health()["endpoint"] == "http://camera.test/snapshot.jpg"
    provide.close()


def test_auth_policy_builds_digest_by_default():
    assert isinstance(build_http_auth(USER, PASSWORD), httpx.DigestAuth)
    assert isinstance(build_http_auth(USER, PASSWORD, "basic"), httpx.BasicAuth)
    assert build_http_auth(USER, PASSWORD, "none") is None
    assert build_http_auth(None, PASSWORD) is None
    with pytest.raises(ValueError, match="unknown HTTP auth scheme"):
        build_http_auth(USER, PASSWORD, "ntlm")


# -- V07: source selection, rig / .env precedence, replay --------------------------------
@pytest.fixture(autouse=True)
def _reset_rig():
    rig_mod.install(None)
    yield
    rig_mod.install(None)


@pytest.fixture
def registered(monkeypatch):
    """Run ``_register_inputs`` against recording stand-ins; returns the result."""
    seen = {"inputs": {}, "unavailable": {}}
    monkeypatch.setattr(
        startup.frame_capture,
        "register_input",
        lambda tag, provider: seen["inputs"].__setitem__(tag, provider),
    )
    monkeypatch.setattr(
        startup.frame_capture,
        "mark_unavailable",
        lambda tag, state, reason: seen["unavailable"].__setitem__(tag, (state, reason)),
    )
    monkeypatch.setattr(startup, "stream_provider", lambda url, **options: ("rtsp", url))
    monkeypatch.setattr(startup, "snapshot_provider", lambda url, auth: ("snapshot", url, auth))
    monkeypatch.setattr(startup, "device_provider", lambda device: ("device", device))
    monkeypatch.setattr(settings, "vision_frame_source", "live")
    monkeypatch.setattr(settings, "vision_program_device", None)
    monkeypatch.setattr(settings, "vision_camera_source", "auto")
    for n in range(1, 5):
        monkeypatch.delenv(f"CAMERA_{n}_RTSP_URL", raising=False)
    return seen


def install_cameras(*cameras):
    rig_mod.install(
        RigProfile.from_data({"cameras": list(cameras)}, source="file", path="rig.yaml")
    )


def test_env_rtsp_url_alone_selects_the_stream_without_a_rig_file(registered, monkeypatch):
    monkeypatch.setattr(settings, "camera_1_host", "10.0.0.1")
    monkeypatch.setenv("CAMERA_1_RTSP_URL", "rtsp://10.0.0.1:554/2")
    startup._register_inputs()
    assert registered["inputs"] == {
        "camera_1": ("rtsp", "rtsp://10.0.0.1:554/2")
    }  # and no snapshot input


def test_rig_rtsp_url_wins_over_the_env_setting(registered, monkeypatch):
    monkeypatch.setenv("CAMERA_1_RTSP_URL", "rtsp://10.0.0.1:554/1")
    install_cameras(
        {"id": 1, "host": "10.0.0.1", "atem_input": 1, "rtsp_url": "rtsp://10.0.0.1:554/2"}
    )
    startup._register_inputs()
    assert registered["inputs"]["camera_1"] == ("rtsp", "rtsp://10.0.0.1:554/2")


def test_rig_camera_without_its_own_url_falls_back_to_the_env_setting(registered, monkeypatch):
    monkeypatch.setenv("CAMERA_1_RTSP_URL", "rtsp://10.0.0.1:554/2")
    install_cameras({"id": 1, "host": "10.0.0.1", "atem_input": 1})
    startup._register_inputs()
    assert registered["inputs"]["camera_1"] == ("rtsp", "rtsp://10.0.0.1:554/2")


def test_stream_credentials_come_from_a_secret_reference(registered, monkeypatch):
    monkeypatch.setenv("CAM_STREAM_PW", "p@ss/word")
    install_cameras(
        {
            "id": 1,
            "host": "10.0.0.1",
            "atem_input": 1,
            "rtsp_url": "rtsp://10.0.0.1:554/2",
            "rtsp_username": "viewer",
            "rtsp_password": "${CAM_STREAM_PW}",
        }
    )
    startup._register_inputs()
    assert registered["inputs"]["camera_1"] == (
        "rtsp",
        "rtsp://viewer:p%40ss%2Fword@10.0.0.1:554/2",
    )
    masked = rig_mod.rig().masked()["cameras"][0]
    assert masked["rtsp_password"] == "***" and "p@ss" not in repr(masked)


def test_snapshot_mode_uses_digest_and_the_configured_http_port(registered, monkeypatch):
    monkeypatch.setenv("CAMERA_1_RTSP_URL", "rtsp://10.0.0.1:554/2")
    install_cameras(
        {
            "id": 1,
            "host": "10.0.0.1",
            "port": 8080,
            "username": USER,
            "password": PASSWORD,
            "atem_input": 1,
            "vision_source": "snapshot",
        },
        {
            "id": 2,
            "host": "10.0.0.2",
            "atem_input": 3,
            "snapshot_url": "http://10.0.0.2:81/still.jpg",
        },
    )
    startup._register_inputs()
    kind, url, auth = registered["inputs"]["camera_1"]
    assert (kind, url) == ("snapshot", "http://10.0.0.1:8080/snapshot.jpg")
    assert isinstance(auth, httpx.DigestAuth)
    assert registered["inputs"]["camera_2"] == ("snapshot", "http://10.0.0.2:81/still.jpg", None)


def test_default_port_keeps_the_plain_snapshot_url():
    camera = RigProfile.from_data(
        {"cameras": [{"id": 1, "host": "10.0.0.1", "atem_input": 1}]}
    ).cameras[0]
    assert camera.snapshot() == "http://10.0.0.1/snapshot.jpg"


def test_disabled_camera_registers_nothing_and_is_reported(registered):
    install_cameras({"id": 1, "host": "10.0.0.1", "atem_input": 1, "vision_source": "disabled"})
    startup._register_inputs()
    assert registered["inputs"] == {}
    assert registered["unavailable"]["camera_1"][0] == "disabled"


def test_rtsp_mode_without_a_url_is_a_fault_and_never_falls_back_to_snapshot(registered):
    install_cameras({"id": 1, "host": "10.0.0.1", "atem_input": 1, "vision_source": "rtsp"})
    startup._register_inputs()
    assert registered["inputs"] == {}  # no silent snapshot fallback
    state, reason = registered["unavailable"]["camera_1"]
    assert state == "failed" and "CAMERA_1_RTSP_URL" in reason


def test_global_source_setting_applies_when_the_rig_is_silent(registered, monkeypatch):
    monkeypatch.setattr(settings, "vision_camera_source", "disabled")
    install_cameras(
        {"id": 1, "host": "10.0.0.1", "atem_input": 1},
        {"id": 2, "host": "10.0.0.2", "atem_input": 3, "vision_source": "snapshot"},
    )
    startup._register_inputs()
    assert list(registered["inputs"]) == ["camera_2"]


def test_replay_mode_is_unchanged_by_camera_sources(registered, monkeypatch):
    monkeypatch.setattr(settings, "vision_frame_source", "dir")
    monkeypatch.setattr(settings, "vision_frame_dir", "/replay")
    monkeypatch.setattr(startup, "dir_provider", lambda directory: ("dir", directory))
    monkeypatch.setenv("CAMERA_1_RTSP_URL", "rtsp://10.0.0.1:554/2")
    install_cameras({"id": 1, "host": "10.0.0.1", "atem_input": 1, "vision_source": "disabled"})
    startup._register_inputs()
    assert registered["inputs"] == {
        "program": ("dir", "/replay/program"),
        "camera_1": ("dir", "/replay/camera_1"),
    }


def test_program_device_is_registered_only_when_configured(registered, monkeypatch):
    install_cameras()
    startup._register_inputs()
    assert "program" not in registered["inputs"]
    monkeypatch.setattr(settings, "vision_program_device", "0")  # index zero is a real device
    startup._register_inputs()
    assert registered["inputs"]["program"] == ("device", "0")


def test_masked_profile_hides_credentials_embedded_in_a_url():
    profile = RigProfile.from_data(
        {
            "cameras": [
                {
                    "id": 1,
                    "host": "10.0.0.1",
                    "atem_input": 1,
                    "password": "pw",
                    "rtsp_url": "rtsp://viewer:hunter2@10.0.0.1:554/2",
                    "snapshot_url": "http://10.0.0.1/snapshot.jpg",
                }
            ]
        }
    )
    camera = profile.masked()["cameras"][0]
    assert camera["rtsp_url"] == "rtsp://10.0.0.1:554/2" and camera["password"] == "***"
    assert camera["snapshot_url"] == "http://10.0.0.1/snapshot.jpg"  # nothing to hide: unchanged
    assert "hunter2" not in repr(camera)


def test_legacy_manager_reads_the_same_stream_as_the_named_input(monkeypatch):
    from app.vision.manager import VisionManager

    monkeypatch.setenv("CAMERA_1_RTSP_URL", "rtsp://10.0.0.1:554/1")
    monkeypatch.setenv("CAMERA_2_RTSP_URL", "rtsp://10.0.0.2:554/1")
    monkeypatch.setenv("CAMERA_3_RTSP_URL", "rtsp://10.0.0.3:554/1")
    install_cameras(
        {"id": 1, "host": "10.0.0.1", "atem_input": 1, "rtsp_url": "rtsp://10.0.0.1:554/2"},
        {"id": 2, "host": "10.0.0.2", "atem_input": 3, "vision_source": "disabled"},
    )
    manager = VisionManager()
    urls = {source.camera_id: source.rtsp_url for source in manager.sources}
    named = rig_mod.rig().camera(1).stream_url_with_credentials()
    assert urls == {
        1: named,
        3: "rtsp://10.0.0.3:554/1",
    }  # rig URL shared; disabled skipped; no rig -> env
    assert manager.has_real_camera_source() is True


def test_the_app_runs_one_vision_manager():
    import app.main as main
    from app.dependencies import vision_manager as api_manager
    from app.vision.manager import vision_manager

    assert main.vision_manager is vision_manager is api_manager


# -- C01-C04: blank / comment-only capture settings ----------------------------------------
def env_file(tmp_path, text):
    path = tmp_path / ".env"
    path.write_text(text)
    return path


@pytest.fixture
def clean_env(monkeypatch):
    for key in (
        "VISION_PROGRAM_DEVICE",
        "VISION_FRAME_DIR",
        "SLIDE_VERIFY_DEVICE",
        "CAMERA_1_PASSWORD",
        "SECRET_KEY",
        "CAMERA_1_RTSP_URL",
        "CAMERA_2_RTSP_URL",
        "VISION_TEST_PATTERN",
        "VISION_SNAPSHOT_HZ",
    ):
        monkeypatch.delenv(key, raising=False)


def test_comment_only_and_blank_devices_load_as_absent(tmp_path, clean_env):
    # Exactly how .env.example used to ship these keys: python-dotenv keeps the
    # comment as the value, and the capture layer tried to open it as a device.
    loaded = Settings(
        _env_file=env_file(
            tmp_path,
            (
                "VISION_PROGRAM_DEVICE=               # cv2 device index/name for ATEM program capture\n"
                "VISION_FRAME_DIR=                    # FRAME_SOURCE=dir root\n"
                "SLIDE_VERIFY_DEVICE=                      # cv2 device index/name for the slides tap\n"
            ),
        )
    )
    assert loaded.vision_program_device is None
    assert loaded.vision_frame_dir is None
    assert loaded.slide_verify_device == ""

    blank = Settings(
        _env_file=env_file(tmp_path, "VISION_PROGRAM_DEVICE=\nSLIDE_VERIFY_DEVICE=   \n")
    )
    assert blank.vision_program_device is None and blank.slide_verify_device == ""


def test_real_device_values_are_kept_including_index_zero(tmp_path, clean_env):
    loaded = Settings(
        _env_file=env_file(
            tmp_path,
            (
                "VISION_PROGRAM_DEVICE=0\n"
                "SLIDE_VERIFY_DEVICE=USB Video   # the EasyWorship tap\n"
                "VISION_FRAME_DIR=/data/replay\n"
            ),
        )
    )
    assert loaded.vision_program_device == "0"
    assert loaded.slide_verify_device == "USB Video"
    assert loaded.vision_frame_dir == "/data/replay"


def test_secrets_containing_a_hash_are_not_touched(tmp_path, clean_env):
    loaded = Settings(
        _env_file=env_file(
            tmp_path, ('CAMERA_1_PASSWORD="ab#cd ef"\n' "SECRET_KEY=#starts-with-hash\n")
        )
    )
    assert loaded.camera_1_password == "ab#cd ef"
    assert loaded.secret_key == "#starts-with-hash"


def test_vision_bounds_must_be_positive(tmp_path, clean_env):
    with pytest.raises(Exception) as error:
        Settings(_env_file=env_file(tmp_path, "VISION_SNAPSHOT_HZ=0\n"))
    assert "vision_snapshot_hz" in str(error.value)


def test_legacy_vision_settings_read_the_same_env_file(tmp_path, clean_env):
    loaded = VisionSettings(
        _env_file=env_file(
            tmp_path,
            (
                "CAMERA_1_RTSP_URL=rtsp://10.0.0.1:554/2\n"
                "CAMERA_2_RTSP_URL=              # second camera, not installed yet\n"
                "VISION_TEST_PATTERN=false\n"
                "OLLAMA_MODEL=some-other-subsystem-key\n"
            ),
        )
    )
    assert loaded.rtsp_url(1) == "rtsp://10.0.0.1:554/2"
    assert loaded.rtsp_url(2) is None and loaded.rtsp_url(9) is None
    assert VisionSettings.model_config["env_file"] == Settings.Config.env_file


def test_shipped_env_example_has_no_comment_only_values(clean_env):
    from app.config import comment_only_settings

    comment_only_settings.clear()
    example = rig_mod.REPO_ROOT / ".env.example"
    loaded = Settings(_env_file=example)
    assert loaded.vision_program_device is None and loaded.slide_verify_device == ""
    assert comment_only_settings == set()
    assert VisionSettings(_env_file=example).rtsp_url(1) is None


# -- readiness -------------------------------------------------------------------------------
def rows(**states):
    return {tag: {"state": state} for tag, state in states.items()}


@pytest.mark.parametrize(
    "inputs, status, detail",
    [
        (rows(camera_1="ready", program="ready"), "ok", "2/2 inputs ready"),
        (rows(camera_1="ready", program="stale"), "degraded", "1/2 inputs ready; program stale"),
        (rows(camera_1="connecting"), "degraded", "0/1 inputs ready; camera_1 connecting"),
        (
            rows(camera_1="auth_failed", program="failed"),
            "down",
            "0/2 inputs ready; camera_1 auth_failed, program failed",
        ),
        (rows(camera_1="ready", camera_2="disabled"), "ok", "1/1 inputs ready"),
        (rows(camera_2="disabled"), "degraded", "vision enabled but no input is configured"),
    ],
)
def test_vision_readiness_needs_real_frames(inputs, status, detail):
    component = health._vision_component(inputs)
    assert (component["status"], component["detail"]) == (status, detail)
    assert component["inputs"] == inputs


def test_public_readiness_omits_camera_endpoints_and_error_text():
    inputs = {
        "camera_1": {
            "state": "reconnecting",
            "healthy": False,
            "source": "rtsp",
            "failure": "read_failed",
            "reconnects": 3,
            "endpoint": "rtsp://10.0.0.1:554/2",
            "last_error": "5 consecutive failed reads",
            "sequence": 9,
        }
    }
    row = health._vision_component(inputs)["inputs"]["camera_1"]
    assert row == {
        "state": "reconnecting",
        "healthy": False,
        "source": "rtsp",
        "failure": "read_failed",
        "reconnects": 3,
    }


def test_vision_component_is_off_when_disabled_and_live_when_enabled(monkeypatch):
    monkeypatch.setattr(settings, "vision_enabled", False)
    assert health._vision()["status"] == "off"
    monkeypatch.setattr(settings, "vision_enabled", True)
    monkeypatch.setattr(fc.frame_capture, "status", lambda: rows(camera_1="reconnecting"))
    assert health._vision()["status"] == "down"
    assert "vision" in health.PROBES


def test_capture_events_carry_the_reason(monkeypatch):
    log = EventLog()
    monkeypatch.setattr(fc, "event_bus", log)
    svc = fc.FrameCaptureService()
    svc.startup_grace_seconds = 0.0
    empty = httpx.MockTransport(
        lambda request: httpx.Response(200, headers={"content-type": "image/jpeg"})
    )
    svc.register_input("camera_1", snapshot_provider(SNAPSHOT_URL, None, empty))
    inp = svc._inputs["camera_1"]
    inp.provider()
    svc._update_state(inp)
    assert log.messages == [
        {
            "event": "PERCEPTION_DEGRADED",
            "payload": {
                "source": "vision:camera_1",
                "state": "empty_response",
                "reason": "empty_response",
            },
        }
    ]
