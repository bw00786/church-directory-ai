"""Component health aggregation.

Pulls each subsystem's own status accessor (defensively: a broken accessor is a
``degraded`` component, never an exception) and reduces them to one readiness
verdict. Camera health performs read-only liveness probes; the database probe
runs one cheap ``SELECT 1``, so the endpoint is safe to poll every few seconds.

Each component is reported as::

    {"status": "ok" | "degraded" | "down" | "off" | "mock", "detail": str, ...extra}

``off`` means the feature is disabled by configuration; ``mock`` means a mock
integration is in use. Neither counts against readiness; ``down`` does.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Callable, Dict, List, Optional, Sequence

from app.config import settings
from app.health import capabilities
from app.logging_config import get_logger
from app.vision.input_states import STATE_CONNECTING, STATE_DISABLED, STATE_READY

logger = get_logger(__name__)

_db_cache: tuple[float, dict] = (float("-inf"), {})
_DB_CACHE_SECONDS = 10.0


def _component(status: str, detail: str = "", **extra: Any) -> dict:
    return {"status": status, "detail": detail, **extra}


def _safe(name: str, fn: Callable[[], dict]) -> dict:
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 - a failing probe is itself a finding
        # The exception text can hold an address, a path or a connection
        # string: its type is all that is logged or reported.
        logger.warning("health probe failed", component=name, error=type(exc).__name__)
        return _component("degraded", f"probe failed: {type(exc).__name__}")


def _atem() -> dict:
    from app.dependencies import get_atem_service_instance

    service = get_atem_service_instance()
    connected = bool(getattr(service, "_connected", False))
    mock = bool(getattr(service, "mock", False))
    if connected:
        return _component("mock" if mock else "ok", "connected", mock=mock)
    # Why not, without addresses or error text: this row is public.
    session = getattr(service, "session_state", None)
    detail = _ATEM_DOWN.get(session() if callable(session) else None, "not connected")
    return _component("down", detail, mock=mock)


_ATEM_DOWN = {
    "bridge_unreachable": "not connected: ATEM bridge not answering",
    "hardware_disconnected": "not connected: bridge running, no switcher session",
}


def _livestream() -> dict:
    if not getattr(settings, "stream_health_enabled", True):
        return _component("off", "livestream monitor disabled")
    from app.diagnostics.monitor import stream_health_monitor

    return _livestream_component(stream_health_monitor.report())


def _livestream_component(report: dict) -> dict:
    """Map the stream health monitor report to a readiness row."""
    telemetry = report.get("telemetry")
    if report.get("unsupported"):
        return _component("degraded", "ATEM bridge lacks stream telemetry; rebuild atem-bridge")
    if telemetry is None:
        return _component("degraded" if report.get("running") else "off", "no stream telemetry yet")
    level = report.get("level", "ok")
    if level in _STREAM_LEVEL_STATUS:
        diagnosis = (report.get("diagnosis") or {}).get("summary", "")
        return _component(
            _STREAM_LEVEL_STATUS[level], diagnosis, level=level, diagnosis_code=report["diagnosis"]["code"]
        )
    if not telemetry.get("key_configured"):
        return _component("degraded", "no stream key configured on the ATEM")
    return _component("mock" if report.get("mock") else "ok", _stream_detail(telemetry))


_STREAM_LEVEL_STATUS = {"critical": "down", "warning": "degraded"}


def _stream_detail(telemetry: dict) -> str:
    if not telemetry.get("on_air"):
        service = telemetry.get("service_name") or telemetry.get("url_host") or "stream"
        return f"off air; {service} configured"
    mbps = telemetry.get("encoding_bitrate_bps", 0) / 1_000_000
    return (
        f"on air {telemetry.get('timecode') or ''}; cache {telemetry.get('cache_used', 0) * 100:.0f}%; "
        f"{mbps:.1f} Mbps"
    )


def _cameras() -> dict:
    from app.cameras.service import camera_service

    return _camera_component(camera_service.list_cameras())


def _camera_component(cameras: list[dict]) -> dict:
    if not cameras:
        return _component("off", "no cameras configured", cameras=[])
    # This row is public: each camera's condition, not its address.
    public = [{key: value for key, value in camera.items() if key != "host"} for camera in cameras]
    # A ``driver: mock`` camera is registered and never dialled. It is a
    # mock, not a camera that is down; real cameras beside it are judged
    # on their own.
    cameras = [c for c in cameras if c.get("host") != "mock"]
    if not cameras:
        return _component("mock", "mock cameras; no PTZ camera is connected", cameras=public)
    connected = [c for c in cameras if c.get("connected")]
    reachable = [c for c in cameras if c.get("reachable")]
    unchecked = [
        c for c in cameras
        if c.get("connection_detail") in {"not checked", "last camera check is stale"}
    ]
    if len(connected) == len(cameras):
        status = "ok"
    elif connected or reachable or unchecked:
        status = "degraded"
    else:
        status = "down"
    detail = f"{len(connected)}/{len(cameras)} verified; {len(reachable)}/{len(cameras)} reachable"
    if unchecked:
        detail += f"; {len(unchecked)} need a fresh probe"
    return _component(status, detail, cameras=public)


def _easyworship() -> dict:
    from app.easyworship.service import easyworship_service

    info = easyworship_service.status()
    driver = info.get("driver", "")
    if "Mock" in driver:
        return _component("mock", driver, **{k: info.get(k) for k in ("current_item_label",)})
    if info.get("connected"):
        return _component("ok", driver, current_item=info.get("current_item_label"))
    # How far the connection got, without addresses or names: this row is public.
    stage = (info.get("connection") or {}).get("stage")
    detail = f"{driver}: {_EASYWORSHIP_DOWN[stage]}" if stage in _EASYWORSHIP_DOWN else driver
    return _component("down", detail, current_item=info.get("current_item_label"))


_EASYWORSHIP_DOWN = {
    "not_paired": "service answering; this device is not paired (approve it in EasyWorship)",
    "service_unreachable": "EasyWorship remote service not answering",
    "not_found": "no EasyWorship server found",
    "ambiguous": "several EasyWorship servers advertised; none chosen",
    "connecting": "connecting",
}


def _mixer() -> dict:
    from app.mixer.service import mixer_service

    info = mixer_service.status()
    if info.get("mock"):
        return _component("mock", "mock meters")
    if not info.get("connected"):
        return _component("down", "meter feed disconnected")
    if info.get("stale"):
        return _component("degraded", f"meters stale > {info.get('stale_seconds')}s")
    if not info.get("channels"):
        # An open socket is not a meter reading.
        return _component("degraded", "meter feed connected; no meters received yet")
    return _component("ok", "meter feed live")


def _audio() -> dict:
    from app.audio.audio_observer import audio_observer

    info = audio_observer.perception_status()
    if not info.get("usb_enabled"):
        return _component("off", "USB capture disabled (meter feed only)", usb=False)
    if not info.get("usb_active"):
        return _component("degraded", "USB capture not running; meter fallback", usb=False)
    channels = info.get("channels", {})
    fallen = [r for r, c in channels.items() if c.get("source") != "usb"]
    status = "degraded" if fallen else "ok"
    detail = f"{len(channels) - len(fallen)}/{len(channels)} roles on USB"
    return _component(status, detail, usb=True, fallen_back=fallen)


def _ollama() -> dict:
    from app.agents.ollama_discovery import ollama_locator

    # The address stays out of this row: /health/ is served without a login.
    info = ollama_locator.status()
    if not settings.enable_ai_director:
        return _component("off", "AI director disabled")
    if info.get("enabled") and not info.get("host"):
        return _component("degraded", "Ollama not discovered yet")
    return _component("ok", f"configured ({info.get('source') or 'static'})")


# Fixed wording only: /health/ is served without a login, so no model tag,
# address or error text goes into this row.
_MODEL_PROBLEM = {
    "checking": "model warming up",
    "warming": "model warming up",
    "missing": "configured model is not installed on the Ollama server",
    "unsuitable": "configured model does not generate text",
    "unreachable": "Ollama not answering",
    "failed": "model warm-up failed",
}


def _director_problem(runtime: Any) -> str:
    from app.agents.director_model import director_model_state
    from app.agents.llm import director_backoff

    problem = _MODEL_PROBLEM.get(director_model_state.state, "")
    if not problem and director_backoff.degraded:
        problem = "inference failing; retrying with backoff"
    if not problem and getattr(runtime, "advisory_only", False):
        problem = "approval-only: model too slow to act unapproved"
    return problem


def _ai_director() -> dict:
    from app.director.ai_director_runtime import ai_director_runtime

    if not settings.enable_ai_director:
        return _component("off", "disabled")
    running = bool(getattr(ai_director_runtime, "_task", None)) or bool(getattr(ai_director_runtime, "running", False))
    mode = getattr(ai_director_runtime, "mode", "unknown")
    if not running:
        return _component("down", "runtime not running", mode=mode)
    problem = _director_problem(ai_director_runtime)
    degraded = bool(problem) or bool(getattr(ai_director_runtime, "degraded", False))
    detail = f"mode {mode}: {problem}" if problem else f"mode {mode}"
    return _component("degraded" if degraded else "ok", detail, mode=mode)


def _slide_verification() -> dict:
    if not settings.slide_verify_enabled:
        return _component("off", "disabled")
    from app.easyworship.slide_verification import slide_verifier

    snap = slide_verifier.snapshot()
    if snap.get("ocr_available") is False:
        return _component("degraded", snap.get("last_unknown_reason") or "OCR unavailable", **{"consecutive_unknown": snap.get("consecutive_unknown")})
    if snap.get("consecutive_unknown", 0) >= 3:
        return _component("degraded", f"{snap['consecutive_unknown']} unknown verifications in a row")
    return _component("ok", "verifying")


def _vision() -> dict:
    if not settings.vision_enabled:
        return _component("off", "disabled")
    from app.vision.frame_capture import frame_capture

    return _vision_component(frame_capture.status())


# /health/ready is readable without an API key: it reports each input's
# condition, not where the camera is. Endpoints and error text are on the
# authenticated GET /api/director/ai/status.
_PUBLIC_INPUT_FIELDS = ("state", "healthy", "source", "resolution", "fps", "age", "failure", "reconnects")


def _public_input(info: dict) -> dict:
    return {key: info[key] for key in _PUBLIC_INPUT_FIELDS if key in info}


def _vision_component(inputs: Dict[str, dict]) -> dict:
    """Readiness of the vision inputs: ``ok`` only when every enabled input is
    delivering fresh frames, ``down`` when none is. A started capture task or
    an open connection does not count; a decoded frame inside the age limit does."""
    states = {tag: info.get("state") for tag, info in inputs.items()}
    active = {tag: state for tag, state in states.items() if state != STATE_DISABLED}
    public = {tag: _public_input(info) for tag, info in inputs.items()}
    if not active:
        return _component("degraded", "vision enabled but no input is configured", inputs=public)
    waiting = sorted(f"{tag} {state}" for tag, state in active.items() if state != STATE_READY)
    ready = len(active) - len(waiting)
    detail = "; ".join([f"{ready}/{len(active)} inputs ready"] + ([", ".join(waiting)] if waiting else []))
    return _component(_vision_status(ready, list(active.values())), detail, inputs=public)


def _vision_status(ready: int, states: list) -> str:
    if ready == len(states):
        return "ok"
    if ready or set(states) == {STATE_CONNECTING}:
        return "degraded"  # partly working, or still inside the startup grace
    return "down"


def _voice() -> dict:
    from app.voice.service import get_voice_service

    info = get_voice_service().status()
    if not info.get("enabled"):
        return _component("off", "disabled")
    headset = info.get("headset", {})
    return _component("ok" if headset.get("ready") else "degraded", headset.get("error") or "headset ready")


def _database_probe() -> dict:
    from sqlalchemy import text

    from app.database.connection import _engine

    started = time.monotonic()
    try:
        with _engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as exc:  # noqa: BLE001
        return _component("down", f"unreachable: {type(exc).__name__}")
    return _component("ok", f"reachable in {(time.monotonic() - started) * 1000:.0f} ms")


def _database() -> dict:
    global _db_cache
    at, cached = _db_cache
    if time.monotonic() - at < _DB_CACHE_SECONDS and cached:
        return cached
    result = _database_probe()
    _db_cache = (time.monotonic(), result)
    return result


def _memory() -> dict:
    """Production memory from the gate's cached state: no query is run for a
    readiness poll. The server's address and error text stay out of the row."""
    from app.memory.capability import memory_capability

    status = memory_capability.status()
    state = status["state"]
    if state == "ready" and not status["paused"]:
        return _component("ok", "history and similarity search available", state=state)
    if status["paused"]:
        open_now = [name for name in ("store", "search") if status[f"can_{name}"]]
        rest = f"; {' and '.join(open_now)} still works" if open_now else ""
        return _component("degraded", f"memory queries are failing and paused{rest}", state=state)
    if state == "unknown":
        return _component("degraded", "not checked yet", state=state)
    what = "history is recorded; similarity search is off" if status["can_store"] else "nothing is recorded"
    reason = _MEMORY_REASON.get(status["blocker"] or state, "the memory migration has not been applied")
    return _component("degraded", f"{what}: {reason}", state=state, blocker=status["blocker"])


