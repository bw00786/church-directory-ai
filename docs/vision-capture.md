# Camera vision capture

How the backend gets frames from the cameras for perception, PTZ verification
and the legacy vision manager, how it decides whether a frame can be trusted,
and how to configure, check and roll it back.

Work order WO-CD-2026-12-22, PR 1 (WO-VISION-RTSP and WO-CONFIG). The HDMI
program feed, the livestream and camera movement (VISCA / HTTP-CGI) do not
depend on anything described here.

## What changed and why

On December 22 the vision layer polled Camera 1's `snapshot.jpg` once a second
and got nothing usable: the credentials were sent as HTTP Basic to a camera
that only accepts Digest (92 responses of 401), and when Digest was used the
camera answered 200 with an empty body. The same camera's RTSP substream
decoded correctly. Separately, the program and slides capture devices were
being opened with a line of comment text as the device name.

| Before | Now |
| --- | --- |
| Camera frames came only from `snapshot.jpg`, with Basic auth | Each camera has a source mode: RTSP stream, snapshot (Digest), or disabled |
| `CAMERA_<n>_RTSP_URL` in `.env` was ignored (only read from the process environment) and only by the legacy manager | Read from `.env`; feeds the named `camera_<id>` input that perception uses |
| The legacy manager and any other reader each opened their own capture | One supervised owner per stream, shared by every reader |
| A frame's age was the time since it was last *polled*, so a frozen camera looked live | Age is measured from when the source produced the frame; a cached frame is never re-stamped |
| An input that never produced a frame raised no alert | It is `failed` after the startup grace and raises one alert |
| A stale frame was analysed as if current | Stale frames are not evidence: perception reports `no_frame`, PTZ verification reports `unverified`, slide OCR reports unknown |
| `/health/ready` had no row for vision | `vision` row: ready only with fresh decoded frames |
| A blank setting followed by a comment was used as a device name | Blank or comment-only capture settings mean "not configured" |

## Configuration

Nothing changes for an installation that sets none of the new keys: cameras
keep the snapshot source (now with Digest auth), and replay mode
(`VISION_FRAME_SOURCE=dir`) is untouched.

To read a camera's RTSP substream, in `.env` (addresses here are examples;
use the camera's own):

```dotenv
VISION_ENABLED=true
CAMERA_1_HOST=192.0.2.10
CAMERA_1_RTSP_URL=rtsp://192.0.2.10:554/2
VISION_CAMERA_SOURCE=rtsp
VISION_SNAPSHOT_HZ=1.0
VISION_STALL_SECONDS=3.0
```

No `rig.yaml` is needed. Use the low-resolution substream (640x360 is plenty
for person detection); the full-resolution stream is not used for continuous
vision. Leave `VISION_PROGRAM_DEVICE` and `SLIDE_VERIFY_DEVICE` empty unless a
capture device is really attached.

### Source mode

`cameras[].vision_source` in `rig.yaml`, else `VISION_CAMERA_SOURCE`:

| Mode | Frames come from |
| --- | --- |
| `auto` (default) | the RTSP stream when a URL is configured for the camera, otherwise the snapshot |
| `rtsp` | the RTSP stream only |
| `snapshot` | `snapshot.jpg` over HTTP with Digest auth |
| `disabled` | nothing; the camera has no vision input |

There is no automatic fallback from RTSP to snapshot. A camera in `rtsp` mode
that has no URL, or whose stream is down, is reported not ready. For the
church, set `rtsp` explicitly: its camera's snapshot endpoint returns an empty
image, so falling back to it would only hide a stream outage.

### Precedence

Each field is resolved on its own, most specific first:

| Value | 1st | 2nd |
| --- | --- | --- |
| Stream URL | `cameras[].rtsp_url` in `rig.yaml` | `CAMERA_<id>_RTSP_URL` |
| Source mode | `cameras[].vision_source` | `VISION_CAMERA_SOURCE` |
| Snapshot URL | `cameras[].snapshot_url` | `http://<host>[:<port>]/snapshot.jpg` (the port is included when it is not 80) |
| Stream credentials | `cameras[].rtsp_username` / `rtsp_password` | none |

