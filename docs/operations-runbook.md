# Operator runbook: reading the system and what to do when part of it fails

For the AV operator on a service day. Everything in this runbook is a read:
nothing here moves a camera, cuts, starts or stops the stream, changes the
mixer or changes a slide. Where a step does change something, it says so and
it is a step you take by hand.

The manual controls always work without the app: the switcher's own panel,
the PTZ joystick, the EasyWorship window and the mixing desk. If in doubt,
use them and sort the app out afterwards.

Addresses in this document are examples (`192.0.2.x`). Use your own rig's.

## Before the service (about 20 minutes)

1. Open the app and look at **System Status**.
2. Press **Check** on the row **Pre-service check (changes nothing)**.
3. Read the result against the tables below. Fix what is marked `fail`; decide
   about each `warn`.
4. Confirm the AI director mode is the one you intend. For a first service on
   a new version: **assisted** (you approve each action), automatic service
   start off.

From a terminal instead of the panel:

```powershell
$env:API_KEY = [System.Net.NetworkCredential]::new('', (Read-Host "API key" -AsSecureString)).Password
.\scripts\preflight.ps1
```

The key is typed into the prompt without being shown, not onto the command
line, so it is not kept in the command history. Exit code 0 is pass, 1 warnings, 2 a required
check failed, 3 the backend did not answer.

`.\scripts\preflight.ps1 -Deep` also asks the director's model for one short
answer. Use it before the service, not during: it uses the model for a few
seconds.

## Reading the panel

### The top line

| Chip | Meaning |
| --- | --- |
| `ready` | every component this room needs is really working |
| `degraded` | usable; something is limping or an optional part is down |
| `not_ready` | something this room needs is down, switched off or a mock. The red line under it says which and why |

A blue line **Mock in use, not the real equipment** lists components that are
answering from a simulator. A mock always "works". It is never evidence that
the device works.

### What the room can do

| Word | Meaning | What to do |
| --- | --- | --- |
| `available` | working, on the real equipment | nothing |
| `mock` | working against a simulator | fine for rehearsal without hardware; not for a service |
| `disabled` | switched off in the configuration | nothing, unless you expected it on |
| `degraded` | impaired, and sometimes not working at all (a missing model shows here); hover for the reason | see the component rows |
| `unavailable` | a part it needs is down | use the manual control for that function |

| Function | If it is not available |
| --- | --- |
| Manual control from the app | switch on the switcher's panel; move cameras with the joystick |
| Vision-based framing | the AI cannot see the stage; frame shots yourself |
| Audio-driven cues | song and speech cues will not advance on their own; advance by hand |
| Presentation (slides) | run slides in the EasyWorship window |
| Stream telemetry | the app cannot see stream health; watch the switcher's stream indicator and the platform's own page |
| Production memory | the AI works without history; nothing to do during a service |
| Advisory AI | no suggestions; direct the service yourself |

### Component rows

| Word | Meaning |
| --- | --- |
| `ok` | working. For the devices this is a real answer from the device; the Ollama row says only that a server is configured, and the AI Director row says whether the model answers |
| `mock` | a simulator |
| `off` | switched off in the configuration |
| `degraded` | impaired or not fully working; hover for the reason |
| `down` | not working |

"(optional)" after a name means this room does not need it to start. An
optional component that is down shows as `degraded` at the top, never
`not_ready`.

### Pre-service check results

| Word | Meaning |
| --- | --- |
| `pass` | checked against the real device and working |
| `warn` | usable with a caveat: a mock, still connecting, slower than the limit |
| `fail` | not working |
| `skip` | switched off, or not applicable on this rig |

The check ends by listing what it did not do. If you ever see a camera move
or a cut happen when you press **Check**, stop using it and report it: that
would be a fault.

## When something fails during a service

One failed part does not take the others down. The rows that go red are the
ones that failed. Take over that function by hand first, then look.

