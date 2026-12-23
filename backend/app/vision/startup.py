"""Vision layer startup wiring (WO-VISION-1, WO-VISION-RTSP).

Registers the configured frame-capture inputs and starts the perception loop.
Kept out of main.py so the wiring is testable and the lifespan stays readable.
Only invoked when ``VISION_ENABLED`` is true.

Inputs:

- ``program``      the ATEM program capture device, when ``VISION_PROGRAM_DEVICE``
  is set (a blank value means there is none).
- ``camera_<id>``  one per rig camera, from the camera's source mode
  (``CameraSpec.source_mode``): ``rtsp`` reads the camera's shared stream
  owner, ``snapshot`` polls its HTTP still (Digest auth), ``disabled``
  registers nothing. There is no automatic fallback from one to the other: a
  camera set to RTSP that cannot deliver frames is reported not ready.
- ``VISION_FRAME_SOURCE=dir`` replaces all of them with directory replay.
"""

from __future__ import annotations

from typing import Optional

from app.cameras.http_auth import build_http_auth
from app.config import settings
from app.logging_config import get_logger
from app.vision.frame_capture import (
    STATE_DISABLED,
    STATE_FAILED,
    FrameProvider,
    device_provider,
    dir_provider,
    frame_capture,
    snapshot_provider,
    stream_provider,
)
from app.vision.endpoints import split_credentials
from app.vision.perception import perception_loop
from app.vision.stream_capture import rtsp_capture_factory

logger = get_logger(__name__)


def _camera_provider(camera, tag: str) -> Optional[FrameProvider]:
    """The live frame provider for one rig camera, or None when it has none."""
    mode = camera.source_mode()
    if mode == "disabled":
        frame_capture.mark_unavailable(tag, STATE_DISABLED, "vision_source is disabled")
        return None
    missing = camera.unresolved_env_refs(mode)
    if missing:
        # An unset "${VAR}" would otherwise become a login with no password,
        # retried against the camera for as long as the app runs.
        return _misconfigured(tag, f"not set in the environment: {', '.join(missing)}")
    return _rtsp_provider(camera, tag) if mode == "rtsp" else _snapshot_provider(camera, tag)


def _misconfigured(tag: str, reason: str) -> None:
    logger.error("Vision camera input misconfigured", tag=tag, reason=reason)
    frame_capture.mark_unavailable(tag, STATE_FAILED, reason)


def _rtsp_provider(camera, tag: str) -> Optional[FrameProvider]:
    url = camera.stream_url_with_credentials()
    if not url:
        return _misconfigured(
            tag, f"vision_source is rtsp but camera {camera.id} has no rtsp_url / CAMERA_{camera.id}_RTSP_URL"
        )
    return stream_provider(url, capture_factory=rtsp_capture_factory(settings.vision_rtsp_timeout_ms))


def _snapshot_provider(camera, tag: str) -> Optional[FrameProvider]:
    url = camera.snapshot()
    if not url:
        return None
    try:
        # A login written into the URL is used as authentication with the
        # camera's scheme, never sent in the URL itself.
        url, url_username, url_password = split_credentials(url)
    except ValueError:
        return _misconfigured(tag, "snapshot_url is not a valid URL")
    if url_username:
        username, password = url_username, url_password
    else:
        username, password = camera.resolved_username(), camera.resolved_password()
    return snapshot_provider(url, build_http_auth(username, password, camera.snapshot_auth))


def _register_inputs() -> None:
    use_dir = settings.vision_frame_source == "dir" and settings.vision_frame_dir

    # Program output input.
    if use_dir:
        frame_capture.register_input("program", dir_provider(f"{settings.vision_frame_dir}/program"))
    elif settings.vision_program_device is not None:
        frame_capture.register_input("program", device_provider(settings.vision_program_device))

    from app.rig import rig

    for camera in sorted(rig().cameras, key=lambda c: c.id):
        tag = f"camera_{camera.id}"
        if use_dir:
            frame_capture.register_input(tag, dir_provider(f"{settings.vision_frame_dir}/{tag}"))
            continue
        provider = _camera_provider(camera, tag)
        if provider is not None:
            frame_capture.register_input(tag, provider)


async def start_vision_layer() -> None:
    _register_inputs()
    await frame_capture.start()
    try:
        await perception_loop.start()  # validates ROIs; may raise on misconfig
    except Exception:
        logger.exception("Perception loop refused to start (check VISION_ROLE_ROI_*)")
    # FR-5: register vision verdicts with WO-CONF-1 if it has landed.
    try:
        from app.vision.evidence import wire_into_conf

        wire_into_conf()
    except Exception:
        logger.exception("Vision evidence wiring failed")


async def stop_vision_layer() -> None:
    await perception_loop.stop()
    await frame_capture.stop()
