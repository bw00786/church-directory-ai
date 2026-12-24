"""FastAPI application initialization."""

import asyncio
import importlib
import inspect
from contextlib import asynccontextmanager
from typing import Any, Callable, Sequence, Tuple, Union

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from app.config import settings
from app.logging_config import setup_logging, get_logger
from app.api import register_routes
from app.vision.manager import vision_manager  # the one instance the API and tools also use
from app.cameras.service import camera_service
from app.config import settings as global_settings
from app.api.versioning import ApiVersionMiddleware
from app.security.auth import ApiKeyAuthMiddleware, startup_auth_check
from app.security.secrets_check import placeholder_secret_problems

from app.version import APP_VERSION

# Setup logging
setup_logging(log_format=settings.log_format, log_level=settings.log_level)
logger = get_logger(__name__)


def _vision_manager_wanted() -> bool:
    return settings.vision_enabled or vision_manager.has_real_camera_source()


async def _start_vision_manager() -> None:
    """Start the legacy multi-camera vision manager. A camera that cannot be
    reached is retried in the background and reported by /health/ready; it
    must not stop the app (manual control always works)."""
    if _vision_manager_wanted():
        await vision_manager.start()


async def _stop_vision_manager() -> None:
    if _vision_manager_wanted():
        await vision_manager.stop()


async def _stop_stream_owners() -> None:
    """Every reader has released its camera stream by shutdown; stop any owner
    still registered so no capture thread outlives the app."""
    from app.vision.stream_capture import stream_registry

    await asyncio.to_thread(stream_registry.shutdown)


async def _start_atem() -> None:
    from app.dependencies import get_atem_service_instance

    await get_atem_service_instance().start()


async def _stop_atem() -> None:
    from app.dependencies import get_atem_service_instance

    await get_atem_service_instance().stop()


# A lifecycle step: what to call and what to log when it fails. The call is
# either a function or "module:attribute.path", imported only when the step
# runs, so a subsystem that cannot be imported is one logged failure and not a
# failed startup. Steps run in the order listed.
Step = Tuple[Union[str, Callable[[], Any]], str]


async def _attempt(step: Step) -> None:
    """Run one step. A failure is logged and never raised: production carries
    on without that subsystem and /health/ready reports it."""
    target, failure = step
    try:
        result = (_resolve(target) if isinstance(target, str) else target)()
        if inspect.isawaitable(result):
            await result
    except Exception:
        logger.exception(failure)


def _resolve(target: str) -> Callable[[], Any]:
    module_name, _, path = target.partition(":")
    found: Any = importlib.import_module(module_name)
    for name in path.split("."):
        found = getattr(found, name)
    return found


async def _attempt_all(steps: Sequence[Step]) -> None:
    for step in steps:
        await _attempt(step)


_START_CORE: Tuple[Step, ...] = (
    (_start_vision_manager, "Failed to start vision manager"),
    # The mixer meter feed (listen-only) for song-end detection.
    ("app.mixer.service:mixer_service.start", "Failed to start mixer service"),
    # The AI Director's audio observer (per-channel VAD on the Yamaha DM3/MGX16
    # meter feed) and its decision-loop runtime.
    ("app.audio.audio_observer:audio_observer.start", "Failed to start audio observer"),
    # Keep the AI's ServiceContext current from hard signals (ATEM, EasyWorship,
    # VAD, cue engine) before the decision loop starts reading it.
    ("app.director.context_sync:context_sync.start", "Failed to start context sync"),
    # Check the director's model tag and load it, in the background and with
    # a time limit of its own, before the decision loop's first cycle: a cold
    # load inside a cycle's deadline is otherwise reported as a failure.
    ("app.agents.director_model:director_model_state.start", "Failed to start AI Director model warm-up"),
    ("app.director.ai_director_runtime:ai_director_runtime.start", "Failed to start AI Director runtime"),
)

# Vision observation & PTZ verification (WO-VISION-1). Gated by VISION_ENABLED;
# when off, nothing here runs (regression gate).
_START_VISION_LAYER: Step = ("app.vision.startup:start_vision_layer", "Failed to start vision layer")

