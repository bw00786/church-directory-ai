"""Application configuration from environment."""

import sys
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings


# Prefixes owned by other settings classes that read the same .env (voice,
# identity/face, legacy vision manager, local audio capture, the Vite build).
# Keys with these prefixes are not errors here.
OTHER_SUBSYSTEM_PREFIXES = (
    "voice_", "tts_", "anthropic_", "face_", "liveness_", "unknown_speaker_",
    "min_role_preset_", "enable_audio_capture", "audio_capture_", "vite_",
    "camera_1_rtsp", "camera_2_rtsp", "camera_3_rtsp", "camera_4_rtsp", "vision_test_pattern",
)


# Optional settings whose value in .env was only a comment (see blank_to_none).
comment_only_settings: set[str] = set()


def blank_to_none(value, field_name: str = ""):
    """Normalise an optional device / path / URL setting: blank is absent.

    python-dotenv keeps an inline comment as the value when nothing precedes
    it (``VISION_PROGRAM_DEVICE=      # cv2 device index``  ->  the literal
    text ``# cv2 device index``), which the capture layer then tried to open
    as a device name. For the few optional fields this is applied to, a value
    that is empty or starts with ``#`` means "not configured". It is field
    specific on purpose: secrets and URLs elsewhere may legitimately contain
    ``#`` and are never touched.
    """
    if value is None or not isinstance(value, str):
        return value
    text = value.strip()
    if text.startswith("#"):
        if field_name:
            comment_only_settings.add(field_name.upper())
        return None
    return text or None


def unknown_dotenv_keys(values: dict, known_fields: set[str]) -> list[str]:
    """Dotenv keys that no settings class owns -- almost always a typo.

    Returned (and logged at startup) rather than raised: several subsystems
    read the same .env with their own prefixes, so a hard failure here would
    reject legitimate keys of another class.
    """
    unknown = []
    for key in values:
        lowered = key.lower()
        if lowered in known_fields or lowered.startswith(OTHER_SUBSYSTEM_PREFIXES):
            continue
        unknown.append(key.upper())
    return unknown