| Row | What you see | Take over by hand | Then check | It recovers by itself? |
| --- | --- | --- | --- | --- |
| ATEM switcher | `down`: "bridge running, no switcher session" or "bridge not answering"; tally and program not shown | switcher panel | switcher power and network cable; the bridge window is still open | yes, when the switcher or bridge is back |
| Cameras | `down` or "reachable, not verified" | joystick | camera power and network; the joystick still controls it | yes |
| Camera vision | `down` / `degraded`: no fresh frame | frame by eye; AI camera suggestions pause | camera network; the picture on the switcher is unaffected | yes, usually within a minute |
| EasyWorship | `down`; a slide press reports "not sent" | EasyWorship window | EasyWorship is open; pairing prompt answered | yes. A press that was not sent is **not** replayed when it returns |
| Mixer meters | `down` or "meters stale" | advance cues by hand; AI cuts on audio pause | the meter companion app; the desk's USB cable | yes |
| USB audio | `degraded`: fell back to meters | nothing needed for the room sound; transcripts stop | USB cable to the desk | yes, after the cable is back |
| Ollama / AI Director | `degraded`: "Ollama not answering", "model warming up", "approval-only" | direct the service yourself | the Ollama machine is on and awake | yes |
| Livestream | `degraded` / critical alert | follow [livestream-health.md](livestream-health.md) | internet, stream key, platform page | depends on the cause |
| Database / Production memory | `down` / `degraded` | nothing; the service does not need it | after the service | yes |

What the app will not do while a part is down:

- It will not report a switch, a camera move or a slide change as done when
  it could not confirm the command was sent.
- It will not treat a camera with no picture as an empty stage.
- It will not start, stop or restart the stream or the recording.
- It will not replay a command that failed when the device comes back.

If the AI director panel shows "Not carried out: did not complete ...", the
command failed. The device may or may not have acted on it (a switch can be
sent and then fail to read back), so look at the device before approving the
same thing again. The app does not retry it.

## Finding out what happened afterwards

- **Failures and recoveries since the app started:**
  `GET /system/health/events` (key required). Each failure has one id shared
  by its first-failure, sustained-failure and recovery entries, with how long
  it lasted and how many times the link retried.
- **The log:** search for `Component failing` and `Component recovered`.
- Stream incidents: `GET /atem/stream/incidents`.
- AI decisions and what was approved: the Review panel.

None of these hold passwords, keys, pictures, audio or transcripts. If you
copy a log to someone, still read it first.

## Rehearsing without the equipment

The app runs with every device simulated. This is how to try a new version,
train an operator or rehearse a failure without touching the sanctuary.

In `.env` on a machine that is **not** the production PC:

```dotenv
ENABLE_MOCK_ATEM=true
ATEM_AUTO_DETECT=false
ENABLE_MOCK_MIXER=true
ENABLE_MOCK_EASYWORSHIP=true
VISION_ENABLED=false
AI_DIRECTOR_MODE=assisted
SERVICE_AUTO_START_ENABLED=false
```

and in the rig profile give each camera `driver: mock`. Leave out
`readiness.required`, or expect `not_ready`: a required component running as
a mock is reported as not ready, on purpose.

In this mode:

- The top line lists the mocks, cameras included. The pre-service check gives
  `warn`, not `pass`, for each mocked device, checks nothing on the mock
  switcher's made-up stream settings, and sends nothing to the network for
  them.
- **Rehearsal** (the Rehearsal panel, or `POST /director/rehearsal/start`)
  replays a recorded service through a private copy of the AI director.
  Its actions are recorded, never sent to a device. It refuses to start
  unless every mock switch is on.
- With the mock switcher, `POST /atem/stream/simulate-fault` rehearses a
  livestream failure.

A pass in mock mode says the software works. It says nothing about the
cameras, the switcher, the desk or the network.

## Testing a real failure

Pulling a cable, powering off a device or stopping a program is a physical
test. Do it only:

- in a window the AV operator has agreed to, off air, with nobody relying on
  the stream;
- with the manual controls staffed for the whole test;
- one failure at a time, restoring it before the next;
- writing down what happened against the check's number in
  [deployment-rollback.md](deployment-rollback.md#on-site-acceptance-tracker).

Never leave a failure test running unattended, and never run one during a
service. The app does not run these tests itself and has no button for them.

## What this runbook does not cover

- Changing the camera's or joystick's network address, the router or the
  switch. That is a separate on-site task with its own rollback; see
  [deployment-rollback.md](deployment-rollback.md#network-migration).
- Installing or updating the app: [install-windows.md](install-windows.md)
  and [deployment-rollback.md](deployment-rollback.md).
- Changing mixer routing or processing. The app never does, and nothing here
  asks you to.