_START_SERVICES: Tuple[Step, ...] = (
    # Local microphone/line-in capture for real-audio voice diarization
    # (disabled by default; requires ENABLE_AUDIO_CAPTURE=true and hardware).
    ("app.identity.audio_capture:audio_capture_service.start", "Failed to start audio capture service"),
    # Record director cue activity into production memory.
    ("app.memory.event_recorder:memory_event_recorder.start", "Failed to start memory event recorder"),
    # Load the text embedder now, off the loop, so the director's first
    # cycle does not wait for it.
    ("app.memory.warmup:memory_warmup.start", "Failed to start embedding warm-up"),
    # The scheduled auto-start loop for the service director.
    ("app.director.scheduler:service_scheduler.start", "Failed to start service scheduler"),
    # EasyWorship slide control (mock, native remote protocol, HTTP agent, or
    # local keystrokes -- see EASYWORSHIP_DRIVER).
    ("app.easyworship.service:easyworship_service.start", "Failed to start EasyWorship service"),
    # Find Ollama on the EasyWorship PC (DHCP) unless OLLAMA_BASE_URL is set.
    ("app.agents.ollama_discovery:ollama_locator.start", "Failed to start Ollama discovery"),
    # Learn from the operator's own slide advances (EasyWorship + camera 2).
    (
        "app.director.operator_learning:operator_advance_recorder.start",
        "Failed to start operator slide-advance learning",
    ),
    # The post-service review event log (program changes, mode changes,
    # pauses, degraded/restored, rehearsal windows).
    ("app.director.review:review_recorder.start", "Failed to start review event recorder"),
    # Learn from the operator's camera work (ATEM cuts + preset recalls).
    ("app.director.operator_shots:operator_shot_recorder.start", "Failed to start operator shot learning"),
    # Auto-detect ATEM: connect the shared service at startup so the real
    # bridge is used automatically when reachable, mock otherwise.
    (_start_atem, "Failed to start ATEM auto-connect task"),
    # Livestream health: alerts when the ATEM stream cache fills or its timer stalls.
    ("app.diagnostics.monitor:stream_health_monitor.start", "Failed to start livestream health monitor"),
    # Announce component failures and recoveries even when no one is polling
    # readiness. Its first look is one interval from now, after the rest is up.
    ("app.health.transitions:health_watch.start", "Failed to start the health watch"),
    # ATEM/EasyWorship came up after the context sync: seed program/item now.
    ("app.director.context_sync:context_sync.initial_sync", "Context initial sync failed"),
)

_STOP_STREAMING: Tuple[Step, ...] = (
    ("app.diagnostics.monitor:stream_health_monitor.stop", "Failed to stop livestream health monitor"),
    (_stop_atem, "Failed to stop ATEM connection monitor"),
)

_STOP_VISION_MANAGER: Step = (_stop_vision_manager, "Failed to stop vision manager")
_STOP_VISION_LAYER: Step = ("app.vision.startup:stop_vision_layer", "Failed to stop vision layer")
_STOP_SLIDE_VERIFICATION: Step = (
    "app.easyworship.slide_verification:stop_slide_verification",
    "Failed to stop slide verification",
)

_STOP_SERVICES: Tuple[Step, ...] = (
    ("app.health.transitions:health_watch.stop", "Failed to stop the health watch"),
    ("app.mixer.service:mixer_service.stop", "Failed to stop mixer service"),
    ("app.audio.audio_observer:audio_observer.stop", "Failed to stop audio observer"),
    ("app.director.ai_director_runtime:ai_director_runtime.stop", "Failed to stop AI Director runtime"),
    ("app.director.context_sync:context_sync.stop", "Failed to stop context sync"),
    ("app.identity.audio_capture:audio_capture_service.stop", "Failed to stop audio capture service"),
    ("app.memory.event_recorder:memory_event_recorder.stop", "Failed to stop memory event recorder"),
    ("app.memory.warmup:memory_warmup.stop", "Failed to stop embedding warm-up"),
    ("app.agents.director_model:director_model_state.stop", "Failed to stop AI Director model warm-up"),
    ("app.director.scheduler:service_scheduler.stop", "Failed to stop service scheduler"),
    ("app.easyworship.service:easyworship_service.stop", "Failed to stop EasyWorship service"),
    ("app.agents.ollama_discovery:ollama_locator.stop", "Failed to stop Ollama discovery"),
    (
        "app.director.operator_learning:operator_advance_recorder.stop",
        "Failed to stop operator slide-advance learning",
    ),
    ("app.director.operator_shots:operator_shot_recorder.stop", "Failed to stop operator shot learning"),
    ("app.director.review:review_recorder.stop", "Failed to stop review event recorder"),
    (_stop_stream_owners, "Failed to stop camera stream owners"),
    ("app.vision.executors:shutdown_all", "Failed to stop perception thread pools"),
)