With no `rig.yaml` the profile is built from the `CAMERA_1_*` settings, so the
second column applies throughout. A process environment variable overrides the
same key in `.env`, as for every other setting.

Keep credentials out of URLs. `rtsp_password` accepts `"${ENV_VAR}"`; the
credentials are added to the URL only when it is handed to the decoder. If a
URL does carry credentials they are removed from everything that is logged,
returned by an API or shown in the UI, and from `GET /api/rig`. That covers a
login in the userinfo (`user:pw@host`), in the query string, and in the path
(`/user=admin&password=...`, which some cameras use). A login written into
`snapshot_url` is taken out before the request and sent with the camera's
`snapshot_auth` scheme.

`"${ENV_VAR}"` is read from the backend's process environment. A name that
exists only in `.env` is not seen. If the variable is not set, the camera's
vision input is reported `failed` with the field and variable named, and
nothing is sent to the camera: the reference does not quietly become an empty
password.

Only camera URLs are accepted. `rtsp_url` and `CAMERA_<n>_RTSP_URL` must be
`rtsp://` or `rtsps://` with a host, and `snapshot_url` must be `http://` or
`https://`. The decoder can also open files, devices and other protocols, so
anything else is refused: in `rig.yaml` as a validation error that does not
repeat the value, and in `.env` by ignoring the setting and logging its name
once.

### Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `VISION_CAMERA_SOURCE` | `auto` | source mode when the rig does not say |
| `CAMERA_<n>_RTSP_URL` | empty | stream URL for camera 1-4 |
| `VISION_SNAPSHOT_HZ` | `1.0` | how often perception samples each input. For RTSP the stream is still drained at the camera's frame rate |
| `VISION_STALL_SECONDS` | `3.0` | a frame older than this is stale |
| `VISION_STARTUP_GRACE_SECONDS` | `10.0` | time an input has to produce its first frame |
| `VISION_RTSP_TIMEOUT_MS` | `5000` | RTSP open and read timeout |
| `VISION_MIN_FPS` | `0.2` | below this an input is `degraded` |
| `VISION_RING_MINUTES` / `VISION_RING_MAX_MB` | `10` / `64` | in-memory diagnostic ring per input, capped by frames and by bytes |

The numeric settings must be positive; a zero or negative value stops startup
with the name of the setting.

The diagnostic ring is memory only. Ten minutes of 640x360 frames at 1 Hz is
about 396 MiB per camera uncapped, which is why the byte cap exists; 64 MiB
holds about 97 such frames.

## How capture works

One `StreamOwner` per stream URL (`backend/app/vision/stream_capture.py`):

- A single worker thread opens the stream (FFmpeg, RTSP over TCP, open and
  read timeouts), reads every frame so the decoder never holds old ones, and
  decodes at least five a second into a one-slot buffer.
- A published frame is read-only and carries the time it left the decoder, a
  sequence number that never repeats and a generation that increases on every
  reopen. That time is when the frame reached this PC, not when the camera
  exposed it.
- An open failure, a failed or timed-out read, or a run of undecodable frames
  empties the slot immediately and reopens after a backoff of 2 s doubling to
  30 s with jitter. The backoff resets after 10 s of continuous frames.
- Stopping waits one second longer than the open/read timeout (6 s with the
  default `VISION_RTSP_TIMEOUT_MS`), so stopping while the camera is
  unreachable is not mistaken for a stuck decoder. If the decoder really is
  stuck in a native call the owner reports `failed / worker_blocked`, will not
  open a second connection to the same camera, and the stuck worker can no
  longer publish. Readers start a new worker on their next poll once the old
  one has gone, so the stream recovers without a restart.

