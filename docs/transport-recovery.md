# Transport recovery and diagnostics

Part 2 of work order WO-CD-2026-12-22: the control links to the PTZ camera
(VISCA), the ATEM switcher, the mixer and USB audio, and EasyWorship. Camera
vision capture is in [vision-capture.md](vision-capture.md).

Nothing here has been run against the sanctuary equipment. The automated
tests use fakes on the loopback interface; the on-site checks are listed under
[Hardware acceptance checklist](#hardware-acceptance-checklist) and are
pending with the AV operator.

## The rule behind every change

A link being open is not the device working, and a missing answer is not a
"no". Each subsystem now keeps three things apart that used to be one flag:

| Question | Before | Now |
| --- | --- | --- |
| Can we reach it? | socket open, or HTTP 200 | still reported, but not called "connected" |
| Is it really the device, and answering? | assumed | checked with a read-only exchange |
| What became of the last command? | `true` / `false` | done, not sent, or **uncertain** |

"Uncertain" means the command left this app and no confirmation came back. It
may have happened. An uncertain command is never sent again automatically and
never replayed over a second path; the operator is told to look.

## PTZ camera (VISCA)

Code: [visca.py](../backend/app/cameras/visca.py),
[ptz.py](../backend/app/cameras/ptz.py).

- **Ready means verified.** A VISCA link is `ready` only after the camera has
  answered a pan/tilt position inquiry. The inquiry reads; it does not move
  the camera. Connecting no longer sends a stop command.
- **Replies are matched to commands.** Late completions from an earlier
  command, replies for another socket and malformed packets are discarded and
  counted, not taken as the answer to the current command.
- **Command outcomes.** `completed`, `accepted` (acknowledged; completion not
  seen), `uncertain` (acknowledged, then the link was lost), `refused`,
  `no_ack`, `not_sent`.
- **HTTP-CGI fallback only when nothing was acknowledged.** After an ACK the
  camera has the command, so a preset recall is not repeated over HTTP.
- **Stop is always attempted.** A stop is sent ahead of a command that is
  waiting for completion, and over both paths if VISCA does not confirm it.
  The joystick dead-man stays armed until a stop is confirmed.
- **No Digest to Basic downgrade.** A rejected login is counted and reported.
  It is not retried with the password in a weaker scheme.
- **Absolute moves need a position.** A one-axis absolute move is refused when
  the current position cannot be read, instead of assuming zero.

The camera's `health` block in `GET /cameras/{id}` (authenticated) adds
`control_mode`, the HTTP login scheme and how often it was rejected, the last
command and its outcome, and under `visca`: `verified`, `ready`, `framing`,
the age of the last inquiry, ACK and completion, `last_outcome`, and counters
for stale, malformed and uncertain exchanges.

### Settings

| Key | Default | Meaning |
| --- | --- | --- |
| `CAMERA_1_VISCA_FRAMING` / `cameras[].visca_framing` | `sony` | UDP only. `sony` = 8-byte sequence-numbered header (the behaviour so far); `raw` = bare VISCA. Nothing is tried automatically. |
| `CAMERA_1_HTTP_AUTH` / `cameras[].snapshot_auth` | `digest` | Login scheme of the camera's web server, for control CGI and snapshots: `digest`, `basic`, `none`. |

`CAMERA_1_VISCA_PORT` and `CAMERA_1_VISCA_UDP` are unchanged. Keep the port
and transport that work today until the checklist has been run.

## ATEM switcher

Code: [service.py](../backend/app/atem/service.py),
[resolver.py](../backend/app/atem/resolver.py).

- **The bridge answering is not the switcher being connected.** The session
  is one of `connected`, `hardware_disconnected` (the bridge answers; it has
  no session with the switcher), `bridge_unreachable`, `disconnected`, `mock`.
- **`/connect` returning OK is checked against `/status`.** If the bridge
  accepts the connect but reports no session, the service is not connected.
- **No remembered state served as current.** When the session is lost the
  bridge may still report the last program and preview. No change events are
  published from them, tally is cleared, the state is marked `stale`, and
  `GET /atem/status` answers 503 with the reason. The AI director's prompt
  shows program and preview as "last known" until the switcher is read again.
- **Which device is the switcher.** With `ATEM_RESOLVE_MAC` set the match is
  exact. Without it, a device with the maker's MAC prefix is used only when
  it is the only one on the configured subnets, and is reported as low
  confidence. Two or more is `ambiguous`: none is chosen. Only addresses on
  `ATEM_RESOLVE_SUBNETS` are considered.
- **The simulated switcher is labelled.** `/atem/status` carries `mock`, and
  the panel shows `MOCK (SIMULATED)` instead of `CONNECTED`. Switching from
  the simulation to the real bridge resets state, so the difference between
  the two is not announced as program changes or a stream failure.
- **Reconnect is the existing monitor**, now with jitter. It calls `/status`
  and `/connect` only. It does not start, stop or restart streaming or
  recording, and does not readdress or reboot anything.
- **Bridge error text** is reduced to one printable line of at most 200
  characters before it is stored or returned.

New: `GET /atem/session` (authenticated) returns the session state, bridge
reachability, what the bridge reports about itself, the last error, the age
and freshness of the last state read, retry timing, and the resolver's
configured and resolved addresses with the match kind and confidence.
`GET /atem/resolver` returns the resolver part.

A lost control link while streaming still publishes `STREAM_FAILURE` once, as
before: the app can no longer see the stream, and that is worth an alert. It
does not act on the stream.

**Recommended:** set `ATEM_RESOLVE_MAC` to the switcher's own MAC address.

## Mixer and USB audio

Code: [mixer/service.py](../backend/app/mixer/service.py),
[usb_capture.py](../backend/app/audio/usb_capture.py),
[audio_observer.py](../backend/app/audio/audio_observer.py).

- **No audio is "unknown", not "silent".** A channel with no fresh meter or
  PCM is reported unavailable. Unavailable audio cannot end a song, advance a
  cue, or end the service.
- **Song end needs measured silence.** Every watched channel must be measured
  silent for the whole hold, and the hold is timed between real samples. A
  feed that drops mid-song restarts the hold.
- **Service end goes blind, not quiet.** With no audio for any role, the
  silence-based end of service is not proposed.
- **AI cuts are held** when the on-air role's audio is unavailable, with the
  reason "speech boundary unknown". This is a change in behaviour.
- **Meter feed reconnect** backs off from 2 s to 30 s with jitter; one warning
  and one `MIXER_CONNECTION_FAILED` per outage. Malformed frames are skipped
  and counted.
- **USB device selection.** The device is chosen by name (and host API, when
  set), must be an input, and must carry the mapped channels. The system
  default microphone is never opened as a stand-in. A stalled stream is
  reopened with a 5 s to 60 s backoff. No driver is installed or changed.
- **Speaker-identity capture** does not start unless `AUDIO_CAPTURE_DEVICE`
  names a device.

### Settings

| Key | Default | Meaning |
| --- | --- | --- |
| `MGX_USB_HOST_API` | empty (any) | Narrow the device-name match to one host API, for example `WASAPI`. Windows lists the same desk once per host API. |
| `AUDIO_CAPTURE_DEVICE` | empty | Must be set for speaker-identity capture to start. Empty no longer means "the default microphone". |

## EasyWorship

Code: [remote_protocol.py](../backend/app/easyworship/remote_protocol.py),
[service.py](../backend/app/easyworship/service.py).

The native remote-control protocol, mDNS discovery and pairing are kept.

### Which server

| Configured | What happens |
| --- | --- |
| Host and port | Connects there. mDNS is not needed and not consulted. |
| Host, port and server name | Connects there. If that address stops answering and a server with that name is advertised somewhere else, follows it and says the pinned address is stale. The configuration is not rewritten. |
| Host only | The port is taken from the advertisement of that same machine (matched by address or host name). Another machine is never substituted. |
| Nothing | The advertised server is used. If it stops answering it is looked up again. |

Several advertised servers and nothing to choose between them is
`ambiguous`: no connection is made. Set `EASYWORSHIP_REMOTE_SERVER_NAME`. The
setup wizard's Discover button now fills in the host, the port and the server
name together.

### Pairing

- A pairing request can raise a prompt on the EasyWorship machine, so repeats
  back off (10 s, doubling to 2 minutes) and a dropped command no longer
  sends one.
- Reconnect pacing resets only when a session has paired, so a server that
  accepts the connection and hangs up is retried less and less often.
- Each kind of trouble is logged once per outage.

### Commands

Every command has an outcome, in `last_result` of `GET /easyworship/status`:

| Outcome | Meaning | Repeat it? |
| --- | --- | --- |
| `confirmed` | EasyWorship reported the expected position | n/a |
| `sent` | sent; this driver or setting does not read back | n/a |
| `not_sent` | nothing left this app (not connected, not paired) | yes |
| `uncertain` | sent, in whole or part, and not confirmed | look at the screen first |
| `suppressed` | held back: a repeat of an unconfirmed next/previous | look at the screen first |
| `failed` | a keystroke or agent driver failed and cannot say what was sent | look at the screen first |

- **Nothing is sent late.** A command given while the link is down fails at
  once as `not_sent`. It is not queued for after the reconnect.
- **No duplicate after an uncertain command.** A next or previous that was
  sent and not confirmed is not sent again until EasyWorship reports its
  position, or `EASYWORSHIP_REPEAT_GUARD_SECONDS` (5 s) has passed. If the
  first one did take effect, a second would skip a slide.
- **Manual recovery.** Jumping to an item or a slide number is absolute and
  cannot overshoot, so it is never held. Use it to put the slides right.
- **The position is forgotten when the link drops**, and read again on
  reconnect, so an old position is not used to confirm a new command.
- **REST status codes** for a command that is not done: 503 `not sent`, 409
  `suppressed`, 502 otherwise. The detail text says which.
- **The AI director** does not record a slide command that was never sent as
  executed. An uncertain one is recorded, so it is not proposed again.
- Slide OCR verification is unchanged and stays optional.

`GET /easyworship/status` adds `connection`: the stage reached (`paired`,
`not_paired`, `service_unreachable`, `not_found`, `ambiguous`, `connecting`),
the address in use and where it came from, what was pinned, the mDNS result
and the servers seen, whether the service answers, the pairing state, the
last error, and retry counts.

### Settings

| Key | Default | Meaning |
| --- | --- | --- |
| `EASYWORSHIP_REMOTE_HOST` + `EASYWORSHIP_REMOTE_PORT` | empty | Pin both to work without mDNS. |
| `EASYWORSHIP_REMOTE_SERVER_NAME` | empty | The server's mDNS name. Chooses among several, and lets a pinned address be followed after a DHCP change. |
| `EASYWORSHIP_REPEAT_GUARD_SECONDS` | `5.0` | How long an unconfirmed next/previous blocks the same move. `0` turns the hold off. |

## Readiness

`/health/ready` is readable without a key, so its rows carry conditions only:
no addresses, host names, MAC addresses or error text from a device.

| Row | New detail when down or degraded |
| --- | --- |
| `atem` | `not connected: bridge running, no switcher session` / `not connected: ATEM bridge not answering` |
| `easyworship` | `service answering; this device is not paired` / `EasyWorship remote service not answering` / `no EasyWorship server found` / `several EasyWorship servers advertised; none chosen` |
| `mixer` | `meter feed connected; no meters received yet` |
| `cameras` | unchanged wording; each camera's `host` is no longer in the row |

A probe that fails shows the kind of error (`probe failed: OSError`), not its
text.

Addresses and device error text are on the authenticated endpoints named in
each section.

## Migration notes

Check these before deploying. Each is a deliberate change.

1. **A camera that accepts only Basic logins** must say so:
   `CAMERA_1_HTTP_AUTH=basic` (or `snapshot_auth: basic` in the rig profile).
   The driver no longer falls back from Digest to Basic by itself.
2. **Speaker-identity capture with no device named** no longer starts. Set
   `AUDIO_CAPTURE_DEVICE` if it was relying on the default input.
3. **Two Blackmagic devices on the ATEM subnets** and no `ATEM_RESOLVE_MAC`:
   the resolver now chooses neither. Set `ATEM_RESOLVE_MAC`.
4. **Two EasyWorship servers on the network** and no name or host configured:
   the driver now chooses neither. Set `EASYWORSHIP_REMOTE_SERVER_NAME`.
5. **Clients of `GET /atem/status`** get three more fields (`mock`,
   `session_state`, `stale`) and a 503 (was 500) when not connected.
   `POST /atem/connect` likewise answers 503 with the bridge's reason.
6. **Clients of the EasyWorship REST actions** can now get 503 or 409 where
   they got 502. All three still mean "not done".
7. **AI cuts** are held while the on-air role has no audio.
8. No database, file format or bridge change. The new keys are ignored by
   older versions.

## Risk and rollback

| Risk | Why it could bite | What to do |
| --- | --- | --- |
| The camera does not answer the position inquiry | the link never becomes `ready`, so control uses HTTP-CGI | check `control_mode` in the camera health; if the camera's firmware lacks the inquiry, roll back and report it |
| The camera uses raw VISCA over UDP | every command times out with the default header | set `CAMERA_1_VISCA_FRAMING=raw` |
| EasyWorship does not report its position after pairing | the first command after each reconnect waits up to 0.25 s | harmless; note it in the checklist |
| The repeat guard holds a press the operator meant | a second next within 5 s of an unconfirmed one is refused | use an absolute jump, or set `EASYWORSHIP_REPEAT_GUARD_SECONDS=0` |
| Cuts held for lack of audio | a mixer outage now pauses AI cuts | manual control is unaffected; fix the meter feed |

To roll back, return to the commit recorded before deployment and restart.
Nothing on the devices is changed by this code, so there is nothing to undo
on them.

Deploy with `SERVICE_AUTO_START_ENABLED=false` and
`AI_DIRECTOR_MODE=assisted`, and run the checklist in a rehearsal, off air.

## Hardware acceptance checklist

Not run by the automated tests. To be done on site by the AV operator, off
air, with manual control available throughout. Do not move presets that are
in use, change the mixer's DSP, or start or stop the stream for these checks.
Record the result of each line.

| # | Check | Pass when |
| --- | --- | --- |
| P1 | Start the backend; read `health` in `GET /cameras/1` | `verified` and `ready` are true within 10 s; `control_mode` is `visca`; the camera did not move |
| P2 | Recall a spare preset from the UI | one movement; `last_outcome` is `completed` |
| P3 | Hold the joystick, then release | movement stops on release |
| P3b | Unplug the camera's network during a joystick move, release, plug in | the stop is retried; on reconnect the camera is stationary |
| P4 | Unplug the camera's network for 30 s, then plug in | one warning in the log; `ready` returns by itself; `reconnect_count` increased; no preset was recalled on reconnect |
| P5 | Search the session log | no password and no `Authorization` or `WWW-Authenticate` value |
| A1 | Stop ATEM power with the bridge running | `/atem/session` shows `hardware_disconnected`; the panel shows DISCONNECTED; no tally shown; readiness says "bridge running, no switcher session" |
| A2 | Restore ATEM power (it may take a new address) | reconnects by itself; `resolver.match` is `exact_mac` when `ATEM_RESOLVE_MAC` is set |
| A3 | Stop the bridge process | `bridge_unreachable`; the app does not switch to the simulated switcher |
| A4 | During A1 to A3 | the app sent no stream or recording command; an existing stream was not touched |
| A5 | Preview and cut by hand during rehearsal | program and preview in the UI follow the switcher |
| M1 | Stop the mixer companion mid-song | the song cue does not advance; readiness shows the meter feed down; one alert |
| M2 | Restart the companion | meters return; no cue fired during the gap |
| M3 | Unplug the desk's USB cable for 30 s | audio rows go unavailable, not silent; the stream is reopened after plugging in; the default microphone was never opened |
| M4 | `perception` in `GET /director/ai/status` | `capture.device_opened` is the desk, on the expected host API; no channel is `available: false` |
| E1 | With host and port pinned, block mDNS (or stop Bonjour) | EasyWorship stays paired; `endpoint_source` is `pinned` |
| E2 | First pairing | one prompt in EasyWorship; no repeated prompts while it waits |
| E3 | Next, previous, item select, slide jump | each shows `confirmed`; the screen matches |
| E4 | Close EasyWorship mid-service-plan, press Next, reopen | the press fails as `not sent`; nothing advances when EasyWorship returns; position is read again |
| E5 | After reconnect | `remote_state` shows the live item and slide (EasyWorship reported its position) |

## Known limits

- **A preset's pose cannot be read back over VISCA**, so a recall is confirmed
  by the camera's completion message, not by where it ended up. PTZ
  verification by vision is separate.
- **HTTP-CGI fallback after no ACK is kept.** If the camera received a preset
  recall but its ACK was lost, the recall may be sent twice. Recalling the
  same preset twice ends in the same place.
- **The simulated mixer still ends songs on a timer** (`ENABLE_MOCK_MIXER`).
  That is the simulation's purpose; it is labelled `mock` in readiness.
- **`notPaired` does not say why.** Waiting for approval and a refusal look
  the same to the app; both are shown as `not_paired`.
- **Overlay flags (logo, black, clear) keep their last known value** across a
  reconnect until EasyWorship reports them again.
- **A keystroke or agent driver cannot tell "not sent" from "uncertain"**; a
  failure there is reported as `failed`.
- **The ATEM bridge's own code is not changed.** What it reports about its
  SDK version or last error is shown when it reports it, and not otherwise.

## Not covered here

Left for the later parts of the work order: the database migration, director
inference and latency, the integrated preflight and fault injection, and the
setup wizard's device list.
