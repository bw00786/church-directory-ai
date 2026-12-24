# Operations readiness: capabilities, health events and the pre-service check

Work order WO-CD-2026-12-22, part 4 (WO-OPS). The earlier parts made each
subsystem say truthfully whether it works: camera frames
([vision-capture.md](vision-capture.md)), the PTZ, switcher, mixer and
EasyWorship links ([transport-recovery.md](transport-recovery.md)), the memory
database ([memory-database.md](memory-database.md)) and the director's model
([ai-director.md](ai-director.md#inference-reliability-wo-ai)). This part puts
those answers together for the operator and closes four places where a failed
input could still lead to an action.

For the operator's view see [operations-runbook.md](operations-runbook.md).
For rollout, rollback and the on-site tests still to be done see
[deployment-rollback.md](deployment-rollback.md).

## What was missing

| Before | Now |
| --- | --- |
| `/health/ready` listed components; what the room could still do with one of them down was left to the reader | `capabilities`: manual control, vision-based framing, audio-driven cues, presentation, stream telemetry, production memory, advisory AI, each `available`, `degraded`, `unavailable`, `disabled` or `mock` |
| Every component counted the same; a rig with no livestream or no camera vision could not say so | the rig profile names the components this room needs; the rest are optional and cannot make the system `not_ready` |
| A mock answered `mock` in its row and the system still read `ready` | mocked components are listed on their own; a required component running as a mock, or switched off, is `not_ready` with the reason |
| Each subsystem announced trouble in its own event with its own fields | one `COMPONENT_HEALTH` event for first failure, sustained failure and recovery, with a correlation id, at a bounded rate |
| The only pre-service check covered the livestream path | `GET /system/preflight`: route to each camera, a fresh frame, PTZ, switcher session, mixer and audio device, EasyWorship, database and migration, model and latency, livestream, configuration, CPU and memory. Read-only |
| A switcher that failed mid-action aborted the whole AI cycle | the action is reported as failed and the cycle goes on |
| A camera with no usable frame was described to the model as an empty stage | it is described as unknown, with an instruction not to act on it |
| `set_program` / `set_preview` could send a command in the same call that found the session gone | they stop before sending |
| The health probe's warning logged the failing probe's error text | it logs the error type only |

## Capabilities

[`app/health/capabilities.py`](../backend/app/health/capabilities.py) works
each capability out from the component rows. `needs` are the components it
cannot work without; `uses` make it better but are not essential.

| Capability | Needs | Uses |
| --- | --- | --- |
| Manual control from the app | `atem` | `cameras` |
| Vision-based framing | `vision`, `cameras` | |
| Audio-driven cues | `mixer` | `audio` |
| Presentation (slides) | `easyworship` | `slide_verification` |
| Stream telemetry | `atem`, `livestream` | |
| Production memory | `database` | `memory` |
| Advisory AI | `ollama`, `ai_director` | |

| State | Meaning |
| --- | --- |
| `disabled` | something it needs is switched off in the configuration |
| `unavailable` | something it needs is down |
| `degraded` | it works, but something it needs or uses is degraded, down or not reporting |
| `mock` | it works against a mock, not the real equipment |
| `available` | everything it needs is really working |

`disabled` and `unavailable` are never the same word: one is a choice, the
other is a fault. A component that does not report at all counts as a problem,
not as a pass. Manual control does not depend on the AI: with Ollama down,
manual control stays `available`.

The manual control surfaces outside the app (the switcher's own panel, the
PTZ joystick, EasyWorship's own window, the mixing desk) do not depend on the
app at all and are not modelled here. They are the fallback in every case.

## Required and optional components

The rig profile says which components this room needs to start a service:

```yaml
readiness:
  required: [atem, cameras, easyworship, mixer]
```

Order of precedence: `readiness.required` in `rig.yaml`, then
`READINESS_REQUIRED_COMPONENTS` (comma-separated) in `.env`, then nothing.
Valid names are the component names of `/health/ready`: `database`, `memory`,
`atem`, `livestream`, `cameras`, `easyworship`, `mixer`, `audio`, `ollama`,
`ai_director`, `slide_verification`, `vision`, `voice`. An unknown name is
rejected when the profile is saved; an unknown name in `.env` is not checked
at startup and shows as `required, but not reporting`. The list is read on
every poll, so a profile change applies without a restart.

| | No list (the default) | With a list |
| --- | --- | --- |
| `not_ready` when | any component is `down` | a required component is `down`, `off`, `mock` or not reporting |
| `degraded` when | any component is `degraded` | any component, required or not, is `degraded` or `down` |
| Optional components | none | everything not listed; shown as "(optional)" in the panel |

With no list the verdict is what it was before this change. With a list a
required component must be the real thing: a mock switcher is not a switcher.
That is deliberate, and it means a development machine with a list in its
profile reads `not_ready` until the list is removed or the equipment is real.

`/health/ready` keeps `status`, `version`, `components` and `checks`, and adds:

```json
{
  "status": "not_ready",
  "components": {"atem": {"status": "down", "detail": "not connected", "required": true}, "...": {}},
  "capabilities": {"manual_control": {"label": "Manual control from the app", "state": "unavailable", "detail": "atem down", "needs": ["atem"], "uses": ["cameras"]}, "...": {}},
  "blocking": [{"component": "atem", "reason": "down"}],
  "mock": ["mixer"],
  "required": ["atem", "cameras", "easyworship", "mixer"]
}
```

`required` is `"all"` when no list is set. `/health/` is readable without a
key, so the new fields carry component names and fixed wording only, the same
rule as the rows.

## Health events

[`app/health/transitions.py`](../backend/app/health/transitions.py) is fed the
rows every readiness poll builds. It reads nothing itself. When nobody is
polling (no browser open), a background task polls every
`HEALTH_WATCH_INTERVAL_SECONDS` so failures are still recorded.

| Kind | When | How often |
| --- | --- | --- |
| `first_failure` | a component is first seen `degraded` or `down` (or stops reporting) | once per failure |
| `changed` | its status changes inside the same failure (`degraded` to `down`) | at most every 30 s |
| `sustained_failure` | it has been failing for `HEALTH_SUSTAINED_SECONDS` | once, then every `HEALTH_REMINDER_SECONDS` |
| `recovery` | it has been seen working twice in a row, over at least 10 s | once per failure |

A component that keeps flipping is one failure, with one correlation id, until
it has stayed working. Recovery needs time as well as readings because the
readiness endpoint feeds the watch and anyone may poll it: a fast poller
cannot turn one flapping link into a stream of events. `off` and `mock` are
not failures. A component that stops reporting, or reports no status, is a
failure (`unknown`), not a pass.

```json
{"event": "COMPONENT_HEALTH", "payload": {
  "component": "atem", "kind": "recovery", "status": "ok", "previous": "down",
  "detail": "connected", "correlation_id": "6c4fda258575",
  "failing_seconds": 120.0, "failed_observations": 2, "last_ok_seconds_ago": 0.0,
  "retries": 4, "next_retry_seconds": null, "required": true, "at": 1766500000.0}}
```

- `correlation_id` is the same on every event of one failure.
- `last_ok_seconds_ago` is the time since the component was last seen working.
- `retries` and `next_retry_seconds` are the component's own retry count and
  the seconds to its next attempt, read from the numbers the transport already
  keeps (switcher session, EasyWorship link, mixer feed, PTZ link, camera
  streams, memory gate, inference backoff). `null` where a component keeps
  none.
- The same fields go to the log as one `Component failing` or
  `Component recovered` line, and the last 200 events are kept in memory for
  `GET /system/health/events` (key required).

The existing events (`ATEM_DISCONNECTED`, `PERCEPTION_DEGRADED`,
`MEMORY_DEGRADED`, `AI_DIRECTOR_DEGRADED`, `LIVESTREAM_*` and the rest) are
unchanged and still published. This is the common form on top of them, not a
replacement. There is no OpenTelemetry instrumentation in this repository and
none was added; the events and the log lines are the metrics.

What is in an event: the component's name, its public status and detail, and
numbers. No address, host name, error text, credential, frame, audio or
transcript.

## Pre-service check

`GET /system/preflight` (key required; `?deep=true` adds one short inference)
runs [`app/diagnostics/system_preflight.py`](../backend/app/diagnostics/system_preflight.py).

| Group | Checks | Passes only when |
| --- | --- | --- |
| `readiness` | the readiness verdict | the system is `ready` on real equipment. `not_ready` is a failure, with the reasons; running on mocks, or `degraded`, is a warning. So the check cannot pass while the system says it is not ready |
| `network` | route to each camera | this PC has a route and, where the interface list is readable, an address on the camera's own network. A camera configured by name is skipped: looking the name up would send a query |
| `vision` | camera frames | the input is `ready` with a fresh decoded frame. Connecting is a warning |
| `ptz` | PTZ control | the camera answered a position inquiry. A camera whose web page answers but which did not answer the inquiry is a warning, as is a mock camera |
| `atem` | bridge, switcher session | the bridge answers **and** holds a session with the switcher. A mock is a warning |
| `mixer` | meter feed | meters are arriving and not stale |
| `audio` | device, capture | the configured device is listed, unambiguous, open, and audio is arriving |
| `easyworship` | control link | connected and paired, with a driver that reads the position back. A driver that cannot confirm (keystroke agent, keyboard) is a warning: it knows only that it found EasyWorship when it connected. A mock is a warning |
| `database` | reachability, migration | the server answers, and the memory gate's last reading says the migration is applied. The check does not re-read the catalogs: that would reopen a gate the app closed on purpose |
| `model` | installed and loaded, latency | the configured tag is loaded; p95 fits the deadline. With `deep`, one inference on the director's own model completes within 15 s |
| `livestream` | the existing stream check | as [livestream-health.md](livestream-health.md), with a real switcher. With a mock switcher it is one warning and nothing is checked or sent |
| `configuration` | keys and secrets, AI mode, automatic start | no startup-security problem and an API key in force (none is a warning); mode and auto-start are reported |
| `host` | CPU and memory | under 70% CPU and 80% RAM (provisional guides; needs `psutil`, otherwise skipped) |

The answer:

```json
{"status": "warn", "read_only": true, "deep": false, "version": "1.1.0",
 "nothing_changed": ["no camera was moved", "no cut or transition was made", "..."],
 "traffic": ["one position inquiry to each camera", "..."],
 "summary": {"pass": 2, "warn": 5, "fail": 0, "skip": 5},
 "checks": [{"id": "atem_session", "group": "atem", "label": "ATEM switcher session",
             "status": "warn", "detail": "a mock switcher is in use, not the ATEM", "required": true}]}
```

- `fail` overall only when a **required** check fails; a failed optional check
  makes it `warn`. `skip` means switched off or not applicable.
- A check that raises or takes longer than 20 s is itself a `fail` for its
  group, naming the error type only; the other groups still run.
- **What it changes: nothing.** It does not move a camera, cut, start or stop
  the stream or the recording, change a mixer setting, change a slide, restart
  a connection, or reopen the memory gate.
- **What it sends** is listed in the answer (`traffic`) and printed by the
  script: status reads from the services the app already talks to; one
  position inquiry to each camera; one test query to the database; and, with a
  real switcher only, the stream check's ping to the router and the switcher,
  one internet name lookup, and one connection opened and closed to the
  streaming server. Asking the operating system which interface it would use
  for an address sends no packet. With `deep`, one short inference on the
  director's model, which uses the model for a few seconds.
- Details may name LAN addresses, so the route needs a key, unlike `/health/`.
  Where `API_ALLOW_UNAUTHENTICATED_READS=true` lets every read through
  without a key, this read is let through as well; `deep` still needs a key.
- Requests that overlap share one run: a second request that arrives while a
  check of the same kind is running gets that run's answer. Repeated presses
  cannot pile up probes on the cameras or inferences on the model.

From a terminal on the production PC:

```powershell
$env:API_KEY = [System.Net.NetworkCredential]::new('', (Read-Host "API key" -AsSecureString)).Password
.\scripts\preflight.ps1            # exit code 0 pass, 1 warn, 2 fail, 3 no answer
.\scripts\preflight.ps1 -Deep
.\scripts\preflight.ps1 -Json > preflight.json
```

The key is typed without being shown, read from the environment, never from
the command line, and not printed. It is sent with the check only, not with
the public readiness read. The exit code is never better than 2 while the
system says `not_ready`. In the operator panel the same check is the **Pre-service check
(changes nothing)** row.

## Failed inputs do not authorize actions

Four fixes, each with a regression test.

1. **A hardware call that fails no longer aborts the cycle.** `ActionEngine`
   catches an error from the switcher, camera or EasyWorship call, logs
   `AI action failed` with the error type, publishes `AI_ACTION_FAILED` with
   the reason `did not complete (<ErrorType>); the equipment may or may not
   have acted: check it before repeating`, and returns the action as approved
   but not executed, with `failed: true`. Whether the command reached the
   equipment is not known (a switch can be sent and then fail its read-back),
   so it is not recorded as done. No pacing is recorded for it, so a dead
   switcher does not hold back camera moves. Before, the exception left the
   proposal pending until it timed out and skipped the rest of the tick.
   `POST /director/ai/pending/{i}/approve` now answers with `executed: false`,
   `failed: true` and the reason instead of an error, and the AI director
   panel shows "Not carried out" with that reason. The cycle log records it as
   `failed` or `failed_after_approval`, so the service review lists it under
   `proposals.by_status` and no longer counts it as a rejection.
2. **No usable frame is not an empty stage.** A stale, black or missing frame
   reports `person_present` and `person_in_roi` as unknown, and the prompt
   says `No usable frame for: <cameras>. That is not evidence the stage is
   empty; do not act on it.`
3. **No switcher command after a lost session.** `set_program` and
   `set_preview` read the state first; when that read finds the session gone
   they raise before sending. (`cut` and `auto` do not re-read; see known
   limits.)
4. **The health probe logs the error type only.** The text of a failing
   probe's exception can hold an address or a connection string.

## Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `readiness.required` (rig profile) | not set | components this room needs |
| `READINESS_REQUIRED_COMPONENTS` | empty | the same, for a rig without a profile |
| `HEALTH_WATCH_INTERVAL_SECONDS` | `10` | background poll when nobody else is polling; `0` switches the watch's own polling off |
| `HEALTH_SUSTAINED_SECONDS` | `60` | failing this long is a sustained failure |
| `HEALTH_REMINDER_SECONDS` | `300` | how often a sustained failure is repeated |

Nothing else was added. The mock switches (`ENABLE_MOCK_ATEM`,
`ENABLE_MOCK_MIXER`, `ENABLE_MOCK_EASYWORSHIP`, camera `driver: mock`) and the
rehearsal mode are the existing ones.

## Tests

No test opens a real device or a production address. Test data uses the
documentation ranges (`192.0.2.0/24`, `198.51.100.0/24`) and throwaway keys.

| Id | What it proves | Where |
| --- | --- | --- |
| I01 | With every device mocked: readiness lists the mocks; the preflight warns, passes nothing on the mock's stream settings and puts no probe on the network; a decision from the (fake) model is queued, approved and carried out as a camera move, and switch and slide actions go through the action engine to the mock switcher and mock EasyWorship | `tests/test_ops_integration.py` |
| I02 | One failed subsystem (each of switcher, mixer, EasyWorship, camera, model, database, vision) leaves the others reporting and working; the failed one is named; a failed action does not stop the cycle | `tests/test_ops_integration.py` |
| I03 | The panel and the backend use the same status words; the fixture the panel tests render is the backend's own answer, rebuilt and compared | `tests/test_ops_integration.py`, `frontend/src/components/SystemStatus.test.tsx` |
| I04 | An invalid reply from the model, a camera with no fresh frame, missing audio from the person on air, a slide command that could not be sent and a lost switcher session each produce no action | `tests/test_ops_integration.py`, `tests/test_atem_session.py` |
| I05 | Keys, passwords, an authorization header, a credentialed stream URL, LAN addresses and a spoken line with a person's name, all planted in the inputs, do not appear in the readiness answer, the events, the history, the logs or the CLI output (addresses may appear in the authenticated preflight answer only) | `tests/test_ops_integration.py` |

`tests/test_ops_readiness.py` covers the parts one by one: capability states,
required and optional, the rig section, the `/health/ready` shape, the watch
(one id per failure, bounded rate, flapping, history), every preflight check,
the routes' authorization and the CLI's exit codes.

### Before and after, on a development machine with the default mocks

Before: `GET /health/ready` answered `not_ready` (the AI director was not
running) and listed thirteen rows. Nothing said that three of them were mocks
or which functions were left.

After, from `scripts/preflight.py` against the same state:

```text
Church Production Director 1.1.0 - pre-service check (read-only)
Readiness: not_ready    Preflight: fail
  not ready because: ai_director down
  MOCK in use (not the real equipment): atem, easyworship, mixer

What the room can do
  mock         Manual control from the app  (atem mock, cameras off)
  disabled     Vision-based framing  (vision off, cameras off)
  mock         Audio-driven cues  (mixer mock, audio off)
  mock         Presentation (slides)  (easyworship mock, slide_verification off)
  disabled     Stream telemetry  (atem mock, livestream off)
  degraded     Production memory  (memory degraded)
  unavailable  Advisory AI  (ai_director down)

Checks
  [readiness]
    FAIL  Readiness: not ready: ai_director down
  [atem]
    WARN  ATEM switcher session: a mock switcher is in use, not the ATEM
  [mixer]
    WARN  Mixer meter feed: mock meters are in use, not the mixer
  ...
pass: 2  warn: 5  fail: 1  skip: 5
Nothing was changed: no camera was moved; no cut or transition was made; the stream and the recording were not started or stopped; no mixer setting was changed; no slide was changed; no connection was restarted.
What it sent: status reads from the services the app already talks to; one position inquiry to each camera; one test query to the database; livestream group, real switcher only: ping to the router and the switcher, one internet name lookup, one connection opened and closed to the streaming server; deep only: one short inference on the director's model.
```

With `readiness.required: [atem, cameras, easyworship, mixer]` the same state
reads `not ready because: atem required, but running as a mock; cameras
required, but switched off; ...`.

These are from a development machine. No figure here was measured on the
production PC; the on-site run is in the tracker in
[deployment-rollback.md](deployment-rollback.md#on-site-acceptance-tracker).

## Migration notes

1. **`/health/ready` gains keys** (`capabilities`, `blocking`, `mock`,
   `required`, and `required` on each row). Nothing was removed or renamed.
   With no required list the `status` is computed as before.
2. **New routes** `GET /system/preflight` and `GET /system/health/events`
   (also under `/api/v1/system/...`). Both need a key. The existing
   `POST /atem/stream/preflight` is unchanged; the operator panel's check row
   now calls the whole-system check, which includes it.
3. **`POST /director/ai/pending/{i}/approve`** answers `executed: false` with
   a reason when the equipment call fails, where it used to return a server
   error.
4. **New event names** `COMPONENT_HEALTH` and `AI_ACTION_FAILED`. Action
   results gain `failed`; the cycle log gains the statuses `failed` and
   `failed_after_approval`, which the review shows under `proposals.by_status`.
5. **Log lines**: `health probe failed` carries the error type, not the text.
   New lines `Component failing`, `Component recovered`, `System preflight`,
   `AI action failed`.
6. **The prompt** tells the model when a camera has no usable frame. Camera
   rows for such a camera read `person: unknown` where they read `EMPTY`.
7. **The `cameras` row can now read `mock`.** A rig whose cameras are all
   `driver: mock` used to read `down` ("no active camera driver"); it reads
   `mock`. Real cameras beside a mock one are judged on their own.
8. **Nothing to change in `.env`** to keep today's behaviour. The new keys are
   optional and older versions ignore them. A `readiness` section in
   `rig.yaml` is rejected by older versions (the profile is strict), so remove
   it before rolling the code back.

## Risk and rollback

| Risk | Why it could bite | What to do |
| --- | --- | --- |
| A required list makes the panel `not_ready` on a rig that used to read `ready` | a listed component is mocked or switched off | that is the list doing its job; fix the component or take it off the list |
| The background poll adds load | one readiness read every 10 s when no browser is open; the same read the panel makes every 5 s | set `HEALTH_WATCH_INTERVAL_SECONDS=0` |
| An AI action that used to raise now returns "not executed" | callers that relied on the error | the reason is in the answer and in `AI_ACTION_FAILED` |
| Fewer camera-driven AI proposals | a camera with no usable frame is no longer read as empty | intended; fix the frame source |
| `-Deep` during a service | one extra inference competes with the director for the model | run it before the service, not during |
| Log volume from a long-standing fault | a component that stays `degraded` for the whole uptime (pgvector not installed, USB fallback) logs one warning every 5 minutes | raise `HEALTH_REMINDER_SECONDS`, or fix the fault |

To roll back: remove a `readiness` section from `rig.yaml` if one was added,
return to the commit recorded before deployment, restart. No stored data,
schema or device setting is involved.

## Known limits

- **"Degraded" covers some hard failures.** Advisory AI reads `degraded`, not
  `unavailable`, when the model is not installed or Ollama is not answering,
  because the `ai_director` row reports those as `degraded` and the `ollama`
  row says only that it is configured. The mixer with no meters yet and a
  memory that records nothing are the same. Read the reason beside the word.
  Changing those rows to `down` would make a rig with no required list
  `not_ready` for a missing model, so it was left for the rows' owners.
- **`cut` and `auto` do not re-read the switcher before sending.** They act on
  the session state the poll last saw (at most about a second old). A lost
  session found by the command itself raises, and the action is reported as
  failed.
- **A PTZ move that could not be verified does not block a later cut** to that
  camera. Verification by vision reports it; the policy does not yet hold the
  cut.
- **Evidence fusion stays off by default**, and a stale observation is not
  excluded by it. The prompt and the vision snapshot now mark stale frames as
  unknown, which is what the model sees.
- **An uncertain slide advance is reported as executed** with the uncertainty
  in its detail. That is the existing EasyWorship contract
  ([transport-recovery.md](transport-recovery.md#commands)).
- **The route check proves a route, not a camera.** It says this PC has an
  address on the camera's network. Whether the camera answers is the PTZ and
  frame checks.
- **CPU and memory are skipped without `psutil`**, which is not a dependency
  of the backend. Install it in the backend's environment to have them read.
- **Health history is in memory.** It starts empty at each restart; the log
  keeps the lines.
- **The panel does not yet show the health events live.** They are on the
  event bus, in the log and at `GET /system/health/events`.

## Not covered here

Not changed by this work order and not automated by the app: the network
migration of the camera and joystick, credential rotation, and every physical
test. They are operator tasks, described in
[deployment-rollback.md](deployment-rollback.md).
