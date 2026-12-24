# Deployment, rollback and on-site acceptance

How the changes of work order WO-CD-2026-12-22 (parts 1 to 4) get from the
repository onto the production PC, how to go back, and which tests are still
to be done on site. The code does none of this by itself: every step here is
taken by a person, with the AV operator present for anything that touches the
sanctuary equipment.

Nothing in the repository has been deployed, and nothing on the production
PC, the cameras, the switcher, the mixer, the router or the network switch was
changed by this work. The on-site tests in the tracker at the end are
**pending**, not done.

Addresses in this document are examples (`192.0.2.x`, `198.51.100.x`).

## What each part changes on the production PC

| Part | Needs on the PC | Document |
| --- | --- | --- |
| 1 Camera vision capture | `CAMERA_1_RTSP_URL` and credentials in `.env`; `VISION_CAMERA_SOURCE` | [vision-capture.md](vision-capture.md) |
| 2 Transport recovery | optional pins (`ATEM_RESOLVE_MAC`, EasyWorship host and port, VISCA framing) | [transport-recovery.md](transport-recovery.md) |
| 3 Memory database and inference | pgvector on the PostgreSQL server, then the migration; model tag and deadline | [memory-database.md](memory-database.md), [ai-director.md](ai-director.md#inference-reliability-wo-ai) |
| 4 Operations readiness | nothing required; optional `readiness.required` in `rig.yaml` | [operations-readiness.md](operations-readiness.md) |

No part changes a setting on a device. Part 3's migration is the only change
to stored data, and it is additive.

## 1. Before touching the production PC

Record these, on paper or in a private note. Do not upload any of them.

| Record | How |
| --- | --- |
| Deployed commit | `git rev-parse HEAD` in the install folder |
| Python dependencies as installed | `pip freeze > deployed-requirements.txt` in the backend's environment |
| Frontend dependencies | the `frontend/package-lock.json` of that commit |
| Private configuration | copy `.env` and `rig.yaml` to a folder outside the repository. They hold credentials: keep them on the PC or on an encrypted drive, never in a ticket, chat, email or pull request |
| Database | `pg_dump` in custom format and the restore check in [memory-database.md](memory-database.md#backup-and-restore-check), when part 3's migration will be run |
| Bridge build | keep a copy of the working `atem-bridge` build folder; note the Desktop Video and ATEM software versions |
| Manual procedure | confirm the operator can run a whole service from the switcher panel, the joystick, EasyWorship and the desk with the app closed |
| Baseline | a pre-service check and a CPU and memory reading from the current version, to compare against |

Do the development and testing on a branch and a machine that is not the
production PC.

## 2. Validate without the equipment

1. Run the automated suites (see *Tests* in each document). Every test is
   hardware-free; the tests that need a real PostgreSQL are opt-in and use
   disposable containers.
2. Start the new version in mock mode on a development machine
   ([operations-runbook.md](operations-runbook.md#rehearsing-without-the-equipment)).
   The pre-service check should give warnings for the mocks and no failure.
3. Replay a recorded service in **Rehearsal** and read the decisions.
4. Add a new setting to `.env`, the rig profile or the setup wizard only when
   the installed version reads it. The settings each part reads are listed in
   its document; `.env.example` and `rig.example.yaml` in the same commit show
   them.

## 3. Controlled deployment, with the AV operator

Agree a window with the operator: off air, nobody relying on the stream,
manual controls staffed.

1. Stop the app. Take the records of step 1 if not already taken.
2. Update the code to the published version. Install dependencies. Rebuild
   the frontend. Do not rebuild the bridge unless its own notes say to.
3. In `.env`: `SERVICE_AUTO_START_ENABLED=false`, `AI_DIRECTOR_MODE=assisted`.
   Add only the keys the part's document lists.
4. If part 3's migration is due: follow
   [memory-database.md](memory-database.md#running-the-migration) with the
   backend stopped.
5. Start the app. Run the pre-service check
   (`.\scripts\preflight.ps1`) and keep the output.
6. **Soak for 30 minutes**, off air, and verify by eye as well as on the
   panel:

   | Verify | Pass when |
   | --- | --- |
   | Camera image | the vision row is `ok`; the frame is fresh (age at or below 2 s for 95% of samples, about one frame a second) |
   | Camera recovery | after a deliberate interruption, frames return within 60 s without a restart |
   | Joystick and PTZ | the joystick works throughout; a spare preset recalls once |
   | Switcher | program and preview in the app follow the switcher panel |
   | Stream | the switcher's stream health and the app's livestream row agree; an existing stream was not touched |
   | Audio | every mapped channel shows as available; the default microphone was never opened |
   | EasyWorship | a next, previous and jump each read back as confirmed and match the screen |
   | Database | `database` is `ok`; `memory` is `ok` after the migration |
   | Model | the director's p95 latency is inside the deadline (`.\scripts\preflight.ps1 -Deep`, and the benchmark in [ai-director.md](ai-director.md#choosing-the-deadline)) |
   | Load | sustained CPU under 70% and RAM under 80% (provisional guides; compare with the baseline) |
   | Log | no password, key or `Authorization` value |

7. Run the checks in the tracker below that the window allows. Record each.
8. Leave `assisted` mode and automatic start off until the operator has run
   at least one full rehearsal on the new version and signed below.

## 4. Rollback

Go back when a regression shows, without waiting to diagnose it on site.

1. Stop the app.
2. If a `readiness` section was added to `rig.yaml`, remove it (older versions
   reject sections they do not know). Put back the saved `.env` if keys were
   changed; keys that only the new version reads can stay, older versions
   ignore them.
3. Check out the recorded commit. Reinstall dependencies from the recorded
   list. Rebuild the frontend. Put back the saved bridge build only if the
   bridge was rebuilt.
4. Start the app and run the pre-service check that version has.

Database:

- Part 3's migration only adds tables, nullable columns and indexes. The
  previous version ignores them. **Do not downgrade the schema or drop the
  extension to roll back.**
- Restoring the dump is for when the data itself is in doubt. It replaces
  everything recorded since the dump was taken. Rehearse the restore into a
  scratch database first, as in [memory-database.md](memory-database.md).

Camera source:

- The RTSP and snapshot providers are independent, and the mode can be
  switched with `VISION_CAMERA_SOURCE` and a restart.
- For Camera 1, switching back to the snapshot source restores a source that
  is known to return no image. Use it to isolate a problem, not as a working
  fallback. The working fallback for vision is the operator's eyes.

Network: not part of an application rollback. See the next section.

## Network migration

Moving the camera and the joystick to another subnet is a separate on-site
operations task. The app does not do it, has no button for it, and must not
be given one. Nothing in this repository changes a device's address, a DHCP
setting, a route, or the router or switch configuration.

What is true today, as the work order records it: the camera sits on the old
subnet and is reached through a temporary arrangement (DHCP and static
addressing side by side, a scheduled rollback task, and the laptop staying
on). That is fragile, and it is the operator's to retire.

When it is done, by the operator, in an agreed window:

1. Prefer a DHCP reservation the router supports, or a static address
   explicitly excluded from the DHCP pool. Check the pool and check for
   conflicts first. **No address proposed in any document is guaranteed to be
   free.**
2. Move the camera and the joystick together. Update the joystick's target.
3. Update the camera's address in `rig.yaml` or `.env`, restart the app, and
   run the pre-service check: the `network` group says whether this PC has an
   address on the camera's network, the `ptz` and `vision` groups whether the
   camera answers.
4. Verify control locally and remotely: joystick, a spare preset, the image.
5. Only after it has run steadily, remove the temporary address and the
   scheduled task.
6. Keep the old settings written down until then. Network rollback is the
   operator's procedure, separate from the application's.

## Credentials

A private `.env` was shared earlier in this work. Treat every secret that was
in it as exposed, whatever has happened since:

- the app's API keys (operator, admin, agent),
- the database password,
- the camera's HTTP and RTSP passwords,
- JWT or application signing keys,
- any streaming or third-party key it held.

Rotate them as a separate, coordinated task: change each on the device or
service, update `.env` on the production PC, update every client that holds
the old value (the operator's browser, the EasyWorship agent, any script),
restart, and run the pre-service check. `scripts/generate_secrets.py` fills
empty app keys with new random values (it keeps a value that is already set,
so clear the old one first). Do not put the new values in a ticket, a chat, an
email or a pull request.

The app's own guardrails stay on through all of this: the strict startup
check for missing or placeholder secrets, API-key authorization on every
route outside `/health/`, operator confirmation for fixes, off-air staging of
camera moves, event de-duplication and the voice alert policy. None was
relaxed by this work order, and none should be relaxed to make a deployment
easier.

No part of this work order adds face or voice identification, or keeps more
of either. Identity features stay as the church has authorized them.

## Definition of done

| Condition | State |
| --- | --- |
| Acceptance tests attached to each pull request | done for the automated tests of parts 1 to 4 |
| No secret in code, tests, documents or logs | checked in each pull request's review; test I05 for the diagnostics |
| No unapproved hardware change | none made; the code changes no device setting |
| Readiness reflects the real inputs | by test on mocks and fakes; **on site: pending** |
| Failed inputs do not authorize actions | by test (I04 and the transport tests); **on site: pending** |
| Camera 1 receives fresh frames continuously and recovers | by test against a fake stream; **on site: pending** (H1 to H7) |
| On-site tests tracked, not marked done | the tracker below |
| Residual risks recorded | *Known limits* in each document |
| Operator sign-off | **pending** |

## On-site acceptance tracker

Every line is to be run by or with the AV operator, off air, in an agreed
window, with manual control available. Fill in the result and date. A line
that has not been run stays `pending`; do not mark it from a test on mocks.

The check definitions are in the linked documents; this table is the one
place that says whether each has been run.

| Checks | What they cover | Defined in | Status |
| --- | --- | --- | --- |
| H1 to H4 | RTSP substream starts, 30-minute run at about 1 fps, frame age, real latency | [vision-capture.md](vision-capture.md#hardware-acceptance-checklist) | pending |
| H5 to H7 | network pulled for 30 s and restored: degraded, recovery within 60 s, program output and joystick unaffected | same | pending |
| H8 to H11 | one RTSP client, load, no credential in the log, clean stop | same | pending |
| P1 to P5 | PTZ link verified without moving the camera, preset recall, joystick stop, reconnect, log | [transport-recovery.md](transport-recovery.md#hardware-acceptance-checklist) | pending |
| A1 to A5 | switcher power and bridge loss shown as disconnected, reconnect, no stream command sent | same | pending |
| M1 to M4 | meter companion and USB loss, no cue fired in the gap, correct device opened | same | pending |
| E1 to E7 | EasyWorship pairing, confirmed commands, no replay after reconnect | same | pending |
| D1 to D10 | pgvector install, backup and restore check, migration, rollback rehearsal | [memory-database.md](memory-database.md#on-site-checklist) (steps 1 to 10) | pending |
| L1 to L9 | model tag, warm-up, benchmark p50 and p95, deadline choice, Ollama outage, stale decision | [ai-director.md](ai-director.md#on-site-checklist-inference) (steps 1 to 9) | pending |
| O1 | pre-service check on the real rig: every required check passes, none passes on a mock | [operations-readiness.md](operations-readiness.md#pre-service-check) | pending |
| O2 | `readiness.required` set for this room; the panel reads `ready` only with the real equipment up | [operations-readiness.md](operations-readiness.md#required-and-optional-components) | pending |
| O3 | during A1, M1 and E4: only the failed row and its function change; the others stay working; one `first_failure` and one `recovery` per failure | [operations-readiness.md](operations-readiness.md#health-events) | pending |
| O4 | pressing **Check** during rehearsal: no camera moves, no cut, the stream state does not change | [operations-runbook.md](operations-runbook.md#pre-service-check-results) | pending |
| O5 | 30-minute soak of step 3 with CPU, memory and frame-age readings recorded | this document, step 3 | pending |
| N1 | camera and joystick network migration, and removal of the temporary address and task | this document, *Network migration* | pending (operator task) |
| C1 | rotation of the exposed credentials | this document, *Credentials* | pending (operator task) |

### Sign-off

| | Name | Date | Notes and residual risks accepted |
| --- | --- | --- | --- |
| AV operator | | | |
| Technical owner | | | |