The named input (`camera_<id>`, sampled at `VISION_SNAPSHOT_HZ`) and the legacy
`VisionManager` both read that slot through the stream registry, so there is
one connection per camera. The backend must run as a single worker process; a
second process would open its own connections.

## Readiness

Each input is in one of these states:

| State | Meaning |
| --- | --- |
| `connecting` | no frame yet, still inside the startup grace |
| `ready` | a decoded frame newer than `VISION_STALL_SECONDS`, arriving at or above `VISION_MIN_FPS` |
| `degraded` | fresh frames, but slower than `VISION_MIN_FPS` |
| `reconnecting` | the stream was up and is being reopened |
| `stale` | the newest frame is too old |
| `auth_failed` | the camera rejected the credentials (final 401/403) |
| `empty_response` | the camera answered 200 with no image |
| `failed` | no frame after the grace, a blocked worker, or a misconfigured source |
| `disabled` | the source mode is `disabled` |

`GET /health/ready` has a `vision` component: `ok` when every enabled input is
`ready`, `degraded` when some are (or all are still connecting), `down` when
none is. `/health/live` is unaffected: a camera failure never makes the API
look dead, and manual control keeps working. The row lists each input's
state, source type, resolution, sampled frame rate, frame age, failure
category and reconnect count. `/health/ready` needs no API key, so it does not
show where the camera is: the masked endpoint, nominal frame rate, last
success and last error are on `GET /api/director/ai/status` (`vision.inputs`),
which does.

One `PERCEPTION_DEGRADED` event (`source: vision:<input>`, with `state` and
`reason`) is published when an input stops being ready, and one
`PERCEPTION_RESTORED` when it recovers. Each state change is logged once, with
a summary at most once a minute while an outage lasts.

A stale or missing frame is never evidence. With `AI_DIRECTOR_EVIDENCE_FUSION`
on, a camera action whose target has no frame is not corroborated, so the
director does not act on a camera it cannot see.

## Snapshot source

`snapshot.jpg` is fetched with HTTP Digest (the algorithm the camera asks for,
including SHA-256), one persistent connection, a 3 s timeout and no redirects.
Set `cameras[].snapshot_auth` to `basic` or `none` only for a camera that
needs it; nothing downgrades to Basic on its own.

Only a decoded image counts. A final 401/403, 404, a zero-byte 200, a
non-image content type and bytes that do not decode are each reported by
name. After rejected credentials the provider waits (30 s, doubling to 5 min)
before trying again.

A response is read in pieces and dropped once it passes 16 MiB, a whole
response may take at most three timeouts (9 s), and a PNG or JPEG whose header
declares more than 64 megapixels is refused before it is decoded. Each is
reported as `too_large` or `timeout`.

Fixing the authentication does not make the church camera's snapshot usable:
with correct Digest credentials it still returns an empty body. That is why
the church configuration uses RTSP.

## Blank and comment-only settings

python-dotenv keeps a trailing comment as the value when nothing precedes it:

```dotenv
VISION_PROGRAM_DEVICE=          # cv2 device index/name
```

loads as the text `# cv2 device index/name`. `.env.example` shipped 13 keys
written this way; all of them now have the comment on its own line. For the
optional capture settings (`VISION_PROGRAM_DEVICE`, `VISION_FRAME_DIR`,
`SLIDE_VERIFY_DEVICE`, `MGX_USB_DEVICE_INDEX`, `CAMERA_<n>_RTSP_URL`) a value
that is empty or starts with `#` is treated as not set, and startup prints a
warning naming the affected keys. Device index `0` is kept. Other values, including
secrets that contain `#`, are not altered.

Startup also refuses (outside all-mock mode) an `API_KEY`, `API_ADMIN_KEY`,
`SECRET_KEY`, `POSTGRES_PASSWORD` or `CAMERA_1_PASSWORD` whose value is a
comment: such a value is a published sentence, not a secret.