_MEMORY_REASON = {
    "unavailable": "the database cannot be reached",
    "pgvector_not_installed": "pgvector is not installed on the database server",
    "pgvector_no_privilege": "the database user may not create the pgvector extension",
    "pgvector_too_old": "pgvector is older than 0.8.0",
}


PROBES: Dict[str, Callable[[], dict]] = {
    "database": _database,
    "memory": _memory,
    "atem": _atem,
    "livestream": _livestream,
    "cameras": _cameras,
    "easyworship": _easyworship,
    "mixer": _mixer,
    "audio": _audio,
    "ollama": _ollama,
    "ai_director": _ai_director,
    "slide_verification": _slide_verification,
    "vision": _vision,
    "voice": _voice,
}


def component_health() -> Dict[str, dict]:
    """Status of every component; never raises."""
    return {name: _safe(name, probe) for name, probe in PROBES.items()}


def overall_status(components: Dict[str, dict], required: Optional[Sequence[str]] = None) -> str:
    """``ready`` when nothing is down, ``degraded`` when something is degraded, else ``not_ready``.

    With ``required`` (the rig's list) only those components can make the
    system ``not_ready``, and they must be really working: see
    :func:`app.health.capabilities.blocking`."""
    return capabilities.verdict(components, required)


def required_components() -> Optional[List[str]]:
    """The rig's list of components a service cannot start without, or None."""
    try:
        from app.rig.profile import rig

        return rig().required_components()
    except Exception as exc:  # noqa: BLE001 - a broken profile must not take readiness down with it
        logger.warning("health: rig profile unreadable", error=type(exc).__name__)
        return None


