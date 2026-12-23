"""FastAPI application initialization."""

import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI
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
    if not _vision_manager_wanted():
        return
    try:
        await vision_manager.start()
    except Exception:
        logger.exception("Failed to start vision manager")


async def _stop_vision_manager() -> None:
    if not _vision_manager_wanted():
        return
    try:
        await vision_manager.stop()
    except Exception:
        logger.exception("Failed to stop vision manager")


async def _stop_stream_owners() -> None:
    """Every reader has released its camera stream by shutdown; stop any owner
    still registered so no capture thread outlives the app."""
    try:
        from app.vision.stream_capture import stream_registry

        await asyncio.to_thread(stream_registry.shutdown)
    except Exception:
        logger.exception("Failed to stop camera stream owners")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan - startup and shutdown."""
    # Startup
    logger.info("Church Production Director starting...", version=APP_VERSION)

    # Security gate: placeholder secrets or missing API keys are tolerated only
    # when every hardware integration is mocked (a developer laptop).
    problems = startup_auth_check() + placeholder_secret_problems(settings)
    for problem in problems:
        logger.error("startup security check failed", problem=problem)
    all_mocked = settings.enable_mock_atem and settings.enable_mock_mixer and settings.enable_mock_easyworship
    if problems and settings.security_strict_startup and not all_mocked:
        raise RuntimeError("Refusing non-mock startup: " + "; ".join(problems))
    voice = None
    try:
        from app.voice.service import get_voice_service
        voice = get_voice_service()
        await voice.start()
    except Exception:
        logger.exception("Voice attention unavailable; production continues")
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

    # Database schema: additive migrations, best effort. The app keeps running
    # without Postgres (memory/history degrade); /health/ready reports it.
    if settings.database_migrate_on_startup:
        try:
            from app.database.cli import migrate as migrate_schema

            version = await asyncio.wait_for(
                asyncio.to_thread(migrate_schema), timeout=settings.database_startup_timeout_seconds
            )
            logger.info("database schema ready", version=version)
        except Exception as exc:  # noqa: BLE001
            logger.warning("database unavailable or migration failed; continuing without persistence", error=str(exc))

    await _start_vision_manager()

    # Start the mixer meter feed (listen-only) for song-end detection.
    try:
        from app.mixer.service import mixer_service
        await mixer_service.start()
    except Exception:
        logger.exception("Failed to start mixer service")

    # Start the AI Director's audio observer (per-channel VAD on the Yamaha
    # DM3/MGX16 meter feed) and its decision-loop runtime.
    try:
        from app.audio.audio_observer import audio_observer
        await audio_observer.start()
    except Exception:
        logger.exception("Failed to start audio observer")

    # Keep the AI's ServiceContext current from hard signals (ATEM, EasyWorship,
    # VAD, cue engine) before the decision loop starts reading it.
    try:
        from app.director.context_sync import context_sync
        await context_sync.start()
    except Exception:
        logger.exception("Failed to start context sync")

    try:
        from app.director.ai_director_runtime import ai_director_runtime
        await ai_director_runtime.start()
    except Exception:
        logger.exception("Failed to start AI Director runtime")

    # Vision observation & PTZ verification (WO-VISION-1). Gated by
    # VISION_ENABLED; when off, nothing here runs (regression gate).
    if settings.vision_enabled:
        try:
            from app.vision.startup import start_vision_layer

            await start_vision_layer()
        except Exception:
            logger.exception("Failed to start vision layer")

    # Slide-change verification (WO-EWVERIFY-1/-2/-3). Gated independently by
    # SLIDE_VERIFY_ENABLED (not VISION_ENABLED). Config is validated here and
    # an enabled-but-unusable capture (empty/unopenable device) is a hard
    # startup failure -- intentionally NOT wrapped in try/except: a
    # verification feature that is "on" but never runs is a green light wired
    # to nothing.
    from app.easyworship.slide_verification import start_slide_verification

    await start_slide_verification()

    # Start local microphone/line-in capture for real-audio voice diarization
    # (disabled by default; requires ENABLE_AUDIO_CAPTURE=true and hardware).
    try:
        from app.identity.audio_capture import audio_capture_service
        await audio_capture_service.start()
    except Exception:
        logger.exception("Failed to start audio capture service")

    # Start recording director cue activity into production memory.
    try:
        from app.memory.event_recorder import memory_event_recorder
        await memory_event_recorder.start()
    except Exception:
        logger.exception("Failed to start memory event recorder")

    # Start the scheduled auto-start loop for the service director.
    try:
        from app.director.scheduler import service_scheduler
        await service_scheduler.start()
    except Exception:
        logger.exception("Failed to start service scheduler")

    # Connect EasyWorship slide control (mock, native remote protocol, HTTP
    # agent, or local keystrokes -- see EASYWORSHIP_DRIVER).
    try:
        from app.easyworship.service import easyworship_service
        await easyworship_service.start()
    except Exception:
        logger.exception("Failed to start EasyWorship service")

    # Find Ollama on the EasyWorship PC (DHCP) unless OLLAMA_BASE_URL is set.
    try:
        from app.agents.ollama_discovery import ollama_locator
        await ollama_locator.start()
    except Exception:
        logger.exception("Failed to start Ollama discovery")

    # Learn from the operator's own slide advances (EasyWorship + camera 2).
    try:
        from app.director.operator_learning import operator_advance_recorder
        await operator_advance_recorder.start()
    except Exception:
        logger.exception("Failed to start operator slide-advance learning")

    # Keep the post-service review event log (program changes, mode changes,
    # pauses, degraded/restored, rehearsal windows).
    try:
        from app.director.review import review_recorder
        await review_recorder.start()
    except Exception:
        logger.exception("Failed to start review event recorder")

    # Learn from the operator's camera work (ATEM cuts + preset recalls).
    try:
        from app.director.operator_shots import operator_shot_recorder
        await operator_shot_recorder.start()
    except Exception:
        logger.exception("Failed to start operator shot learning")

    # Auto-detect ATEM: connect the shared service at startup so the real
    # bridge is used automatically when reachable, mock otherwise.
    try:
        from app.dependencies import get_atem_service_instance
        atem_service = get_atem_service_instance()
        await atem_service.start()
    except Exception:
        logger.exception("Failed to start ATEM auto-connect task")

    # Livestream health: alerts when the ATEM stream cache fills or its timer stalls.
    try:
        from app.diagnostics.monitor import stream_health_monitor
        await stream_health_monitor.start()
    except Exception:
        logger.exception("Failed to start livestream health monitor")

    # ATEM/EasyWorship came up after the context sync: seed program/item now.
    try:
        from app.director.context_sync import context_sync
        await context_sync.initial_sync()
    except Exception:
        logger.exception("Context initial sync failed")

    # Register every camera in the rig profile (rig.yaml; defaults = camera_1_*
    # settings). An invalid rig.yaml is a startup error: fail loud, not silent.
    from app.rig import rig as _rig

    _rig()  # raises RigProfileError naming the offending field
    try:
        from app.cameras.service import register_from_profile

        registered = register_from_profile(camera_service)  # registers + starts connect tasks
        logger.info("Cameras registered from rig profile", cameras=registered)
    except Exception:
        logger.exception("Failed to register cameras from the rig profile")

    yield

    try:
        from app.diagnostics.monitor import stream_health_monitor
        await stream_health_monitor.stop()
    except Exception:
        logger.exception("Failed to stop livestream health monitor")
    try:
        await get_atem_service_instance().stop()
    except Exception:
        logger.exception("Failed to stop ATEM connection monitor")

    if voice is not None:
        try:
            await voice.stop()
        except Exception:
            logger.exception("Voice shutdown failed; production shutdown continues")
    await _stop_vision_manager()
    if settings.vision_enabled:
        try:
            from app.vision.startup import stop_vision_layer

            await stop_vision_layer()
        except Exception:
            logger.exception("Failed to stop vision layer")
    if settings.slide_verify_enabled:
        try:
            from app.easyworship.slide_verification import stop_slide_verification

            await stop_slide_verification()
        except Exception:
            logger.exception("Failed to stop slide verification")
    try:
        from app.mixer.service import mixer_service
        await mixer_service.stop()
    except Exception:
        logger.exception("Failed to stop mixer service")
    try:
        from app.audio.audio_observer import audio_observer
        await audio_observer.stop()
    except Exception:
        logger.exception("Failed to stop audio observer")
    try:
        from app.director.ai_director_runtime import ai_director_runtime
        await ai_director_runtime.stop()
    except Exception:
        logger.exception("Failed to stop AI Director runtime")
    try:
        from app.director.context_sync import context_sync
        await context_sync.stop()
    except Exception:
        logger.exception("Failed to stop context sync")
    try:
        from app.identity.audio_capture import audio_capture_service
        await audio_capture_service.stop()
    except Exception:
        logger.exception("Failed to stop audio capture service")
    try:
        from app.memory.event_recorder import memory_event_recorder
        await memory_event_recorder.stop()
    except Exception:
        logger.exception("Failed to stop memory event recorder")
    try:
        from app.director.scheduler import service_scheduler
        await service_scheduler.stop()
    except Exception:
        logger.exception("Failed to stop service scheduler")
    try:
        from app.easyworship.service import easyworship_service
        await easyworship_service.stop()
    except Exception:
        logger.exception("Failed to stop EasyWorship service")
    try:
        from app.agents.ollama_discovery import ollama_locator
        await ollama_locator.stop()
    except Exception:
        logger.exception("Failed to stop Ollama discovery")
    try:
        from app.director.operator_learning import operator_advance_recorder
        await operator_advance_recorder.stop()
    except Exception:
        logger.exception("Failed to stop operator slide-advance learning")
    try:
        from app.director.operator_shots import operator_shot_recorder
        await operator_shot_recorder.stop()
    except Exception:
        logger.exception("Failed to stop operator shot learning")
    try:
        from app.director.review import review_recorder
        await review_recorder.stop()
    except Exception:
        logger.exception("Failed to stop review event recorder")
    await _stop_stream_owners()
    try:
        from app.vision.executors import shutdown_all

        shutdown_all()
    except Exception:
        logger.exception("Failed to stop perception thread pools")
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
    is degraded, ``not_ready`` when one is down. Never triggers inference.
    """
    from app.health.registry import component_health_async, overall_status

    components = await component_health_async()
    return {
        "status": overall_status(components),
        "version": APP_VERSION,
        "components": components,
        "checks": {"api": "ok"},
    }


@app.get("/health/ollama")
async def health_ollama():
    """On-demand check of the local model and inference, not just configuration."""
    from app.agents.llm import check_ollama_connection

    return await check_ollama_connection()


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