class Settings(BaseSettings):
    """Application settings loaded from .env.

    Unknown keys are ignored by pydantic (other subsystems own their own
    prefixes) but collected in ``Settings.unknown_keys`` and logged once at
    startup so a typo like ``OLLAMA_MODLE`` is visible, not silent.
    """

    unknown_keys: list[str] = Field(default_factory=list, exclude=True)

    @classmethod
    def settings_customise_sources(cls, settings_cls, init_settings, env_settings, dotenv_settings, file_secret_settings):
        def production_dotenv():
            values = dotenv_settings()
            # Voice validates its own settings without becoming a startup dependency.
            kept = {key: value for key, value in values.items()
                    if not key.lower().startswith(("voice_", "tts_", "anthropic_"))}
            kept["unknown_keys"] = unknown_dotenv_keys(values, set(cls.model_fields))
            return kept
        return init_settings, env_settings, production_dotenv, file_secret_settings
    
    # API. Loopback by default: the operator UI normally runs on the same PC.
    # Set API_HOST=0.0.0.0 to serve the LAN -- the auth gate then requires API keys.
    api_host: str = "127.0.0.1"
    api_port: int = 8000
    api_workers: int = 1
    
    # ATEM Bridge
    atem_bridge_host: str = "127.0.0.1"
    atem_bridge_port: int = 8090
    atem_ip: str = "192.168.30.20"
    
    # Database
    postgres_host: str = "localhost"
    postgres_port: int = 5432
    postgres_database: str = "church_production"
    postgres_user: str = "church"
    postgres_password: str = "changeme"
    postgres_pool_size: int = 10
    postgres_max_overflow: int = 20
    postgres_connect_timeout_seconds: int = Field(default=5, ge=1, le=60)
    # Run the additive schema migrations (app.database.migrations) at startup.
    # Failure is logged and reported by /health/ready, never fatal.
    database_migrate_on_startup: bool = True
    database_startup_timeout_seconds: float = 10.0

    # Per-church rig profile (docs/rig-profile.md): cameras, ATEM inputs, mixer
    # channels, PTZ role shots, cue overrides, heading synonyms. Relative paths
    # resolve from the repo root; a missing file means "derive from .env".
    rig_profile_file: str = "rig.yaml"

    # First-run setup wizard (app/api/setup.py): discovery + connectivity tests,
    # writes allow-listed keys to .env (admin key). needs_setup is false on a
    # fully mocked loopback dev box.
    setup_wizard_enabled: bool = True
    setup_probe_timeout_seconds: float = 8.0
    setup_env_file: str = ""                     # empty => the repo .env

    # Rehearsal mode (app/director/rehearsal.py): replay a recording through a
    # private copy of the AI runtime; actions are recorded, never sent to hardware.
    force_mock_during_rehearsal: bool = False    # allow rehearsal while real hardware is configured
    rehearsal_default_gap_seconds: float = 2.0
    rehearsal_recordings_dir: str = "data/recordings"

    # Post-service review (app/director/review.py): bus events kept for GET /director/review.
    review_events_file: str = "data/review_events.jsonl"

    # Serve the built operator UI (frontend/dist) at /app when the directory
    # exists. Empty = <repo>/frontend/dist.
    frontend_dist_dir: str = ""
    
    # Ollama (Qwen) running on the EasyWorship PC; all inference goes through
    # app.agents.llm over Ollama's REST API. Empty OLLAMA_BASE_URL => found
    # automatically (see app.agents.ollama_discovery), starting with port 11434
    # on EASYWORSHIP_REMOTE_HOST / the EASYWORSHIP_AGENT_URL host.
    # Existing ANTHROPIC_* dotenv entries are ignored.
    ollama_base_url: str = ""
    ollama_model: str = "qwen3.8:latest"
    ollama_fast_model: str = "qwen3.8:latest"
    ollama_vision_model: str = "qwen3.8:latest"
    # DHCP auto-discovery of the EasyWorship PC's Ollama (only when OLLAMA_BASE_URL
    # is empty): EasyWorship host/mDNS, localhost, then a port-11434 sweep.
    ollama_discovery_enabled: bool = True
    ollama_discovery_scan: bool = True
    ollama_discovery_subnets: str = ""  # comma-separated /24 prefixes; empty => this machine's /24
    ollama_discovery_interval_seconds: float = Field(default=60.0, ge=5)
    ollama_discovery_timeout_seconds: float = Field(default=1.5, gt=0, le=30)
    ollama_num_ctx: int = Field(default=16384, ge=2048, le=262144)
    ollama_keep_alive: str = "10m"
    ollama_reasoning: bool = False
    llm_max_tokens: int = Field(default=1024, ge=1, le=32768)
    llm_temperature: float = Field(default=0.0, ge=0, le=2)
    llm_timeout_seconds: int = Field(default=480, ge=1, le=600)

    # Voyage AI (Anthropic's recommended embeddings partner -- Anthropic does
    # not offer its own embeddings API). Used for production-memory retrieval
    # (app.memory.embeddings). Falls back to a local deterministic embedding
    # if unset, so the app still works without this key.
    voyage_api_key: str = ""
    voyage_embedding_model: str = "voyage-4-large"

    # Embedding provider selection (app.memory.embeddings): "auto" uses Voyage
    # (if VOYAGE_API_KEY is set) -> nomic-embed-text-v1.5 (free, local, no API
    # key) -> hashed bag-of-words (last resort). Force a specific tier for
    # testing/ops with "voyage" | "nomic" | "hashed".
    embedding_provider: str = "auto"
    nomic_model_name: str = "nomic-ai/nomic-embed-text-v1.5"
    # Pin a specific revision (git commit) for reproducibility/supply-chain
    # safety -- loading uses trust_remote_code=True (see app.memory.embeddings).
    nomic_model_revision: str = ""
    # Load the embedder at startup, off the event loop, with its own limit
    # (app.memory.warmup). The AI director does not wait for it.
    embedding_warmup_on_startup: bool = True
    embedding_warmup_timeout_seconds: float = Field(default=120.0, gt=0, le=1800)
    # Longest one similarity search may run on the database (statement_timeout).
    memory_search_timeout_ms: int = Field(default=2000, ge=50, le=60000)

    # Production Policy
    autonomous_camera_switching: bool = True
    autonomous_transitions: bool = True
    autonomous_stream_start: bool = False
    autonomous_stream_stop: bool = False
    autonomous_recording: bool = False
    
    # AI Behavior
    min_camera_hold_seconds: int = 8
    min_ai_action_confidence: float = 0.85
    max_consecutive_switches: int = 3
    camera_switch_cooldown_seconds: int = 5
    
    # Logging
    log_level: str = "INFO"
    log_format: str = "json"
    
    # Security
    secret_key: str = "your-secret-key-here-change-in-production"
    jwt_algorithm: str = "HS256"
    jwt_expiration_hours: int = 24

    # --- Control-plane authentication (app.security.auth) ---
    # Enforce API keys on every non-public HTTP route and WebSocket.
    api_auth_enabled: bool = True
    # Operator key: X-API-Key / Authorization: Bearer / WebSocket ?token=. Role "operator".
    api_key: str = ""
    # Admin key: role "admin"; required for mutating calls under ADMIN_ONLY_PREFIXES
    # (POST /director/ai/mode, /api/settings).
    api_admin_key: str = ""
    # Let GET/HEAD and read-only WebSockets (/ws/director, /ws/vision, /ws/voice) through without a key.
    api_allow_unauthenticated_reads: bool = False
    # Refuse to start with placeholder secrets / missing keys unless every hardware
    # integration is mocked (dev). Set false only for throwaway test rigs.
    security_strict_startup: bool = True
    
    # Features
    enable_mock_atem: bool = True
    # If True, probe the real ATEM bridge on each connect and use it when reachable,
    # falling back to the mock client automatically otherwise (overrides enable_mock_atem).
    atem_auto_detect: bool = True
    atem_probe_timeout_seconds: float = 1.5
    # Bridge /status poll interval; drives PROGRAM_CHANGED / PREVIEW_CHANGED latency.
    atem_poll_seconds: float = 1.0
    # Livestream health monitor (app.diagnostics; docs/livestream-health.md).
    # Reads RTMP telemetry from the bridge (/stream/diagnostics) and raises
    # LIVESTREAM_WARNING / LIVESTREAM_CRITICAL. Thresholds are starting points;
    # tune them against real services.
    stream_health_enabled: bool = True
    stream_health_poll_seconds: float = 2.0
    stream_cache_warn: float = 0.50            # cache fraction (0-1) ...
    stream_cache_warn_seconds: float = 10.0    # ... sustained this long -> warning
    stream_cache_critical: float = 0.80
    stream_cache_critical_seconds: float = 15.0
    # Early warning when the cache is >= this full and projected to fill soon.
    stream_cache_eta_min: float = 0.20
    stream_cache_eta_warn_seconds: float = 120.0
    # On air but the duration/timer has not advanced for this long -> critical.
    stream_stall_seconds: float = 15.0
    # Stuck in "connecting" for this long -> critical.
    stream_connecting_seconds: float = 20.0
    # No fresh telemetry from the bridge for this long while on air -> critical.
    stream_telemetry_stale_seconds: float = 10.0
    # Network probes run from this PC when a stream problem is detected and by
    # the pre-service check. Blank gateway = skip that probe.
    network_gateway_ip: str = ""
    network_dns_probe_host: str = "www.google.com"
    network_probe_timeout_seconds: float = 3.0
    # Readiness (app/health). Components a service cannot start without, as a
    # comma-separated list (database, atem, cameras, easyworship, mixer, ...);
    # `readiness.required` in rig.yaml wins. Empty keeps the older rule:
    # anything down means not ready and nothing is optional.
    readiness_required_components: str = ""
    # The health watch publishes one COMPONENT_HEALTH event when a component
    # starts failing, one when it has failed for this long, and one when it
    # recovers. 0 for the interval switches the watch off.
    health_watch_interval_seconds: float = Field(default=10.0, ge=0, le=600)
    health_sustained_seconds: float = Field(default=60.0, ge=1, le=3600)
    health_reminder_seconds: float = Field(default=300.0, ge=30, le=86400)
    # ATEM IP resolver: the switcher takes a new DHCP address when power-cycled,
    # so discover it by MAC on the configured subnets instead of pinning ATEM_IP.
    atem_resolve_enabled: bool = True
    atem_resolve_subnets: str = ""  # comma-separated /24 prefixes, e.g. "192.168.4,192.168.1"
    atem_resolve_oui: str = "7c:2e:0d"  # Blackmagic Design OUI
    atem_resolve_mac: str = ""  # exact MAC to prefer over the OUI prefix
    atem_resolve_ping_timeout_ms: int = 300
    enable_ai_director: bool = True
    enable_vision_detection: bool = False
    vision_enabled: bool = False

    # PTZ Camera (example one-camera config; add more fields for more cameras)
    camera_1_name: str = "PTZOptics Camera 1"
    camera_1_host: str | None = None
    camera_1_port: int = 80  # HTTP-CGI port
    camera_1_username: str | None = None
    camera_1_password: str | None = None
    camera_1_visca_port: int = 1240  # VISCA-over-IP TCP port
    camera_1_visca_udp: bool = False  # use UDP instead of TCP
    # UDP only. "sony" = 8-byte sequence-numbered header (the behaviour so far);
    # "raw" = bare VISCA in each datagram. Set it to what the camera's own
    # documentation says; nothing is tried automatically.
    camera_1_visca_framing: Literal["sony", "raw"] = "sony"
    # Login scheme of the camera's web server (control CGI and snapshots). A
    # rejected Digest login is never retried as Basic.
    camera_1_http_auth: Literal["digest", "basic", "none"] = "digest"
    # VISCA-over-IP transport (app.cameras.visca). Two ACK timeouts in a row mark
    # the link dead: commands fall back to HTTP-CGI and a backoff reconnect runs.
    visca_ack_timeout_seconds: float = 0.5
    # PTZOptics sends the completion for preset/absolute moves at end of motion.
    visca_completion_timeout_seconds: float = 8.0
    # 0 = leave the camera's own setting; 1..24 sends the recall-speed command once.
    visca_preset_recall_speed: int = 0

    # Continuous joystick control: auto-stop if no command arrives within this window
    camera_joystick_hold_timeout: float = 1.0

    # Service Director (scripted Sunday service)
    # ATEM program input mapping for the two cameras.
    atem_camera1_input: int = 1  # PTZOptics camera
    atem_camera2_input: int = 2  # EasyWorship laptop (slides)
    ptz_camera_id: int = 1  # CameraService id for the PTZOptics camera
    service_countdown_seconds: int = 300  # opening 5-minute countdown slide

    # Scheduled auto-start (wall clock). Days are comma-separated (mon..sun).
    service_auto_start_enabled: bool = False
    service_start_time: str = "10:00"  # local HH:MM
    service_start_days: str = "sun"
    service_autonomous: bool = True  # AI may auto-advance eligible cues

    # Yamaha MGX16 mixer. The desk itself has no remote-control protocol
    # (faders/preamps/mutes/pan stay on the console), but the companion
    # mgx-ai-mixer app can sit in the USB MAIN return path as a software DSP
    # (per-channel HPF/EQ/comp/trim/FX, feedback guard, mix keeper). We consume
    # its WebSocket for meters/analysis/dsp state and drive its REST API.
    enable_mock_mixer: bool = True
    mixer_ws_url: str = "ws://127.0.0.1:9000/ws"
    mixer_api_url: str | None = None  # defaults to the http:// form of mixer_ws_url
    song_end_silence_db: float = -45.0   # RMS below this counts as "silent"
    song_end_hold_seconds: float = 3.0   # sustained silence that ends a song
    song_max_wait_seconds: float = 900.0  # give up auto-advance after this
    mock_song_seconds: float = 8.0       # simulated song length in mock mode
    # Meter sample older than this (seconds) -- or any sample while the
    # mgx-ai-mixer WebSocket is down -- reads as silence (-90 dBFS) instead of
    # freezing at its last value. One PERCEPTION_DEGRADED per outage.
    mixer_meter_stale_seconds: float = 1.0

    # MGX16 channel -> role mapping (configuration, not hard-coded). These are
    # 1-based channel indices. They serve two consumers: the meter feed
    # (RMS-only) and, when MGX_USB_ENABLED, the USB MAIN multichannel PCM
    # stream (channel N of the device == desk channel N). Keep them aligned.
    mixer_pastor_channel: int = 1
    mixer_liturgist_channel: int = 2
    mixer_vocalist_channel: int = 4
    mixer_congregation_channel: int = 8

    # Voice-activity detection (energy threshold on the mixer RMS meter feed).
    # A channel is "speaking" once its RMS rises above the threshold, and stays
    # "speaking" until it holds below threshold for `speech_silence_hold_seconds`.
    speech_active_db: float = -40.0
    speech_silence_hold_seconds: float = 1.5

    # Whisper transcription (only meaningful for channels with real PCM, i.e.
    # local mic/line-in capture via app.identity.audio_capture — the Yamaha
    # meter feed itself has no raw audio). Disabled unless a whisper backend
    # (faster-whisper or openai-whisper) is installed.
    enable_whisper: bool = False
    whisper_model_size: str = "base"
    whisper_device: str = "cpu"
    whisper_compute_type: str = "int8"

    # MGX16 USB MAIN multichannel PCM capture (WO-MGX-USB-1). The MGX16's USB
    # interface delivers per-channel PCM to the host as a standard multichannel
    # USB audio device — real waveform for VAD/ASR, replacing meter-only RMS.
    # The meter feed remains as a degraded fallback (see AudioObserver arbiter).
    mgx_usb_enabled: bool = False
    mgx_usb_device_name: str = "MGX"       # device-name substring match
    mgx_usb_device_index: int | None = None  # explicit PortAudio index override
    # Narrow the name match to one host API (e.g. "WASAPI", "ASIO"); empty = any.
    # Windows lists the same desk once per host API.
    mgx_usb_host_api: str = ""
    mgx_usb_sample_rate: int = 48000       # raw capture rate; negotiated w/ driver
    mgx_usb_stall_seconds: float = 2.0     # no frames within this => degraded

    # Voice-activity detection provider. "auto" uses Silero when USB capture is
    # active and the energy detector otherwise; "silero"/"energy" force one.
    vad_provider: str = "auto"             # auto | silero | energy
    vad_silero_threshold: float = 0.5
    # Silero VAD is stateful; clear its LSTM/context state after a channel has
    # been silent this long so the previous utterance doesn't bias the next one.
    vad_silero_reset_silence_seconds: float = 3.0

    # Whisper decode: greedy (beam 1) is fastest on CPU; 3-5 trades latency for accuracy.
    whisper_beam_size: int = 1
    # Utterances are flushed to Whisper on a VAD pause (SPEECH_SILENCE_HOLD_SECONDS)
    # or once they reach this length, carrying the last overlap seconds forward.
    whisper_max_utterance_seconds: float = 6.0
    whisper_utterance_overlap_seconds: float = 0.5
    # Max simultaneous Whisper decodes (worker threads) across all roles.
    whisper_max_concurrency: int = 2
    # Drop transcript lines whose confidence (exp(avg_logprob) * (1 - no_speech_prob),
    # duration-weighted over segments) is below this.
    whisper_min_confidence: float = 0.25
    # Roles (comma-separated) whose utterances skip Whisper when classified as
    # singing. Empty = off so the song follower still gets lyrics; TRANSCRIPT
    # payloads always carry is_singing.
    whisper_skip_singing_roles: str = ""

    # Cross-channel bleed suppression: a USB channel more than this many dB below
    # the loudest other active channel in the same ~200 ms window is treated as
    # silence for VAD/ASR (the congregation mic hearing the pastor through the PA).
    audio_bleed_suppress_enabled: bool = True
    audio_bleed_suppress_db: float = 12.0

    # Which role channels get per-channel Whisper ASR (comma-separated). The
    # song follower's roles (incl. congregation) are added while it is enabled.
    whisper_roles: str = "pastor,liturgist,vocalist"

    # EasyWorship slide control.
    enable_mock_easyworship: bool = True
    # Driver selection. "remote" = EasyWorship 7.3+ native Remote Control TCP
    # protocol (preferred: no window focus needed, absolute jumps, state
    # read-back). "agent" = HTTP keystroke agent on the EW machine. "keyboard"
    # = local keystroke injection. "auto" prefers remote when a host is
    # configured, then agent when EASYWORSHIP_AGENT_URL is set, then remote
    # via mDNS discovery (needs `zeroconf`), then keyboard on Windows.
    easyworship_driver: str = "auto"  # auto | remote | agent | keyboard | mock
    # Remote protocol: host/port of the EasyWorship PC (port is announced via
    # mDNS and may change; leave unset to discover). Enable in EasyWorship under
    # Edit > Options > Advanced > "Enable Remote Control", then approve the
    # pairing request once via the Remote toolbar button.
    easyworship_remote_host: str | None = None
    easyworship_remote_port: int | None = None
    easyworship_remote_server_name: str | None = None  # mDNS name filter (multi-EW sites)
    easyworship_remote_device_name: str = "Church Production Director"
    easyworship_remote_uid: str | None = None  # pairing identity; auto-generated + persisted if unset
    easyworship_remote_uid_file: str = ".easyworship_remote_uid"
    easyworship_remote_discovery_seconds: float = 5.0
    # Confirm each navigation command against EasyWorship's pushed status
    # (pres_no/slide_no) and report failure if it never takes effect.
    easyworship_confirm_actions: bool = True
    easyworship_confirm_timeout_seconds: float = 1.5
    # After a next/previous that EasyWorship did not confirm, the same move is
    # not sent again for this long, unless EasyWorship reports its position
    # first: if the first one did take effect, a second skips a slide.
    # 0 turns the hold off.
    easyworship_repeat_guard_seconds: float = 5.0
    # Schedule items in EasyWorship that precede the first service-plan item
    # (e.g. 1 for a standalone countdown slide at the top of the schedule).
    easyworship_schedule_offset: int = 0
    # Keystroke drivers only:
    easyworship_window_title: str = "EasyWorship"
    easyworship_send_mode: str = "foreground"  # "foreground" or "postmessage"
    # When set, control EasyWorship via a remote agent on the EW machine
    # instead of local keystroke injection (e.g. "http://192.168.30.40:8091").
    easyworship_agent_url: str | None = None
    # Shared secret for the EasyWorship keystroke agent (EW_AGENT_TOKEN on the EW PC);
    # sent as X-Agent-Token by HttpAgentDriver.
    easyworship_agent_token: str = ""
    # Key specs per action, matching EasyWorship 7.3+ default hotkeys
    # (Hotkeys2.ini). Comma-separated specs are sent in sequence -- selecting a
    # schedule item (arrow) does not go live by itself, so chain Page Down.
    ew_key_next_slide: str = "down"
    ew_key_prev_slide: str = "up"
    ew_key_next_item: str = "right,pagedown"
    ew_key_prev_item: str = "left,pagedown"
    ew_key_clear: str = "ctrl+c"
    ew_key_logo: str = "ctrl+l"
    ew_key_black: str = "ctrl+b"
    ew_key_live: str = "pagedown"

    # PTZ camera roles (config, not hard-coded): role -> camera id + preset id.
    camera_role_pastor_camera: int = 1
    camera_role_pastor_preset: int = 3  # pastor at the altar rails (the cue sheet uses the same table)
    camera_role_liturgist_camera: int = 1
    camera_role_liturgist_preset: int = 4
    camera_role_vocalist_camera: int = 1
    camera_role_vocalist_preset: int = 2
    camera_role_congregation_camera: int = 1
    camera_role_congregation_preset: int = 6
    camera_role_choir_camera: int = 1
    camera_role_choir_preset: int = 5
    camera_role_wide_camera: int = 1
    camera_role_wide_preset: int = 6

    # AI Service Director (reasoning layer above the cue engine; see
    # docs/ai-director.md). Modes: "manual" (observe only), "assisted"
    # (propose, human approves), "ai_directed" (execute automatically,
    # still gated by the policy engine).
    ai_director_mode: str = "assisted"
    ai_director_poll_seconds: float = 4.0
    # Inference for the director loop (app/ai/service_director.py): the fast
    # model with Ollama structured output and a hard per-cycle deadline. The
    # long LLM_TIMEOUT_SECONDS only governs the assistant/chat path.
    ai_director_model: str = ""                                   # empty => ollama_fast_model
    ai_director_deadline_seconds: float = Field(default=3.0, gt=0, le=60)
    ai_director_max_tokens: int = Field(default=320, ge=32, le=4096)  # capped by llm_max_tokens
    # Load the director's model before the first cycle, with a time limit of
    # its own (a cold load takes far longer than one cycle's deadline).
    ai_director_warmup_on_startup: bool = True
    ai_director_warmup_timeout_seconds: float = Field(default=120.0, gt=0, le=1800)
    # Memory retrieval for the prompt may take this long; past it the cycle
    # goes on without memory.
    ai_director_retrieval_timeout_seconds: float = Field(default=1.0, gt=0, le=30)
    # A decision slower than this, or a model whose recent 95th-percentile
    # latency is, is queued for approval even in ai_directed mode. 0 = no limit.
    ai_director_autonomous_max_latency_seconds: float = Field(default=5.0, ge=0, le=120)
    ai_director_house_rules_file: str = "data/house-rules.md"     # operator-editable HOUSE RULES block
    ai_director_transcript_min_confidence: float = Field(default=0.3, ge=0, le=1)  # hide lines below
    # Proposal queue (app/director/proposals.py): one queue for every AI-runtime
    # proposal with ids, TTL, per-category supersede and effect-level dedupe.
    ai_director_pending_ttl_seconds: float = 90.0
    ai_director_dedupe_seconds: float = 5.0        # same effect within this is dropped; also the recent-effects ledger window
    # Hold AI camera/ATEM cuts while the on-air speaker is mid-utterance (0 = off);
    # `urgent: true` on an action bypasses it. Holds retry every tick, never reject.
    ai_cut_speech_boundary_seconds: float = 0.8
    # Discard a decision whose context_version trails the live context by more than this.
    ai_director_max_context_drift: int = 3
    ai_director_adaptive_file: str = "data/adaptive-confidence.json"
    ai_director_evidence_max_age_seconds: float = 3.0  # older vision observations are "no evidence"
    ai_director_min_confidence: float = 0.80
    # Service-phase reconciliation (app/director/phase.py): LLM state proposals
    # also need an agreeing hard signal (EW item, current/next plan element,
    # speaking pattern); the cue engine's state is authoritative while it runs.
    phase_llm_requires_hard_signal: bool = True
    # vocalist/congregation/choir speaking this long = singing (song family);
    # pastor this long with nobody singing = sermon family if the plan agrees.
    phase_singing_seconds: float = 8.0
    confidence_camera_change: float = 0.85
    confidence_slide_change: float = 0.85
    confidence_atem_transition: float = 0.90

    # Retrieval-augmented context: on each decision cycle, search production
    # memory (past cue/AI actions + decisions, see app.memory) for similar
    # past moments and hand them to the LLM as advisory-only history. Never
    # bypasses the policy engine -- it only informs the reasoning that
    # produces a DirectorDecision, which is gated exactly like any other.
    ai_director_use_memory_rag: bool = True
    ai_director_memory_results: int = 5
    ai_director_memory_min_similarity: float = 0.15

    # -- Autonomy roadmap (docs/ai-director.md). Every flag defaults OFF; with
    # all off the director behaves exactly as before. Proposals from these
    # components honor ai_director_mode: "assisted" queues them for operator
    # approval (the safe default), "ai_directed" executes them policy-gated. --

    # Phase 1: song/reading text-follow slide advance. Aligns the live ASR
    # transcript (liturgist ch 2, vocalist, congregation ch 8) to the live
    # slide's text and proposes EASYWORSHIP_NEXT_SLIDE when the reader reaches
    # the end of the slide. Slide text comes from operator-supplied texts
    # (/api/director/slide-texts) or, failing that, OCR of the camera-2 slides
    # feed (SLIDE_VERIFY_DEVICE). Proposals honor ai_director_mode.
    song_follower_enabled: bool = True
    song_follower_min_confidence: float = 0.72   # matched fraction of the slide's closing words
    song_follower_min_anchor_words: int = 3      # next-slide opening words that must match (catch-up)
    song_follower_tail_words: int = 8            # closing words of a slide used to detect "finished"
    song_follower_roles: str = "liturgist,congregation,vocalist"  # transcript sources
    song_follower_cooldown_seconds: float = 2.5  # min gap between proposed advances
    # Cue ids during which the follower may advance slides (when the cue engine runs).
    song_follower_cues: str = (
        "first_song,call_to_worship_slides,hymn_of_praise,scripture_reading,"
        "lords_prayer,doxology,closing_praise"
    )
    song_follower_texts_file: str = "data/slide-texts.json"  # operator-supplied slide texts
    song_follower_ocr_enabled: bool = True       # fall back to OCR of the camera-2 slides feed
    song_follower_ocr_wait_seconds: float = 3.0  # max wait for the new slide after an advance
    # When to follow: "cues" = only SONG_FOLLOWER_CUES / song service states;
    # "texts" = those, plus any live item with operator-supplied slide texts;
    # "always" = any live item (OCR included), whatever the cue.
    song_follower_scope: Literal["cues", "texts", "always"] = "texts"
    # Poll EasyWorship's live slide + the camera-2 OCR between transcript lines so
    # operator (manual) slide changes resync the follower and drop stale proposals. 0 = off.
    song_follower_watch_seconds: float = 1.0
    # Remember OCR'd slides per EasyWorship item + slide number, so later passes
    # through an item have the next slide's text (look-ahead) without supplied texts.
    song_follower_ocr_learn: bool = True
    song_follower_ocr_learn_file: str = "data/slide-texts-learned.json"
    # Weight of camera-2 screen agreement in a proposal's confidence (0 = audio only).
    song_follower_screen_weight: float = 0.3
    # Per-role trust in the transcript (role:weight); the congregation room mic is noisier.
    song_follower_role_weights: str = "vocalist:1.0,liturgist:1.0,congregation:0.85"

    # Learn from the operator's own slide advances (app.director.operator_learning):
    # slide changes the app didn't command are recorded with the camera-2 slide
    # text, the words heard just before, and timing; the follower reuses them.
    operator_learning_enabled: bool = True
    operator_learning_poll_seconds: float = 1.0
    operator_learning_command_window_seconds: float = 3.0  # app-sent commands within this aren't the operator's
    operator_learning_context_seconds: float = 20.0     # transcript window before a click
    operator_learning_tail_words: int = 12               # words of that window kept per advance
    operator_learning_file: str = "data/operator-slide-advances.json"
    operator_learning_max_samples: int = 8               # newest samples kept per slide
    operator_learning_min_samples: int = 2               # before the follower uses a slide's history
    operator_learning_min_dwell_fraction: float = 0.35   # no advance before this share of the usual slide time (0 = off)
    operator_learning_memory: bool = True                # also write advances to production memory (RAG)

    # Learn from the operator's camera work (app.director.operator_shots): ATEM
    # program changes and preset recalls the app didn't command are recorded
    # per (service_state, speaker_role) and reused as preferred shots, pacing
    # medians and house-style prompt bullets.
    operator_shots_enabled: bool = True
    operator_shots_file: str = "data/operator-shots.json"
    operator_shots_max_samples: int = 12          # newest samples kept per (state, speaker_role)
    operator_shots_min_samples: int = 3           # before preferred_shot / medians are trusted
    operator_shots_min_share: float = 0.6         # majority share needed for preferred_shot
    operator_shots_command_window_seconds: float = 3.0   # app recalls / program changes within this aren't the operator's
    operator_shots_poll_seconds: float = 1.0      # preset poll for reframe detection
    operator_shots_context_seconds: float = 20.0  # transcript window before a cut
    operator_shots_tail_words: int = 12
    operator_shots_speaker_window_seconds: float = 15.0  # a speaker change older than this isn't "reacted to"
    operator_shots_memory: bool = True            # also write samples to production memory (RAG)
    # Raise the AI's minimum hold toward this share of the operator's median hold
    # for the current service part (0 = policy hold only).
    operator_shots_hold_fraction: float = 0.5

    # Phase 2: event-driven decision ticks + predictive PTZ preview staging.
    ai_director_event_driven: bool = True        # nudge a decision tick on key events
    ai_director_event_min_interval_seconds: float = 1.0  # debounce event nudges
    ptz_predictive_preview: bool = False         # pre-stage PTZ + ATEM preview, never cuts

    # Phase 3: service-end recognition + shutdown bundle.
    service_end_enabled: bool = False
    service_end_keywords: str = "benediction,go in peace,amen and amen,depart in peace,you are dismissed"
    service_end_silence_seconds: float = 45.0    # sustained quiet after arming => ended
    service_end_auto_shutdown: bool = False      # ai_directed may run the stop bundle

    # Phase 4: learning loop, adaptive confidence, evidence fusion.
    ai_director_learning_enabled: bool = False   # record operator approvals/rejections to memory
    ai_director_adaptive_confidence: bool = False
    ai_director_adaptive_step: float = 0.02      # per-outcome threshold nudge
    ai_director_adaptive_min: float = 0.60
    ai_director_adaptive_max: float = 0.98
    ai_director_evidence_fusion: bool = False    # require vision to corroborate camera cuts

    # Vision observation & PTZ verification layer (WO-VISION-1). Gated by
    # vision_enabled (VISION_ENABLED); byte-identical to pre-WO when off.
    vision_detector: str = "auto"          # auto | yolo | opencv_hog
    # Sampling rate of every named vision input: how often perception gets a
    # frame. For a snapshot camera it is the HTTP poll rate; for an RTSP camera
    # the stream is drained at its native rate and sampled at this rate.
    vision_snapshot_hz: float = Field(1.0, gt=0)
    vision_ring_minutes: int = Field(10, gt=0)   # diagnostic frame ring buffer (memory)
    # Byte cap on that ring, per input: 10 min of 640x360 BGR at 1 Hz is ~396 MiB.
    vision_ring_max_mb: int = Field(64, gt=0)
    vision_min_fps: float = Field(0.2, ge=0)     # below this -> input is degraded
    # A frame older than this is stale: no evidence, and the input is not ready.
    vision_stall_seconds: float = Field(3.0, gt=0)
    # How long a new input may take to deliver its first frame before it is failed.
    vision_startup_grace_seconds: float = Field(10.0, gt=0)
    vision_rtsp_timeout_ms: int = Field(5000, gt=0)  # RTSP open/read timeout
    # Per-camera frame source when rig.yaml does not say: auto (RTSP when
    # CAMERA_<n>_RTSP_URL is set, else snapshot) | rtsp | snapshot | disabled.
    vision_camera_source: Literal["auto", "rtsp", "snapshot", "disabled"] = "auto"
    vision_program_device: str | None = None  # cv2 device index/name for program
    vision_frame_source: str = "live"      # live | dir
    vision_frame_dir: str | None = None    # FRAME_SOURCE=dir root (per-tag subdirs)

    # Per-role expected-subject ROI as fractional "x,y,w,h" (all in [0,1]).
    vision_role_roi_pastor: str = "0.30,0.15,0.40,0.75"
    vision_role_roi_liturgist: str = "0.30,0.15,0.40,0.75"
    vision_role_roi_vocalist: str = "0.25,0.15,0.50,0.75"
    vision_role_roi_congregation: str = "0.05,0.20,0.90,0.70"
    vision_role_roi_choir: str = "0.10,0.15,0.80,0.75"
    vision_role_roi_wide: str = "0.05,0.10,0.90,0.85"

    # PTZ verification (FR-3).
    ptz_verify_action: str = "enforce"     # enforce | log (observation-only)
    ptz_verify_delay_ms: int = 1500        # motor-settle delay before checking
    ptz_offset_max: float = 0.25           # max |subject offset| for a pass
    ptz_block_seconds: float = 8.0         # block preview->program on bad framing
    ptz_unverified_max: int = 5            # consecutive unverified -> assisted
    ptz_subject_wait_seconds: float = 30.0  # empty-stage re-check window

    # Ollama vision escalation (FR-4). Optional, off by default, out of hot loop.
    vision_llm_enabled: bool = False
    vision_llm_max_px: int = 1024
    vision_llm_max_per_min: int = 2

    # EasyWorship slide-change verification via OCR (WO-EWVERIFY-1/-2/-3).
    # Independent of vision_enabled -- confirms a commanded next/prev
    # slide/item action visibly changed the on-screen text, captured from a
    # *dedicated* camera-2/EasyWorship-laptop tap (separate from the switched
    # ATEM program feed, e.g. an HDMI splitter + capture device on the
    # laptop's own output). When enabled with an empty/unopenable device the
    # app hard-fails at startup (a verification feature that never runs is a
    # green light wired to nothing).
    slide_verify_enabled: bool = False
    slide_verify_device: str = ""          # cv2 device index/name for the slides feed
    slide_verify_poll_ms: int = 400        # stabilization poll interval
    slide_verify_timeout_seconds: float = 4.0  # give up -> alert + halt automation
    # Run easyocr on the GPU (CUDA) instead of CPU. Off by default: the
    # EasyWorship tap machine is usually a laptop without CUDA.
    slide_ocr_gpu: bool = False
    # Lyric-aware semantic verification (WO-EWVERIFY-3). Independent toggle on
    # top of SLIDE_VERIFY_ENABLED; enabling it without change-detection is a
    # startup error. Compares stable post-action OCR text to the expected
    # lyric text via fuzzy match; below SEMANTIC_THRESHOLD -> alert + halt.
    slide_verify_semantic_enabled: bool = False
    slide_verify_semantic_threshold: float = 0.75

    @field_validator("vision_program_device", "vision_frame_dir", "mgx_usb_device_index", mode="before")
    @classmethod
    def _optional_capture_setting(cls, value, info):
        return blank_to_none(value, info.field_name)

    @field_validator("slide_verify_device", mode="before")
    @classmethod
    def _optional_slide_device(cls, value, info):
        return blank_to_none(value, info.field_name) or ""

    class Config:
        env_file = Path(__file__).resolve().parents[2] / ".env"
        case_sensitive = False
        extra = "ignore"
    
    @property
    def atem_bridge_url(self) -> str:
        """Get the ATEM bridge base URL."""
        return f"http://{self.atem_bridge_host}:{self.atem_bridge_port}"
    
    @property
    def database_url(self) -> str:
        """Get PostgreSQL connection string."""
        return (
            f"postgresql+psycopg://{self.postgres_user}:{self.postgres_password}@"
            f"{self.postgres_host}:{self.postgres_port}/{self.postgres_database}"
        )


# Global settings instance. Constructing this parses every env/.env value; an
# unparseable numeric/boolean value raises here (pydantic names the offending
# field) -- fail loud at startup, never silently fall back to defaults.
try:
    settings = Settings()
except Exception as exc:  # pragma: no cover - exercised via subprocess in tests
    print(f"FATAL: invalid configuration -- {exc}", file=sys.stderr)
    raise

if comment_only_settings:
    print(
        "WARNING: these settings hold only a comment and are treated as not set "
        "(put the comment on its own line): " + ", ".join(sorted(comment_only_settings)),
        file=sys.stderr,
    )

if settings.unknown_keys:
    print(
        "WARNING: .env contains keys no setting recognises (typo?): " + ", ".join(sorted(settings.unknown_keys)),
        file=sys.stderr,
    )