def build_report(components: Dict[str, dict], required: Optional[Sequence[str]]) -> dict:
    """The readiness answer for these rows: the verdict, what blocks it,
    what is mocked, and what the room can do. Fixed wording throughout."""
    rows = {
        name: {**row, "required": capabilities.is_required(name, required)} for name, row in components.items()
    }
    return {
        "status": capabilities.verdict(components, required),
        "components": rows,
        "capabilities": capabilities.capability_report(components),
        "blocking": capabilities.blocking(components, required),
        "mock": capabilities.mocked(components),
        "required": "all" if required is None else list(required),
    }


async def readiness_report() -> dict:
    """Read every component, tell the health watch, and build the report."""
    from app.health.retries import retry_state
    from app.health.transitions import health_watch

    components = await component_health_async()
    required = required_components()
    try:
        health_watch.observe(components, required, retry_state())
    except Exception as exc:  # noqa: BLE001 - the watch must never cost the caller its answer
        logger.warning("health watch failed", error=type(exc).__name__)
    return build_report(components, required)


async def component_health_async() -> Dict[str, dict]:
    """Run blocking probes off-loop and live camera probes on the app loop."""
    components = await asyncio.to_thread(component_health)
    try:
        from app.cameras.service import camera_service

        cameras = await camera_service.probe_cameras()
        components["cameras"] = _camera_component(cameras)
    except Exception as exc:  # noqa: BLE001 - a failing probe is itself a finding
        logger.warning("health probe failed", component="cameras", error=type(exc).__name__)
        components["cameras"] = _component("degraded", f"probe failed: {type(exc).__name__}")
    return components
