"""Vision subsystem configuration."""

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.config import Settings, blank_to_none
from app.logging_config import get_logger
from app.vision.endpoints import STREAM_SCHEMES, has_scheme

logger = get_logger(__name__)
_refused: set[str] = set()  # settings already reported as not an RTSP URL

CAMERA_RTSP_FIELDS = ("camera_1_rtsp_url", "camera_2_rtsp_url", "camera_3_rtsp_url", "camera_4_rtsp_url")


class VisionSettings(BaseSettings):
    # Reads the same root .env as app.config.Settings (which lists these keys
    # as owned here), so CAMERA_<n>_RTSP_URL means the same thing whether it is
    # set in .env or in the process environment.
    model_config = SettingsConfigDict(
        env_prefix="", case_sensitive=False, env_file=Settings.Config.env_file, extra="ignore"
    )

    # Legacy multi-camera vision manager. Off by default: it only ever starts
    # when a real camera source (CAMERA_<n>_RTSP_URL) is configured, see
    # VisionManager.start(). Synthetic test-pattern sources are never built
    # unless VISION_TEST_PATTERN=true is set explicitly (dev/tests only).
    vision_enabled: bool = False
    vision_test_pattern: bool = False

    camera_1_rtsp_url: str | None = None
    camera_2_rtsp_url: str | None = None
    camera_3_rtsp_url: str | None = None
    camera_4_rtsp_url: str | None = None

    @field_validator(*CAMERA_RTSP_FIELDS, mode="before")
    @classmethod
    def _optional_url(cls, value, info):
        return blank_to_none(value, info.field_name)

    def rtsp_url(self, camera_id: int) -> str | None:
        """``CAMERA_<id>_RTSP_URL``, or None when unset, when the id has no
        setting, or when the value is not an ``rtsp://`` / ``rtsps://`` URL
        (the capture backend would also open files, devices and other
        protocols). A refused value is reported once, by setting name only."""
        field = f"camera_{int(camera_id)}_rtsp_url"
        url = getattr(self, field, None)
        if not url or has_scheme(url, STREAM_SCHEMES):
            return url
        if field not in _refused:
            _refused.add(field)
            logger.error("Camera stream setting ignored: not an rtsp:// or rtsps:// URL", setting=field.upper())
        return None

    video_fps: int = 30
    vision_fps: int = 3

    person_detector_model: str | None = None
    person_detector_device: str = "cpu"
    person_detector_confidence: float = 0.5

    vision_event_threshold: float = 0.75
    ai_action_threshold: float = 0.85

    vision_debug: bool = False
    store_event_frames: bool = False
    event_frame_retention_days: int = 14

    composition_weight_size: float = 0.35
    composition_weight_centering: float = 0.25
    composition_weight_headroom: float = 0.2
    composition_weight_visibility: float = 0.2

    event_debounce_seconds: float = 1.0
    min_event_stability_seconds: float = 1.0
    max_person_track_age_seconds: float = 2.0
    min_camera_hold_seconds: int = 8
    camera_switch_cooldown_seconds: int = 5
    camera_recommendation_minimum_score_difference: float = 0.15
    camera_recommendation_minimum_hold_time: float = 5.0
    max_camera_quality_change: float = 0.05