def _security_gate() -> None:
    """Placeholder secrets or missing API keys are tolerated only when every
    hardware integration is mocked (a developer laptop)."""
    problems = startup_auth_check() + placeholder_secret_problems(settings)
    for problem in problems:
        logger.error("startup security check failed", problem=problem)
    all_mocked = settings.enable_mock_atem and settings.enable_mock_mixer and settings.enable_mock_easyworship
    if problems and settings.security_strict_startup and not all_mocked:
        raise RuntimeError("Refusing non-mock startup: " + "; ".join(problems))


async def _start_voice() -> Any:
    """The voice attention service, or None when it is unavailable."""
    try:
        from app.voice.service import get_voice_service

        voice = get_voice_service()
        await voice.start()
        return voice
    except Exception:
        logger.exception("Voice attention unavailable; production continues")
        return None


async def _stop_voice(voice: Any) -> None:
    if voice is None:
        return
    try:
        await voice.stop()
    except Exception:
        logger.exception("Voice shutdown failed; production shutdown continues")


def _log_configuration() -> None:
    logger.info(
        "configuration",
        atem_ip=settings.atem_ip,
        mock_atem_enabled=settings.enable_mock_atem,
        mock_mixer_enabled=settings.enable_mock_mixer,
        mock_easyworship_enabled=settings.enable_mock_easyworship,
        easyworship_driver=settings.easyworship_driver,
        camera_1_host=settings.camera_1_host,
        ai_director_enabled=settings.enable_ai_director,
        ai_director_mode=settings.ai_director_mode,
        service_autonomous=settings.service_autonomous,
        service_auto_start=settings.service_auto_start_enabled,
        vision_enabled=settings.vision_enabled,
    )


async def _migrate_database() -> None:
    """Additive schema migrations, best effort. The app keeps running without
    Postgres (memory/history degrade); /health/ready reports it."""
    if settings.database_migrate_on_startup:
        await _run_migration()
    await _read_memory_capability()


