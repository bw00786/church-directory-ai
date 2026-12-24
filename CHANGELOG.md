# Changelog

All notable changes to the Church Production Director. Versions follow
[semver](https://semver.org); the single source is `backend/app/version.py`
(`make version` checks `pyproject.toml` and `package.json` agree). Tag a release
with `git tag vX.Y.Z && git push --tags` to run the release workflow.

## Unreleased

### Operations readiness (work order WO-CD-2026-12-22, part 4)

The system now says what the room can do, not only which parts answer, and a
failed input no longer leads to an action. See
[docs/operations-readiness.md](docs/operations-readiness.md) for the design,
tests, migration notes, risk and rollback;
[docs/operations-runbook.md](docs/operations-runbook.md) for the operator; and
[docs/deployment-rollback.md](docs/deployment-rollback.md) for rollout,
rollback and the on-site tests still pending.

- **Capabilities.** `GET /health/ready` adds `capabilities` (manual control,
  vision-based framing, audio-driven cues, presentation, stream telemetry,
  memory, advisory AI), each `available`, `degraded`, `unavailable`,
  `disabled` or `mock`; `blocking` (why it is not ready); and `mock` (the
  components answering from a mock). Existing keys are unchanged.
- **Required and optional components.** `readiness.required` in the rig
  profile (or `READINESS_REQUIRED_COMPONENTS`) names what this room needs. A
  required component that is down, switched off or a mock is `not_ready`;
  the rest are optional. With no list the verdict is computed as before.
- **Health events.** One `COMPONENT_HEALTH` event when a component starts
  failing, one when the failure has lasted, one when it recovers, sharing a
  correlation id, with retry count, next retry and time since it last worked;
  at a bounded rate, and a flapping component is one failure. Also in the
  log and at `GET /system/health/events`.
- **Pre-service check.** `GET /system/preflight` and
  `scripts/preflight.ps1`: route to each camera, a fresh frame, PTZ, switcher
  session, mixer, audio device, EasyWorship, database and migration, model
  and latency, livestream, configuration, CPU and memory. Read-only: it
  moves, cuts, starts and changes nothing, and says so, with a list of what
  it sent. A mock is a warning, never a pass; it cannot pass while the system
  is `not_ready`; a camera that answers only over HTTP, and an EasyWorship
  driver that cannot read back, are warnings. The operator panel's check row
  now runs it.
- **Operator panel.** "What the room can do", the reason it is not ready, a
  line naming the mocks, and "(optional)" on components the rig does not need.
- **Fixed: a failed equipment call aborted the AI cycle.** It is now a failed
  action (`AI_ACTION_FAILED`, `failed: true`), not counted for pacing, and the
  cycle goes on; approving such an action answers `executed: false` with the
  reason, the panel shows "Not carried out", and the review lists it as
  failed, not rejected.
- **Changed: cameras configured as `driver: mock` read `mock`** in
  `GET /health/ready`, where they read `down`.
- **Fixed: a camera with no usable frame was described to the model as an
  empty stage.** It is described as unknown, with an instruction not to act
  on it.
- **Fixed: `set_program` and `set_preview` could send a command in the call
  that found the switcher session gone.** They stop before sending.
- **Fixed: the health probe's warning logged the failing probe's error
  text.** It logs the error type.
- New settings `READINESS_REQUIRED_COMPONENTS`,
  `HEALTH_WATCH_INTERVAL_SECONDS`, `HEALTH_SUSTAINED_SECONDS`,
  `HEALTH_REMINDER_SECONDS`. Nothing needs to change in `.env` to keep the
  current behaviour.
- Not done by this change, and tracked as pending: every on-site test, the
  camera and joystick network migration, and credential rotation.

### Memory database and AI director inference (work order WO-CD-2026-12-22, part 3)

The memory database and the AI director's model each now say what state
they are in, and the director stops repeating work that cannot succeed. See
[docs/memory-database.md](docs/memory-database.md) and
[docs/ai-director.md](docs/ai-director.md#inference-reliability-wo-ai) for the
design, migration notes, risk and rollback, and the on-site checklists.

- **Migration in two parts.** The relational part (tables, `embedding_space`,
  `metadata`) no longer depends on pgvector; the vector part checks the
  server first and, if it cannot run, stops with the reason
  (`pgvector_not_installed`, `pgvector_no_privilege`, `pgvector_too_old`)
  without running failing SQL. `python -m app.database.cli migrate` exits 0,
  3 (blocked) or 1; new read-only `python -m app.database.cli status`.
- **Memory capability.** `unavailable`, `reachable`, `migration_blocked`,
  `ready`. Retrieval and writes are gated on it, so a server without
  pgvector costs a director cycle nothing; the state is re-read with
  backoff, and one `MEMORY_DEGRADED` / `MEMORY_RESTORED` event marks each
  change. A write that was not stored is counted and reported as not stored
  (`POST /api/memory/observations` answers 503); nothing is queued.
  `GET /api/memory/status` and a `memory` row in `GET /health/ready` report it.
- **Embedder warm-up.** The text embedder loads at startup off the event
  loop; director retrieval never starts that load; a failed load is not
  retried for five minutes. Database connects and similarity searches have
  time limits.
- **Director model check and warm-up.** The configured tag is checked
  against `/api/tags` and `/api/show` and loaded before the first cycle with
  its own time limit. A missing tag is reported and never called. The
  effective configuration (model and its source, context, reserve, deadline)
  is logged once and shown in `GET /director/ai/status`.
- **Prompt budget.** Effective context less the system prompt and a reply
  reserve, with a token estimate corrected by the model's own counts (two
  agreeing replies, never looser than the starting ratio).
  Memory and transcript are trimmed before house rules. **A prompt that
  still does not fit is no longer sent**; the cycle returns "continue" and
  says why.
- **Bounded cycle.** One decision in flight; memory retrieval limited to
  `AI_DIRECTOR_RETRIEVAL_TIMEOUT_SECONDS`; every stage timed, with the
  model's load, prompt-evaluation and generation times and tokens per
  second; a reply cut off at the output limit is invalid; rolling p50/p95.
- **Too old to act on.** A decision is dropped when the program output
  changed while it was being made. In `ai_directed` mode the model's actions
  wait for approval when the decision, or the model's recent p95, is slower
  than `AI_DIRECTOR_AUTONOMOUS_MAX_LATENCY_SECONDS` (5 s; 0 switches it off).
  A proposal's time-to-live counts from when its context was read.
- **Waiting proposals.** A cut waiting out its minimum hold is dropped when
  the program output changes, the director is paused or the mode leaves
  `ai_directed`. A decision made in time replaces the proposal a slow one
  left waiting. A proposal being executed is claimed, so an overlapping
  cycle or approval cannot execute it twice.
- **`GET /health/ollama` without a key.** Once API keys are configured, a
  caller without a valid key gets `ok`, `provider`, `capabilities`, `reply`
  and `error` only (no address, discovery state or model tag), and the model
  runs at most once in 30 s for such callers. With a key, or with no keys
  on a loopback host, the answer is unchanged.
- **Memory errors are sorted.** Schema errors block, connection errors mean
  unavailable, a statement the server failed pauses that kind of work with
  its own backoff, and the caller's own bad data closes nothing.
  `POST /api/memory/observations` limits `category`, `text` and `source`
  (50, 20000, 100 characters).
- **Benchmark.** `backend/scripts/benchmark_director.py`: decide-only, 30
  trials, p50/p95 per stage, token throughput, model memory, CPU and RAM.
- New settings: `POSTGRES_CONNECT_TIMEOUT_SECONDS`, `MEMORY_SEARCH_TIMEOUT_MS`,
  `EMBEDDING_WARMUP_ON_STARTUP`, `EMBEDDING_WARMUP_TIMEOUT_SECONDS`,
  `AI_DIRECTOR_WARMUP_ON_STARTUP`, `AI_DIRECTOR_WARMUP_TIMEOUT_SECONDS`,
  `AI_DIRECTOR_RETRIEVAL_TIMEOUT_SECONDS`,
  `AI_DIRECTOR_AUTONOMOUS_MAX_LATENCY_SECONDS`.

### Transport recovery and diagnostics (work order WO-CD-2026-12-22, part 2)

The control links to the camera, the switcher, the mixer and EasyWorship now
tell "reachable" from "working", and "failed" from "sent but not confirmed".
See [docs/transport-recovery.md](docs/transport-recovery.md) for the design,
the migration notes, risk and rollback, and the on-site checklist.

- **PTZ / VISCA.** A link is `ready` only after the camera answers a
  read-only position inquiry; connecting no longer sends a stop. Replies are
  matched to their command, and stale or malformed ones are discarded and
  counted. Commands report `completed`, `accepted`, `uncertain`, `refused`,
  `no_ack` or `not_sent`; a command the camera acknowledged is never repeated
  over HTTP-CGI. Stop preempts a waiting command and is sent on both paths if
  unconfirmed; the joystick dead-man stays armed until a stop is confirmed.
  **A rejected Digest login is no longer retried as Basic.**
- **ATEM.** The bridge answering is not the switcher being connected:
  `connected`, `hardware_disconnected`, `bridge_unreachable`, `mock`. A 200
  from `/connect` is checked against `/status`. After the session is lost no
  remembered program, preview or tally is served as current
  (`GET /atem/status` answers 503 with the reason). The resolver uses an
  exact MAC when configured, a lone maker's-prefix match at low confidence,
  and chooses nothing when several devices match. The simulated switcher is
  labelled `MOCK` in the API and the panel. New `GET /atem/session`.
- **Mixer and USB audio.** A channel with no fresh meter or PCM is
  `unknown`, not silent: it cannot end a song, advance a cue or end the
  service, and AI cuts are held while the on-air role has no audio. The meter
  feed reconnects with a 2-30 s jittered backoff and one alert per outage. The
  USB device is matched by name and host API and must carry the mapped
  channels; the default microphone is never opened in its place; a stalled
  stream is reopened, and the audio device list is re-read only when the
  desk is not listed and no other audio stream would be closed by it.
- **EasyWorship.** A pinned host is never replaced by another machine; mDNS
  fills in only what was left unpinned, and can refresh a pinned port only
  from the pinned machine's own advertisement. A server with the configured
  name advertised elsewhere is reported, not followed. Several advertised
  servers with nothing to choose between them: none is used. Pairing requests
  back off, across reconnects too, and are not sent on each dropped command.
  The link uses TCP keepalive. Commands report
  `confirmed`, `sent`, `not_sent`, `uncertain`, `suppressed` or `failed`;
  nothing is sent late after a reconnect; an unconfirmed next/previous is not
  sent again until EasyWorship reports its position. REST: 503 not sent, 409
  held, 502 otherwise. The wizard's Discover saves host, port and server name.
- **Readiness.** New down-state wording for `atem`, `easyworship` and
  `mixer`. The public `/health/ready` no longer includes each camera's
  address, the database host, the Ollama URL, or the text of a failing
  probe's exception.
- **New settings:** `CAMERA_1_VISCA_FRAMING`, `CAMERA_1_HTTP_AUTH`,
  `MGX_USB_HOST_API`, `EASYWORSHIP_REPEAT_GUARD_SECONDS`. New rig camera
  field: `visca_framing`.
- **Check before deploying:** a camera that only accepts Basic needs
  `CAMERA_1_HTTP_AUTH=basic`; speaker-identity capture needs
  `AUDIO_CAPTURE_DEVICE`; two Blackmagic devices on the ATEM subnets need
  `ATEM_RESOLVE_MAC`; two EasyWorship servers need
  `EASYWORSHIP_REMOTE_SERVER_NAME`.
- **Not yet verified on hardware:** every on-site check in the checklist is
  pending with the AV operator.

### Camera vision capture (work order WO-CD-2026-12-22, part 1)

Follows the December 22 diagnostics, in which Camera 1 gave the vision layer
no usable frame (92 snapshot requests answered 401, then an empty image) and
the program and slides captures were opened with comment text as the device
name. See [docs/vision-capture.md](docs/vision-capture.md), which also holds
the on-site acceptance checklist.

- **RTSP camera source.** `CAMERA_<n>_RTSP_URL` (now read from `.env`, not
  only the process environment) or `cameras[].rtsp_url` feeds the named
  `camera_<id>` input that perception and PTZ verification use. New per-camera
  source mode: `cameras[].vision_source` / `VISION_CAMERA_SOURCE` =
  `auto` | `rtsp` | `snapshot` | `disabled`. No automatic fallback from RTSP to
  snapshot.
- **One owner per stream.** A supervised worker per camera stream drains it at
  the camera's rate, publishes the newest frame, and reconnects with a 2-30 s
  backoff. The legacy `VisionManager` reads the same owner, and `main.py` now
  runs the same manager instance the API uses instead of a second one.
- **Real frame freshness.** A frame's age is counted from when the source
  produced it; a cached frame is never re-stamped. Frames older than
  `VISION_STALL_SECONDS` are not evidence for perception, PTZ verification,
  the semantic check or slide OCR. Observations carry `frame_sequence`,
  `frame_age` and `stale`.
- **Snapshot source.** HTTP Digest (was Basic), no redirects, responses
  classified (`auth_failed`, `empty_response`, `invalid_mime`,
  `invalid_image`, ...), a cooldown after rejected credentials, and the
  camera's HTTP port honoured in the default URL.
- **Readiness.** Inputs report `connecting` / `ready` / `degraded` /
  `reconnecting` / `stale` / `auth_failed` / `empty_response` / `failed` /
  `disabled`; an input that never delivers now alerts after a startup grace.
  New `vision` row in `/health/ready` and in the operator's system status.
- **Configuration.** Blank or comment-only `VISION_PROGRAM_DEVICE`,
  `VISION_FRAME_DIR`, `SLIDE_VERIFY_DEVICE` and `MGX_USB_DEVICE_INDEX` mean
  "not configured". `.env.example` no longer has comments after empty values
  (13 keys loaded the comment as the value, `API_KEY` among them), and startup
  refuses a secret whose value is a comment. **Check an existing `.env` for
  those keys.** Vision rates and timeouts must be positive.
- **Security.** Credentials in camera URLs are masked in logs, status, thread
  names, errors and `GET /api/rig`, whether they sit in the userinfo, the
  query string or the path. A login written into `snapshot_url` is sent with
  the camera's auth scheme and never in the URL. `rtsp_url` /
  `CAMERA_<n>_RTSP_URL` must be `rtsp://` or `rtsps://` and `snapshot_url`
  `http://` or `https://`; nothing else reaches the decoder. A `"${VAR}"`
  credential that is not set marks the input `failed` instead of becoming an
  empty password. Snapshot responses are capped at 16 MiB and 64 megapixels.
  The HTTP client's per-request log line (which prints the URL) is off.
  Validation messages no longer repeat a rejected password or URL.
  `/health/ready` shows each input's condition but not its address.
- **New settings:** `VISION_CAMERA_SOURCE`, `VISION_STARTUP_GRACE_SECONDS`,
  `VISION_RTSP_TIMEOUT_MS`, `VISION_RING_MAX_MB`. New rig camera fields:
  `vision_source`, `rtsp_username`, `rtsp_password`, `snapshot_auth`.
- **Behaviour to know:** capture devices that fail to open are logged once
  with a backoff instead of every second; the diagnostic frame ring is capped
  at 64 MiB per input; an unreachable RTSP camera no longer stops startup.
- **Not yet verified on hardware:** the 30-minute soak, cable-pull recovery
  and load measurements are pending with the AV operator.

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
