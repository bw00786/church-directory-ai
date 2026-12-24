# AI Church Production Director

A complete, modular AI-assisted church worship production control system for Blackmagic ATEM Mini Pro ISO + PTZ cameras.

## Overview

This is a production-grade system designed for churches to automate and assist in managing worship service camera direction, streaming, and recording—while maintaining human control and safety throughout.

### Key Capabilities

- **Blackmagic ATEM Control** — Program/Preview switching, Cut/Auto transitions, streaming, recording. The switcher takes a new DHCP address each time it boots, so a built-in resolver discovers it by MAC on your subnets (`ATEM_RESOLVE_SUBNETS`) — no `.env` edit or backend restart between Sundays.
- **Livestream health monitoring** — Watches the ATEM's RTMP stream through the bridge (cache fill, on-air timer, bitrate, status, stream key present) and alerts the operator's headset when the stream is failing even though the ATEM still shows ON AIR: cache building, timer frozen, stuck connecting, or telemetry lost. Network probes from the PC (router, DNS, streaming server, ATEM) name the likely cause, e.g. an ATEM-only outbound failure versus a church internet outage. A one-click pre-service stream check catches a missing stream key before worship. The UI shows the faults without the headset: a red banner for critical faults, toasts for warnings including "cache full in ~N s", a tab-title prefix, optional desktop notifications, and a Livestream panel with a cache meter and a Troubleshoot button ([docs/livestream-health.md](docs/livestream-health.md))
- **PTZOptics Camera Control** — Full driver over VISCA-over-IP (TCP/UDP) + HTTP-CGI: pan/tilt/zoom, presets, and press-and-hold joystick
- **Scripted Service Director** — Runs a Sunday cue sheet that drives the ATEM and PTZOptics camera, advancing manually, on a timer, on song-end, or by AI decision
- **EasyWorship Slide Control** — Drives EasyWorship 7.3+ over its native Remote Control TCP protocol (the same channel as EW's Stream Deck plug-in): no window focus, absolute `gotoSchedule`/`gotoSlide` jumps, and live position read-back so every slide change is confirmed. The EasyWorship PC is found over mDNS and rediscovered when its DHCP address changes. Keystroke injection remains as a fallback
- **Scheduled Auto-Start** — Optionally starts the service automatically at a configured time on selected weekdays
- **Yamaha MGX16 Mixer** — Captures per-channel PCM from the MGX16 USB MAIN interface for real Silero VAD + per-role Whisper, and controls the companion `mgx-ai-mixer` software-DSP layer on the USB return path (per-channel HPF/EQ/comp/trim, feedback guard, mix keeper). The desk's own faders/preamps/mutes have no remote protocol and stay advisory
- **Cue-Advance AI** — Ollama (Qwen, on the EasyWorship PC) decides cue advances from observations (transcript/vision), gated by the policy engine. With `OLLAMA_BASE_URL` empty the backend auto-discovers Ollama on the EasyWorship PC, so DHCP address changes need no `.env` edit
- **AI Service Director** — A reasoning layer above the cue engine: the Ollama model observes a live `ServiceContext` kept current from ATEM, EasyWorship, per-role VAD and cue-engine events (who is speaking, what is on air, where the plan is, time since the last cut) and proposes typed actions with per-action confidence. Proposals pass one queue with ids, TTL and dedupe against cue-engine actions, hold/cooldown/speech-boundary pacing, and per-category confidence checks in `manual`/`assisted`/`ai_directed` mode. The LLM only *proposes* a service phase; hard signals decide. Inference runs on the fast model under a 3 s deadline and backs off when Ollama is down
- **Learns the operator** — Every slide the operator advances by hand and every cut or preset they take on the panel is recorded with context (what was heard, who was speaking, hold time) and reused: learned advance cues and dwell guards for the slide follower, preferred shots and pacing per part of the service, and house-style rules in the AI prompt (`GET /api/learning/*`)
- **Off-air PTZ staging** — Cues move the camera on preview and take it only after it settles; the congregation never sees a pan. One role→preset table serves the cue sheet, the AI and the assistant
- **Per-church rig profile** — `rig.yaml` describes cameras and ATEM inputs, mixer channels per role, role shots, cue overrides and order-of-service heading synonyms, so another church runs the director without editing Python ([docs/rig-profile.md](docs/rig-profile.md))
- **AI Assistant** — Chat with the Ollama-backed assistant to query production history, check live mixer meter activity, and control supported ATEM, camera, slide, and director functions by name; high-risk actions (stream, record, mic mute, preset overwrite, mixer DSP engage) require operator confirmation
- **Production Control Panel** — React/Vite web interface with real-time WebSocket updates: cue sheet with order-of-service upload, one joystick per camera, AI Director panel with approve/reject, countdowns, held reasons and Pause/Resume, ATEM Undo, a component health checklist, a first-run setup wizard, rehearsal mode (replay a recording with no hardware access) and a post-service review page
- **Secure by default** — API-key authentication (operator/admin) on every control route and WebSocket, loopback bind, per-install generated secrets, placeholder secrets refuse startup, shared-secret EasyWorship agent
- **Reliable perception** — Anti-aliased per-channel audio with hardware timestamps and bleed suppression, per-channel Silero VAD, Whisper confidence, tri-state slide OCR that never halts on an outage, stale-meter protection, fresh frame grabbing, VISCA reconnect with CGI fallback, ATEM program/preview change events
- **Event Audit Trail** — Complete logging of all production actions and AI decisions
- **Production Memory** — PostgreSQL + pgvector for semantic retrieval of past services, including how the operator advanced slides by hand
- **Indexed RAG** — Server-side cosine search with HNSW indexes and explicit
  embedding-model isolation. Run the additive
  [database migration](docs/backend-setup.md#database-migrations) before starting
  an upgraded backend; `GET /api/memory/status` reports schema/index readiness.
  On a server without pgvector history is still recorded and search is off,
  with the reason reported ([memory database](docs/memory-database.md)).
- **Policy Engine** — Granular permission control on AI and human actions
- **Manual Override** — Full manual control available even with all AI services offline

## Architecture

```
React/Vite Frontend
    ↓ REST/WebSocket
FastAPI Backend
    ├─ Production Services (ATEM, Cameras)
    └─ LangGraph AI (Ollama)
         ├─ Validated Tools
         ├─ Policy Engine
         └─ ATEM Service
               ↓
         C++ ATEM Bridge (HTTP)
               ↓
         Blackmagic ATEM SDK
               ↓
         ATEM Mini Pro ISO
```

**Critical Principle:** The LLM never directly accesses hardware. All AI actions flow through policy validation and verified tool execution.

## Service Director (scripted Sunday service)

The director walks a **cue sheet** ([backend/app/director/script.py](backend/app/director/script.py)) that
drives the ATEM (camera 1 = PTZOptics, camera 2 = EasyWorship laptop) and the
PTZOptics presets. Each cue advances by one of:

- **Manual** — operator presses Next in the cue-sheet panel
- **Timer** — e.g. the opening 5-minute countdown
- **Song end** — the Yamaha MGX16 meter feed shows the vocalist (ch 5) and
  congregation (ch 8) fall silent
- **AI** — Ollama decides from an observation (e.g. "the liturgist finished the
  scripture"), gated by the policy confidence threshold and autonomous mode

Human and AI share the same `next()`/`goto()` engine, so the operator can always
override. A wall-clock **scheduler** can auto-start the service (default Sundays
10:00).

At slide cues the director also drives **EasyWorship** (go live on the countdown,
`next_item` for songs / call to worship / prayer / scripture / bumper video /
Lord's Prayer / doxology, and `clear` at the end). EasyWorship 7.3+
is controlled over its native **Remote Control TCP protocol** (enable it under
Edit > Options > Advanced, pair once via the Remote toolbar button); EasyWorship
reports back the live schedule item and slide number, so each command is
confirmed rather than assumed. Keystroke injection — in-process or via a small
remote agent ([backend/easyworship_agent/agent.py](backend/easyworship_agent/agent.py)) —
remains as a fallback (`EASYWORSHIP_DRIVER`). See [docs/director.md](docs/director.md).

### Weekly order of service

The default cue sheet covers the full Vernon UMC flow (countdown, praise, announcements,
children's message, call to worship, hymn, scripture, bumper video, sermon, communion,
Lord's Prayer, community prayers, offering and doxology, closing praise, benediction,
service end). To match a specific week, use **Load Order of Service** on the cue sheet
panel to upload the pastor's `.docx` or `.txt`. Section headings are matched by rules;
if none match, the Ollama model picks from the known cues (it can't add new actions). The new
cue sheet replaces the loaded one until the backend restarts, and uploads are
rejected while a service is running. The EasyWorship schedule must contain the same
items in the same order, since slide cues advance one item at a time. Each upload is
saved as service history (`GET /director/script/history`) and rebuilds the AI
Director's expected service plan, so the AI anticipates that week's actual flow.

### Director API

| Method | Path                     | Description                                  |
| ------ | ------------------------ | -------------------------------------------- |
| GET    | `/director/status`       | Running state + current/next cue             |
| GET    | `/director/script`       | The full cue sheet                           |
| POST   | `/director/script/order` | Build the cue sheet from order-of-service text |
| POST   | `/director/script/upload` | Build the cue sheet from an uploaded `.docx`/`.txt` |
| GET    | `/director/script/history` | Saved orders of service (service history) |
| POST   | `/director/start`        | Start the service (`{"autonomous": bool}`)   |
| POST   | `/director/stop`         | Stop                                         |
| POST   | `/director/next`         | Advance one cue (manual)                     |
| POST   | `/director/goto/{index}` | Jump to a cue                                |
| GET/POST | `/director/schedule`   | View / set the auto-start schedule           |
| POST   | `/director/suggest`      | Feed a raw advance suggestion                |
| POST   | `/director/observe`      | AI proposes a cue advance from an observation (mode-gated, queued) |
| WS     | `/ws/director`           | Live cue/action stream for the panel         |

> **Yamaha MGX16 note:** the desk has no published remote-control protocol, so
> fader/pan actions are **advisory cues** (shown to the operator). Per-channel
> tone and dynamics *are* controllable through the companion `mgx-ai-mixer`
> app's software-DSP takeover on the USB MAIN return path (HPF/EQ/comp/trim,
> feedback guard, mix keeper) — see [docs/director.md](docs/director.md#mixer-wiring-yamaha-mgx16).
> Audio is consumed two ways: per-channel **USB MAIN PCM** (real VAD + Whisper,
> preferred) and the companion app's **meter/analysis WebSocket** (fallback).

## AI Service Director

Assistant chat requires the complete backend runtime, including compatible
LangGraph core/prebuilt packages. Ollama health alone does not verify agent
construction. The backend regression suite now exercises the real graph and
a read-only test tool through the chat endpoint.

### Operator-headset Voice Attention

The dashboard now has a **Voice Attention** panel: enable/disable, mute,
repeat, test, queue, priority, feedback and read-only routing status. The
modular backend speaks only deterministic attention/warning/critical events;
routine decisions and successful operations stay silent. Livestream health
alerts (`LIVESTREAM_WARNING` / `LIVESTREAM_CRITICAL`) are spoken and clear
themselves when the stream recovers. The LLM cannot send
arbitrary speech or execute actions through the voice service.

Playback defaults **disabled**, with `attention_only` as the default mode.
Speech uses **local open-source Piper**, separate from Qwen/Ollama text generation;
Azure TTS is removed and no cloud speech credentials are required.
`TTS_PROVIDER=piper` is the default (`disabled` is the alternative), with
`TTS_PIPER_VOICE=en_US-ljspeech-high`, `TTS_PIPER_MODEL_DIR=data/piper-voices`
and `TTS_TIMEOUT_SECONDS=30`. Voice assets must be installed explicitly; runtime
never downloads models. No custom voice cloning is provided.

The stock US English female LJ Speech high model outputs 22,050 Hz audio; its
[model card](https://huggingface.co/rhasspy/piper-voices/raw/main/en/en_US/ljspeech/high/MODEL_CARD)
identifies the source dataset as public domain. The
[Piper engine](https://github.com/OHF-Voice/piper1-gpl) is GPL-3.0; review engine
and model terms separately before redistribution. Speaking rate is supported,
but prosody is model-specific and limited: expressiveness/breathiness metadata
does not guarantee control over the sound or a particular timbre.

The synthesis child writes only a temporary WAV, never plays to a system device,
and is killed on mute/cancellation or timeout. Playback uses only the separately
configured backend headset output—never the browser/system default, Yamaha,
ATEM or a virtual loopback device. **LEVN LE-HS016 Superior / Core Audio** has
been detected locally, but physical PA/stream/recording isolation is **not
verified**. Keep `VOICE_ENABLED=false` and `VOICE_ROUTING_VERIFIED=false` until
onsite verification; device detection and silent synthesis are not routing proof.

Alerts and feedback use PostgreSQL with a bounded local retry outbox. Voice
failures do not stop production. Stream/record shutdown proposals now use the
existing Assistant confirmation panel, even when voice is disabled.

See [voice configuration, APIs and Sunday acceptance tests](docs/ai-director.md#voice-attention-system)
and [deployment requirements](docs/backend-setup.md#operator-headset-voice-deployment).

Above the scripted cue engine, an **AI Service Director** reasons over the live
service: per-channel voice activity from the Yamaha MGX16 (pastor/liturgist/
vocalist/congregation, channels 1/2/4/8 by default) feeds a `ServiceContext`
(current `ServiceState`, recent transcript, camera/ATEM/EasyWorship state),
which the Ollama model uses to propose typed actions (camera role, ATEM cut/auto,
EasyWorship advance). Every action passes per-category confidence thresholds in
the policy engine before executing — the LLM never touches hardware directly.

Operating modes (`manual` / `assisted` / `ai_directed`) and pending-action
approval are controlled via `/director/ai/*` and shown in the frontend's **AI
Service Director** panel. See [docs/ai-director.md](docs/ai-director.md) for
the full design and [docs/current-architecture.md](docs/current-architecture.md)
for the system as it existed before this layer was added.

### Autonomy roadmap

Four components extend the director toward full autonomy. All except the Phase 1
slide follower are **gated off by default**; their proposals honor the operating
mode (queued for approval in `assisted`). See the
[Autonomy roadmap](docs/ai-director.md#autonomy-roadmap-phases-14) for details.

- **Phase 1 — Line-by-line slide follower (on by default):** follows the
  liturgist (ch 2), vocalist and congregation (ch 8) as they read or sing and
  advances to the next slide *within* the live EasyWorship item when the closing
  words of the current slide are heard. Slide text comes from per-item texts
  (`PUT /api/director/slide-texts`) or OCR of the camera-2 slides feed
  (`SONG_FOLLOWER_ENABLED`, see [director.md](docs/director.md#line-by-line-slide-follower)).
  It resyncs when the operator clicks a slide by hand, remembers OCR'd slides
  for next-slide look-ahead, blends camera-2 screen agreement into its
  confidence, trusts the congregation mic less than the vocalist, and can follow
  beyond song cues (`SONG_FOLLOWER_SCOPE`). It also learns from the operator:
  every slide advanced by hand (any mode, including `manual`) is recorded with
  the camera-2 slide text, the words heard just before the click and the timing,
  then reused as advance cues and timing guards, and written to production
  memory for the AI director (`OPERATOR_LEARNING_ENABLED`,
  `GET /api/director/operator-advances`).
- **Phase 2 — Event-driven ticks + predictive PTZ:** wakes the decision loop on
  perception events and pre-stages the next shot on ATEM *preview* without
  cutting (`AI_DIRECTOR_EVENT_DRIVEN`, `PTZ_PREDICTIVE_PREVIEW`).
- **Phase 3 — Service-end recognition:** detects the benediction + sustained
  quiet and proposes the wind-down (stop stream/record, blank slides, home
  cameras). Stream/record stops require explicit operator confirmation
  (`SERVICE_END_ENABLED`).
- **Phase 4 — Trust layer:** records operator overrides to memory, adapts
  per-category confidence from feedback, and requires vision to corroborate
  camera cuts (`AI_DIRECTOR_LEARNING_ENABLED`, `AI_DIRECTOR_ADAPTIVE_CONFIDENCE`,
  `AI_DIRECTOR_EVIDENCE_FUSION`).

## AI Assistant

A chat assistant ([backend/app/agents/assistant.py](backend/app/agents/assistant.py),
`POST /api/assistant/chat`) answers questions about past services and the
roster, reports live status, and controls supported functions through typed tools
([backend/app/agents/assistant_tools.py](backend/app/agents/assistant_tools.py)):

| Subsystem | Tools |
| --- | --- |
| ATEM | `atem_show_source("camera"\|"slides", cut\|auto)`, `atem_set_program_input(input_id)`, `atem_set_preview`, `atem_cut`, `atem_auto`, `get_atem_status` |
| ATEM & livestream troubleshooting | `troubleshoot_atem` (checks each layer: bridge running, switcher session and last connect error, ATEM ping, stream telemetry, stream health and key, router/DNS/streaming server; returns ordered next steps), `get_livestream_health`, `get_stream_incidents`, `check_network_path`, `run_stream_preflight` (all read-only); fixes `request_atem_reconnect(rescan_address)` and `request_restart_stream` (confirmation-gated) |
| PTZOptics | `camera_move_to_role` (pastor/liturgist/vocalist/congregation/choir/wide), `camera_move_to_preset`, `camera_move_absolute`, `camera_nudge` (timed, auto-stop), `camera_stop`, `get_camera_state`, `list_camera_roles` |
| EasyWorship | `easyworship_select_item(label)`, `easyworship_goto_slide(n)`, `easyworship_slide_action`, `get_easyworship_status`, `list_easyworship_items` |
| Yamaha MGX16 | `get_mixer_channel_activity(channel)` reports fresh signal-meter activity only, not audio content; `get_mixer_status`; software-DSP controls: `mixer_set_hpf`, `mixer_eq`, `mixer_compressor`, `mixer_trim`, `mixer_kill_feedback`, `mixer_set_feedback_guard`, `mixer_set_mix_keeper`, `mixer_analyze_and_advise`, `mixer_command`, `mixer_reset_dsp` |
| Service director | `director_start/stop/next_cue/goto_cue`, `get_director_status` |
| Memory / roster | `search_past_services`, `list_past_services`, `get_service_summary`, `who_preached`, `who_had_role`, `list_roster` |

ATEM input IDs select switcher sources; they are distinct from PTZ camera and
preset IDs. The MGX16 tools cannot change the desk's physical gain, preamps, or
faders. `mixer_trim` changes software-DSP trim in the USB return path and
requires the DSP takeover to be engaged.

High-risk actions — start/stop/restart streaming, reconnecting the ATEM bridge, start/stop recording, ATEM mic mute,
overwriting a PTZ preset, engaging the mixer DSP takeover — only register a
pending confirmation (`request_*` tools); nothing executes until the operator
clicks Confirm in the UI.

## Quick Start

### Prerequisites

- Windows 11 Pro
- Python 3.11+
- Node.js 18+ (npm)
- PostgreSQL 14+
- Ollama running separately with the configured model tag installed (for AI features)
- Visual Studio 2022 Build Tools with the Windows SDK (provides the C++ compiler and `midl.exe` for the bridge)
- CMake 3.20+
- Blackmagic ATEM Switcher software installed (provides the COM runtime; the SDK interface definition is vendored in `atem-bridge/`)

### Setup

1. Clone the repository:
   ```bash
   git clone <repo>
   cd church-production-director
   ```

2. Copy and configure environment:
   ```bash
   cp .env.example .env
   # Edit .env with your ATEM IP, database credentials, etc.
   ```

3. Run setup script:
   ```powershell
   .\scripts\setup-windows.ps1
   ```

4. Start all services:
   ```powershell
   .\scripts\start-all.ps1
   ```

5. Open http://localhost:5173 for the production control panel

### Ollama inference on the EasyWorship PC

The assistant, cue classifier, order-of-service parser, AI Service Director and
optional semantic vision call Ollama's REST API (via `ChatOllama`) running Qwen on
the EasyWorship PC. Configure the following in your private environment, using
[.env.example](.env.example) as a reference (do not overwrite existing secrets):

```dotenv
OLLAMA_BASE_URL=            # empty => auto-discover Ollama on the EasyWorship PC (DHCP-safe)
OLLAMA_MODEL=qwen3.8:latest
OLLAMA_FAST_MODEL=qwen3.8:latest
OLLAMA_VISION_MODEL=qwen3.8:latest
OLLAMA_NUM_CTX=16384
OLLAMA_KEEP_ALIVE=10m
OLLAMA_REASONING=false
LLM_TIMEOUT_SECONDS=480
LLM_MAX_TOKENS=1024
LLM_TEMPERATURE=0.0
```

`qwen3.8:latest` is the **exact locally installed tag** verified through Ollama's
`/api/tags`; local metadata reports 27.3B, family `qwen35`, and completion, tools,
thinking and vision capabilities. This is not `qwen3:8b` and is **not a claim of
official registry availability**. Other machines need a matching provisioned tag
or explicit model overrides with the required capabilities. Setup/start scripts
do not install Ollama, start its server, or download models. On the EasyWorship
PC, set the Windows environment variable `OLLAMA_HOST=0.0.0.0:11434`, restart
Ollama, and allow inbound TCP 11434 **only from the local subnet** (Ollama has
no authentication). Run `ollama list` there to confirm the exact tag. With
`OLLAMA_BASE_URL` empty the backend finds the EasyWorship PC's Ollama by itself
after DHCP address changes (see `OLLAMA_DISCOVERY_*` in
[backend setup](docs/backend-setup.md#ollama-inference-check)).

`GET /health/ollama` replaces `/health/anthropic`: it checks model metadata and
performs bounded inference. Once API keys are configured, a caller without a
key gets the verdict only (no server address or model tag) and at most one
model call in 30 s. Normal `GET /health` remains lightweight and does not
invoke the model. For a manual, hardware-free check, run
[backend/scripts/test_ollama.py](backend/scripts/test_ollama.py) from the backend
directory with its Python environment. Allow up to `LLM_TIMEOUT_SECONDS` for cold
loading/inference. The assistant UI allows 510 seconds for chat by default;
deployments with longer backend budgets must align browser and proxy timeouts.

Director, fast-classifier and vision clients request JSON; the assistant uses
normal tool-calling mode, not JSON-only output. Policy and confirmation gates
remain authoritative. RAG embeddings are **not migrated**: Voyage remains an
optional independent paid embedding provider, and Nomic/hashed fallback settings
are unchanged (the current local deployment uses hashed embeddings). The separate
`mgx-ai-mixer` companion's Claude advisor is also not migrated by this application.
Voice playback remains disabled by default; this migration enables no voices.

### Building the native ATEM bridge

The easiest way to build or rebuild the bridge, on any Windows 11 PC, is the
rebuild script. It finds Visual Studio, checks the ATEM Switchers software
version, stops the running bridge, builds it, restarts it and verifies its
endpoints:

```powershell
.\scripts\rebuild-atem-bridge.ps1                    # rebuild, restart, verify
.\scripts\rebuild-atem-bridge.ps1 -Clean -InstallPrereqs   # new PC: install tools, build from scratch
```

Or double-click `scripts\rebuild-atem-bridge.cmd`. To build by hand, use a
Visual Studio Developer Command Prompt
(so `midl.exe` is on `PATH`). Dependencies (`cpp-httplib`, `nlohmann/json`) are
fetched automatically by CMake, and the Blackmagic SDK interface is compiled
from the vendored `BMDSwitcherAPI.idl` — no separate SDK download is required.

```bash
cmake -S atem-bridge -B atem-bridge/build
cmake --build atem-bridge/build --config Release
.\atem-bridge\build\bin\Release\atem-bridge.exe   # listens on http://127.0.0.1:8090
```

See [atem-bridge/README.md](atem-bridge/README.md) for endpoints, environment
variables, and troubleshooting. Rebuild the bridge after upgrading (run the
rebuild script): livestream
health monitoring needs its `GET /stream/diagnostics` endpoint, and the System
Status panel reports "rebuild atem-bridge" until it is present.

## Documentation

- [Architecture](docs/architecture.md) — System design and data flow
- [Current Architecture (pre-AI-Director)](docs/current-architecture.md) — System snapshot before the AI Service Director layer
- [ATEM Integration](docs/atem.md) — ATEM bridge and control
- [Livestream health](docs/livestream-health.md) — Stream stall/cache alerts, likely-cause diagnosis, pre-service stream check
- [Camera Control](docs/cameras.md) — PTZOptics VISCA/HTTP-CGI driver, joystick, calibration
- [Service Director](docs/director.md) — Cue sheet, scheduler, AI advances, mixer wiring
- [AI Service Director](docs/ai-director.md) — Audio VAD, Ollama decisions, action engine, modes, replay, inference reliability and the latency benchmark
- [Memory database](docs/memory-database.md) — pgvector on the server, backup and restore check, migration, what works without it
- [Installing at a church (Windows)](docs/install-windows.md) — Hardware checklist, setup script, secrets, first run, health checks
- [Operator runbook](docs/operations-runbook.md) — Reading the status panel, the read-only pre-service check, what to do when a part fails, rehearsing on mocks
- [Operations readiness](docs/operations-readiness.md) — Capabilities, required and optional components, `COMPONENT_HEALTH` events, `GET /system/preflight`
- [Deployment and rollback](docs/deployment-rollback.md) — Rollout steps, rollback, network migration and credential rotation as operator tasks, on-site acceptance tracker
- [Rig profile](docs/rig-profile.md) — `rig.yaml`: cameras, ATEM inputs, mixer channels, role shots, cue overrides, heading synonyms
- [Backend setup](docs/backend-setup.md) — Development guide, authentication, environment variables, database migrations
- [ATEM bridge](atem-bridge/README.md) — Building and running the native bridge
- [Changelog](CHANGELOG.md) — Release notes

## Development Order

The system is built in phases to ensure stability and testability:

1. Repository and environment
2. Mock ATEM (allows frontend/backend dev without hardware)
3. FastAPI backend
4. React control panel
5. WebSocket state management
6. Native Blackmagic ATEM bridge
7. Real ATEM integration
8. Policy engine
9. PostgreSQL persistence
10. LangGraph tools
11. LLM integration (now local Ollama)
12. Camera abstraction
13. PTZ driver integration
14. Production event system
15. Production memory
16. AI Director
17. Vision/event detection and policy-validated camera recommendations

## Project Structure

```
backend/           Python FastAPI application
  app/
    api/           REST endpoints (incl. director, cameras, websocket)
    atem/          ATEM control service
    agents/        Ollama LLM clients, director AI decisions, chat assistant + tools
    ai/            AI Service Director (Ollama reasoning -> DirectorDecision)
    audio/         Yamaha channel VAD, audio observer, Whisper service
    domain/        ServiceState, ServiceContext, ServicePlan
    cameras/       PTZOptics driver (VISCA + HTTP-CGI) and service
    director/      Scripted service engine, cue sheet, scheduler, action engine
    easyworship/   EasyWorship control: native remote protocol (primary), keystroke fallbacks
    mixer/         Yamaha MGX16 meter/analysis listener + software-DSP control (mgx-ai-mixer)
    policy/        Permission engine
    database/      PostgreSQL models
    memory/        Production memory
    services/      Event bus, audit, health
  easyworship_agent/  Standalone Windows keystroke agent (fallback when the remote protocol is unavailable)
  scripts/         CLI utilities (incl. replay_service.py for AI Director replay)
  tests/           Unit and integration tests

atem-bridge/       C++ native ATEM bridge (Windows) — implemented
  src/             Source code (controller, callbacks, HTTP server, entry point)
  include/         Headers + vendored Blackmagic SDK IDL
  tests/           Tests

frontend/          React/TypeScript production panel
  src/
    api/           API client (ATEM, cameras, director, EasyWorship)
    components/    React components (CueSheet, CameraJoystick, SlidesPanel, ...)
    hooks/         Custom hooks (useDirector, useCameraJoystick, ...)
    styles/        Styling

docs/              Architecture and deployment docs

scripts/           PowerShell setup and startup scripts

tests/
  integration/     End-to-end tests
```

## Operating Modes

The AI Service Director mode is set via `AI_DIRECTOR_MODE` or `POST /director/ai/mode`.

### Manual (`manual`)
- Human controls all production decisions
- AI observes but cannot execute
- Full ATEM functionality available

### Assisted (`assisted`, default)
- AI recommends camera and transition changes
- Human approves each action
- Useful for training and verification

### AI-directed (`ai_directed`)
- AI can execute permitted actions automatically
- Policy engine enforces restrictions
- Human can pause or take manual control at any time

## Safety & Security

✅ LLM never has direct ATEM/hardware access
✅ All AI actions validated by policy engine
✅ Complete audit trail of every production action
✅ Manual control works without AI services
✅ No secrets in source code; per-install secrets generated at setup
✅ Rate limiting and action cooldowns on AI
✅ Input validation on all endpoints
✅ Localhost-only ATEM bridge (no Internet exposure)
✅ API-key authentication on every control route and WebSocket

### Authentication

Every control-plane route and WebSocket requires an API key
([backend/app/security/auth.py](backend/app/security/auth.py)); only `/`,
`/health*`, `/docs`, `/redoc`, `/openapi.json` and the SPA assets are public.
Set `API_KEY` (operator) and `API_ADMIN_KEY` (admin) in `.env` —
`scripts/setup-windows.ps1` generates them on a fresh install, or run
`python -c "import secrets; print(secrets.token_urlsafe(32))"`. Send the key as
`X-API-Key: <key>` or `Authorization: Bearer <key>`; WebSockets pass it as
`?token=<key>`. The operator key runs the service (cues, cameras, slides,
approving AI suggestions); only the admin key may change the AI Director mode.
The backend binds to `127.0.0.1` by default; set `API_HOST=0.0.0.0` to serve the
LAN, and it then refuses to serve (503) until keys exist. With no keys on
loopback it runs in dev mode and logs a warning once.
`API_ALLOW_UNAUTHENTICATED_READS=true` lets wall displays read status without a
key. The web UI stores the key in the browser and prompts for it on the first 401.

The backend also refuses non-mock startup while any secret is a placeholder
(`POSTGRES_PASSWORD`, `SECRET_KEY`, a PTZOptics factory camera password, missing
API keys off loopback) — see `SECURITY_STRICT_STARTUP`. The EasyWorship
keystroke agent is guarded by its own shared secret: set `EW_AGENT_TOKEN` on the
EasyWorship PC and the same value as `EASYWORSHIP_AGENT_TOKEN` here; without a
token the agent only accepts loopback or `EW_AGENT_ALLOWED_IPS` clients.



## Support

For issues, questions, or contributions, please open a GitHub issue or discussion.

---

**Version 1.1** — Production-ready church worship automation system
** Copyright 2026 - Bruce Wilkins AI Systems