**Check an existing `.env`** that was copied from an older `.env.example` for
these keys and remove any comment text left as the value: `API_KEY`,
`API_ADMIN_KEY`, `POSTGRES_PASSWORD`, `SECRET_KEY`, `AI_DIRECTOR_MODEL`,
`OLLAMA_DISCOVERY_SUBNETS`, `MGX_USB_DEVICE_INDEX`,
`WHISPER_SKIP_SINGING_ROLES`, `EASYWORSHIP_REMOTE_SERVER_NAME`,
`EASYWORSHIP_REMOTE_UID`, `VISION_PROGRAM_DEVICE`, `VISION_FRAME_DIR`,
`SLIDE_VERIFY_DEVICE`.

## Rollout and rollback

1. Record the deployed commit and back up the private `.env` (do not upload it).
2. Deploy with `SERVICE_AUTO_START_ENABLED=false` and
   `AI_DIRECTOR_MODE=assisted`. Add the keys from *Configuration*.
3. Run the hardware checklist below in a rehearsal, off air.

To roll back the source only, set `VISION_CAMERA_SOURCE=snapshot` (or remove
`CAMERA_1_RTSP_URL`) and restart: the stream is not opened. For this camera
that restores a source known to return no image, so it is a way to isolate a
problem, not a working fallback. To roll back the code, return to the recorded
commit; no database or file format changed, and the new keys are ignored by
older versions.

## Hardware acceptance checklist

Not run by the automated tests. To be done on site by the AV operator, off
air, with manual control available throughout. Record the result of each line.

| # | Check | Pass when |
| --- | --- | --- |
| H1 | Start the backend with Camera 1 on the RTSP substream | `vision` in `/health/ready` is `ok` within 15 s; `camera_1` shows `source: rtsp` and `640x360` |
| H2 | Run for 30 minutes | sampled rate stays between 0.8 and 1.2 fps; `camera_1` never leaves `ready` |
| H3 | Frame age over the run | 95% of samples have `age` at or below 2 s |
| H4 | Point the camera at a clock or running timer | the picture the backend holds is no more than 2 s behind (ingest time is not exposure time; this measures the real latency) |
| H5 | Unplug the camera's network cable for 30 s | `camera_1` goes `reconnecting` within 10 s; one degraded alert; the frame is not served as current |
| H6 | Plug it back in | `ready` within 60 s; one restored alert; `reconnects` increased |
| H7 | During H5 and H6 | no interruption on the HDMI program output or the livestream; joystick and PTZ presets still work |
| H8 | Camera connections | the camera shows one RTSP client from the production PC, with the legacy manager and perception both running |
| H9 | Load, with ATEM, audio and Ollama running | sustained CPU under 70% and RAM under 80% (provisional; compare with the baseline before the change) |
| H10 | Search the session log | no password, `Authorization` value or credentialed URL |
| H11 | Stop the backend | it exits within a few seconds; no `worker_blocked` error |

The CPU and memory figures are targets to tune against a measured baseline,
not guarantees.

## Known limits

- **A wrong RTSP password looks like an unreachable stream.** OpenCV reports
  only that the open failed, so rejected stream credentials are shown as
  `reconnecting` with `open_failed` and retried about every 30 s for as long
  as the app runs. Check the camera's lockout policy before leaving a camera
  configured with credentials that are known to be wrong. The snapshot source
  does tell the two apart and backs off to 5 minutes.
- **`"${ENV_VAR}"` can name any variable in the backend's environment.** The
  rig profile is changed only with the admin key (`PUT /api/rig`), and a
  reference takes effect at the next restart.

## Not covered here

VISCA, ATEM, mixer and EasyWorship recovery, and the PTZ driver's former
fallback from Digest to Basic on a 401, are in
[transport-recovery.md](transport-recovery.md). Left for the later parts of
the work order: the database migration, director inference, the setup
wizard's device list and effective-configuration view, and moving the camera
to the new subnet. Camera 1 is still on the old subnet and reachable
only while the production PC keeps its temporary address there.