async def _run_migration() -> None:
    from app.database.cli import _reason
    from app.database.cli import migrate as migrate_schema
    from app.database.migrations import MigrationBlocked

    try:
        version = await asyncio.wait_for(
            asyncio.to_thread(migrate_schema), timeout=settings.database_startup_timeout_seconds
        )
        logger.info("database schema ready", version=version)
    except MigrationBlocked as blocked:
        # History is recorded; similarity search stays off until the server changes.
        logger.warning(
            "memory search unavailable: the vector migration is blocked",
            blocker=blocked.blocker, detail=str(blocked),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("database unavailable or migration failed; continuing without persistence", error=_reason(exc))


async def _read_memory_capability() -> None:
    """Whatever the migration did, read what the database offers (catalog
    queries only) so memory is gated from the first call."""
    from app.memory.capability import memory_capability

    try:
        state = await asyncio.wait_for(
            asyncio.to_thread(memory_capability.refresh), timeout=settings.database_startup_timeout_seconds
        )
        logger.info("production memory capability", state=state, **{
            key: value for key, value in memory_capability.status().items()
            if key in ("blocker", "can_store", "can_search")
        })
    except Exception as exc:  # noqa: BLE001
        logger.warning("could not read the memory capability", error=type(exc).__name__)


def _register_cameras() -> None:
    """Register every camera in the rig profile (rig.yaml; defaults =
    camera_1_* settings). An invalid rig.yaml is a startup error: fail loud,
    not silent."""
    from app.rig import rig as _rig

    _rig()  # raises RigProfileError naming the offending field
    try:
        from app.cameras.service import register_from_profile

        registered = register_from_profile(camera_service)  # registers + starts connect tasks
        logger.info("Cameras registered from rig profile", cameras=registered)
    except Exception:
        logger.exception("Failed to register cameras from the rig profile")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan - startup and shutdown."""
    logger.info("Church Production Director starting...", version=APP_VERSION)
    _security_gate()
    voice = await _start_voice()
    _log_configuration()
    await _migrate_database()
    await _attempt_all(_START_CORE)
    if settings.vision_enabled:
        await _attempt(_START_VISION_LAYER)

    # Slide-change verification (WO-EWVERIFY-1/-2/-3). Gated independently by
    # SLIDE_VERIFY_ENABLED (not VISION_ENABLED). Config is validated here and
    # an enabled-but-unusable capture (empty/unopenable device) is a hard
    # startup failure -- intentionally NOT run through _attempt: a
    # verification feature that is "on" but never runs is a green light wired
    # to nothing.
    from app.easyworship.slide_verification import start_slide_verification

    await start_slide_verification()

    await _attempt_all(_START_SERVICES)
    _register_cameras()

    yield

    await _attempt_all(_STOP_STREAMING)
    await _stop_voice(voice)
    await _attempt(_STOP_VISION_MANAGER)
    if settings.vision_enabled:
        await _attempt(_STOP_VISION_LAYER)
    if settings.slide_verify_enabled:
        await _attempt(_STOP_SLIDE_VERIFICATION)
    await _attempt_all(_STOP_SERVICES)
    logger.info("Church Production Director shutting down...")


# Create FastAPI app
app = FastAPI(
    title="Church Production Director API",
    description="AI-assisted church worship production control",
    version=APP_VERSION,
    lifespan=lifespan,
)

# API-key authentication on every non-public route and WebSocket (app.security.auth).
# Added before CORS so CORS stays outermost and 401/503 responses carry CORS headers.
app.add_middleware(ApiKeyAuthMiddleware)
# Canonical /api/v1/... paths rewrite to the legacy router prefixes. Added after
# auth so it runs first (Starlette middleware is outermost-last).
app.add_middleware(ApiVersionMiddleware)

# Add CORS middleware for development
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# Health endpoint
@app.get("/health")
async def health_check():
    """Basic health check."""
    return {"status": "healthy", "version": APP_VERSION}


@app.get("/health/live")
async def health_live():
    """Liveness probe - application is running."""
    return {"status": "alive"}


@app.get("/health/ready")
async def health_ready():
    """Readiness: aggregated component health (app.health.registry).

    ``status`` is ``ready`` when nothing is down, ``degraded`` when a component
    is degraded, ``not_ready`` when one is down (or, when the rig lists what
    it requires, when a required one is down, off or mocked). ``capabilities``
    says what the room can do; ``mock`` lists components that are not the
    real equipment. Never triggers inference.
    """
    from app.health.registry import readiness_report

    report = await readiness_report()
    return {
        "status": report["status"],
        "version": APP_VERSION,
        "components": report["components"],
        "checks": {"api": "ok"},
        "capabilities": report["capabilities"],
        "blocking": report["blocking"],
        "mock": report["mock"],
        "required": report["required"],
    }


# /health/ is served without a key. A caller who could not read a protected
# path gets the verdict of the Ollama check and nothing that places the
# server (address, discovery, model tag), and cannot make the model run more
# often than this.
_ANONYMOUS_OLLAMA_CHECK_SECONDS = 30.0
_ANONYMOUS_OLLAMA_SHOWN = ("ok", "provider", "capabilities", "reply", "error")
_anonymous_ollama: dict = {"at": None, "result": None}
_anonymous_ollama_lock = asyncio.Lock()


async def _anonymous_ollama_check(check: Callable[[], Any]) -> dict:
    async with _anonymous_ollama_lock:
        at, now = _anonymous_ollama["at"], asyncio.get_running_loop().time()
        if at is None or now - at >= _ANONYMOUS_OLLAMA_CHECK_SECONDS:
            result = await check()
            shown = {key: result[key] for key in _ANONYMOUS_OLLAMA_SHOWN if key in result}
            _anonymous_ollama.update(at=now, result=shown)
        return _anonymous_ollama["result"]


@app.get("/health/ollama")
async def health_ollama(request: Request):
    """On-demand check of the local model and inference, not just configuration."""
    from app.agents.llm import check_ollama_connection
    from app.security.auth import may_read_protected

    if may_read_protected(request.scope):
        return await check_ollama_connection()
    return await _anonymous_ollama_check(check_ollama_connection)


# Root endpoint
@app.get("/")
async def root():
    """API root endpoint."""
    return {
        "name": "Church Production Director",
        "version": APP_VERSION,
        "docs": "/docs",
    }


# Register all routes
register_routes(app)

# Serve the built operator UI at /app when frontend/dist exists (single origin:
# no CORS, no dev proxy). `npm run build` in frontend/ produces it.
try:
    from pathlib import Path

    from fastapi.staticfiles import StaticFiles

    _dist = Path(settings.frontend_dist_dir) if settings.frontend_dist_dir else Path(__file__).resolve().parents[2] / "frontend" / "dist"
    if (_dist / "index.html").exists():
        app.mount("/app", StaticFiles(directory=str(_dist), html=True), name="operator-ui")
        logger.info("Operator UI served", path="/app", dist=str(_dist))
    else:
        logger.info("Operator UI not built; /app not mounted", dist=str(_dist))
except Exception:  # noqa: BLE001
    logger.exception("Failed to mount the operator UI")

logger.info("FastAPI app created and configured", routes_registered=True)
