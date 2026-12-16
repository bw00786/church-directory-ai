# Changelog

All notable changes to the Church Production Director. Versions follow
[semver](https://semver.org); the single source is `backend/app/version.py`
(`make version` checks `pyproject.toml` and `package.json` agree). Tag a release
with `git tag vX.Y.Z && git push --tags` to run the release workflow.

## Unreleased

### Livestream health monitoring

Follows a December 2026 Sunday on which the ATEM showed ON AIR with its stream
timer stuck at 00:00:00 and its cache at 100%, and nothing alerted.
See [docs/livestream-health.md](docs/livestream-health.md).

- **ATEM bridge:** new read-only `GET /stream/diagnostics` (SDK
  `IBMDSwitcherStreamRTMP`): state/error, cache (0-1), encoding bitrate,
  duration and timecode, service, ingest host, whether a stream key is set
  (never the key), and recent status transitions. `/status.capabilities`
  gains `stream_telemetry`. Frequent cache, bitrate and timer callbacks no
  longer count as switcher state changes. **Rebuild the bridge.**
- **Rules:** a deterministic monitor (`app/diagnostics`) raises
  `LIVESTREAM_WARNING` / `LIVESTREAM_CRITICAL` when the cache fills, the
  on-air timer stops advancing, the stream is stuck connecting, the SDK
  reports an error, or telemetry is lost. `LIVESTREAM_RECOVERED` clears them.
  Thresholds are `STREAM_*` settings.
- **Diagnosis:** on a critical finding the PC probes the router, DNS, the
  streaming server and the ATEM, and names a likely cause
  (e.g. `ATEM_OUTBOUND_FAILURE`, `STREAM_KEY_MISSING`, `UPLOAD_BACKPRESSURE`).
- **Operator:** headset alerts; a **Livestream** row in `/health/ready`; a
  *Pre-service stream check* button (`POST /atem/stream/preflight`); assistant
  tools `get_livestream_health` and `run_stream_preflight`; incident history at
  `GET /atem/stream/incidents`.
- **Rehearsal:** `POST /atem/stream/simulate-fault` (mock ATEM only) replays
  the failure.
- **New settings:** `STREAM_HEALTH_ENABLED`, `NETWORK_GATEWAY_IP` (set it to
  the church router) and the optional `STREAM_*` thresholds.

### ATEM bridge rebuild script

- `scripts/rebuild-atem-bridge.ps1` (and a double-click
  `rebuild-atem-bridge.cmd`) builds or rebuilds the bridge on any Windows 11
  PC. It finds Visual Studio and loads its developer environment, checks
  CMake, Git and the ATEM Switchers version, and stops the running bridge
  (asking first if on air). It then builds Release, restarts the bridge and
  verifies `/health`, `/stream/diagnostics` and the ATEM connection.
  `-InstallPrereqs` installs missing tools with winget; `-Clean` rebuilds from
  scratch; a transcript goes to `logs/`.
- CI now builds the bridge on a hosted Windows runner with that script, parses
  every PowerShell script, and smoke-tests the bridge's HTTP API.
- Fixed the release workflow's bridge artifact path
  (`build/bin/Release/atem-bridge.exe`).

### Livestream alerts in the operator UI

- A red banner pinned to the top of the page for critical stream faults. It can
  be acknowledged but stays until the stream recovers. Amber toasts for
  warnings, a green toast on recovery, a tab-title prefix, and opt-in desktop
  notifications when the tab is hidden. No sounds.
- A **Livestream** panel under the ATEM panel: state, timer, bitrate, cache
  meter with time-to-full, stream key warning, rules and likely cause,
  **Troubleshoot ATEM** dialog, and mock-only fault rehearsal buttons.
- New predictive rule ATEM-008: the cache is rising and projected to fill
  within 120 s (`STREAM_CACHE_ETA_MIN`, `STREAM_CACHE_ETA_WARN_SECONDS`). The
  report gains `cache_trend` (rate and `seconds_to_full`) and `level_since`.

### ATEM troubleshooting tools for the assistant

- `troubleshoot_atem` (also `GET /atem/troubleshoot`) checks each layer: bridge
  process, switcher session and last connect error, ATEM ping, stream
  telemetry, stream health and key, router/DNS/streaming server. It returns
  ordered next steps from fixed rules.
- Read-only `get_stream_incidents` and `check_network_path`;
  `get_livestream_health` now includes recent stream status changes.
- Confirmation-gated fixes: `request_atem_reconnect` (optionally rediscovers
  the ATEM's IP) and `request_restart_stream` (stop, wait for idle, start).
- `AtemService.last_connect_error` keeps the bridge's connect failure reason.
- The system prompt adds a troubleshooting playbook: tool order, what only the
  operator can do, and never handling stream keys.

## 1.1.0 — 2026-10-30

A product-hardening release: the first version intended to be installed at a
second church. Upgrading from 1.0: run `scripts/setup-windows.ps1` (or
`python scripts/generate_secrets.py .env`) to add the new secrets, then review
the **Required settings** below. Schema migrations run at startup.

### Required settings (new)

- `API_KEY`, `API_ADMIN_KEY` — control-plane authentication. The backend binds
  to `127.0.0.1` by default; set `API_HOST=0.0.0.0` to serve the LAN.
- Real `POSTGRES_PASSWORD`, `SECRET_KEY` and a non-factory camera password:
  placeholders now refuse non-mock startup (`SECURITY_STRICT_STARTUP`).
- `EASYWORSHIP_AGENT_TOKEN` / `EW_AGENT_TOKEN` if you use the keystroke agent.

### Security
- API-key middleware with operator/admin roles on every route and WebSocket;
  public paths limited to health, docs and the UI bundle.
- Per-install secrets generated by setup; startup placeholder check; agent
  shared secret and IP allow-list; unknown `.env` keys reported at startup.

### Directing quality
- **Off-air PTZ staging.** Cues move the camera on preview and take it after
  settle; `transition` (cut/auto) and `cover_with` per cue. One role→preset
  table for the cue sheet, the AI and `move_to_role` (pastor preset 3).
- **Context sync.** The AI's context is kept current from ATEM, EasyWorship,
  VAD and cue-engine events (program, preview, who is speaking, plan cursor,
  time since last cut). Phase changes proposed by the LLM must clear a
  confidence gate and agree with a hard signal; the cue engine's state wins.
- **Pacing.** Hold, cooldown and consecutive-switch limits now apply to the AI
  path; cuts are held mid-sentence (speech boundary) and retried.
- **One proposal queue** with ids, TTL, supersede, source priority and
  effect-level dedupe against cue-engine actions; approve/reject by id with
  countdowns in the panel.
- **Prompt.** Delimited sections (timing, speakers, plan cursor, on air,
  vision, transcript with confidence, house rules, memory), shot grammar and
  worked examples, per-action confidence, structured JSON output. Director runs
  on the fast model with a 3 s deadline and backs off on Ollama outages.
- **Structured memory** with filtered retrieval and a deterministic house-style
  summary; adaptive confidence persisted per (category, state) from explicit
  operator feedback only.

### Learning and operator experience
- **Operator shot learning.** ATEM cuts and preset recalls the app did not
  command are recorded per (service part, speaker) with hold, transition and
  what was heard; they become the preferred role shot, raise the AI's minimum
  hold toward the operator's own pacing, and feed house-style bullets in the
  prompt. `GET /api/learning/*`.
- **Per-church rig profile** (`rig.yaml`): cameras and ATEM inputs, mixer
  channels per role, role shots, cue overrides/additions, order-of-service
  heading synonyms; `GET/PUT /api/rig`; one joystick panel per camera.
- **Setup wizard** on first run: discovery (ATEM, EasyWorship, Ollama),
  connectivity tests, audio device picker, writes allow-listed keys to `.env`.
- **Pause/Resume** the AI (operator key), **Rehearsal mode** replaying a
  recording through a private AI runtime with no hardware access, and a
  **Service review** page aggregating decisions, proposals, holds and cuts.

### Perception reliability
- Slide verification is tri-state; OCR outages never halt automation.
- Mixer meters expire when stale; disconnects read as silence.
- OCR, detection, diarization and Whisper run on dedicated thread pools; frame
  grab threads deliver fresh frames; detections cached per camera per tick;
  the legacy VisionManager never runs on test patterns.
- VISCA liveness, backoff reconnect, UDP sequence matching, ACK vs completion
  timeouts; ATEM `PROGRAM_CHANGED`/`PREVIEW_CHANGED` events, polled AUTO
  transitions, graceful mic-mute, real input ids in the mock, bridge tally.
- Audio: anti-aliased polyphase resampler with hardware timestamps, one Silero
  instance per channel (offline weights), Whisper confidence and 6 s flush,
  cross-channel bleed suppression, `is_singing` on transcripts.

### Operations
- `GET /health/ready` aggregates component health; UI status checklist and
  live readiness chip; ATEM **Undo** last cut; React error boundary; no demo
  data in the timeline.
- Canonical `/api/v1/...` paths (legacy prefixes still served); built UI served
  at `/app`; startup schema migration and `python -m app.database.cli migrate`.
- CI (backend, frontend, EasyWorship agent) and tag-driven release workflow;
  POSIX Makefile; ESLint; lean dependency core with `vision`, `audio`,
  `embeddings`, `voice` extras; `docs/install-windows.md`.

## 1.0.0

Initial single-church deployment: cue-sheet director, AI service director with
operating modes, line-by-line slide follower with operator slide-advance
learning, EasyWorship remote protocol, PTZOptics control, MGX16 USB audio,
voice attention, production memory.
