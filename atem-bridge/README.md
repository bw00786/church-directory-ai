# ATEM Native Bridge

A Windows-native C++ bridge for the Blackmagic ATEM Mini Pro ISO using the official Blackmagic Switchers SDK.

## Overview

This bridge encapsulates all Blackmagic SDK functionality and exposes a simple HTTP API for the FastAPI backend.

The bridge:
- Initializes COM correctly
- Creates connections to ATEM devices
- Manages ATEM state
- Handles callbacks
- Provides HTTP API on localhost:8090
- Maintains thread-safe state

## Prerequisites

- Visual Studio 2022 (or later) with C++17 support and the Windows SDK (provides `midl.exe`)
- CMake 3.20+
- Internet access at configure time (dependencies are fetched automatically)
- Windows 11

## SDK Interface

The Blackmagic Switchers SDK interface definition (`BMDSwitcherAPI.idl`) is
vendored under `include/include/`. During the build, `midl.exe` compiles it
into `BMDSwitcherAPI.h` in the build directory — there is no separate SDK
download or import library to install. The bridge talks to the ATEM purely
over COM, so it only requires the SDK's runtime to be present on the machine
(installed with Blackmagic ATEM Switcher software).

**The runtime version must match the vendored IDL (SDK 10.4).** Each SDK
release uses different COM class IDs, so a mismatched runtime (for example
ATEM Switchers 9.8.3) makes `POST /connect` fail with `Failed to create switcher
discovery instance`. To target an older runtime, rebuild against the matching
`Legacy/BMDSwitcherAPI_v*.idl` from the SDK instead.

## Dependencies

These are fetched automatically by CMake (`FetchContent`) — no manual install:

- [`cpp-httplib`](https://github.com/yhirose/cpp-httplib) — HTTP server
- [`nlohmann/json`](https://github.com/nlohmann/json) — JSON serialization

## Building

**Recommended:** run `..\scripts\rebuild-atem-bridge.ps1` (or double-click
`scripts\rebuild-atem-bridge.cmd`) on the Windows 11 PC. It:

- finds Visual Studio 2022+ or Build Tools with the C++ tools and loads its
  developer environment;
- checks CMake, Git and the installed ATEM Switchers software version;
- stops a running bridge, asking first if the ATEM is on air;
- builds Release, then restarts the bridge and checks `/health`,
  `/stream/diagnostics` and the ATEM connection.

It writes a transcript to `logs\rebuild-atem-bridge-*.log`.

| Option | Effect |
|---|---|
| `-Clean` | Delete `build\` and rebuild from scratch (after a Visual Studio upgrade, or on a CMake cache/generator error) |
| `-InstallPrereqs` | Install missing VS Build Tools (C++ workload), CMake or Git with winget |
| `-NoRestart` | Build only |
| `-Force` | Don't ask before stopping the bridge while on air |
| `-ExpectedAtemVersion` | ATEM Switchers version the SDK interface matches (default `10.4`; mismatch is a warning) |

To build manually instead, use a **Visual Studio Developer Command Prompt** so `midl.exe` and the
compiler are on `PATH`:

```bash
cmake -S . -B build
cmake --build build --config Release
```

## Running

```bash
.\build\bin\Release\atem-bridge.exe
```

The bridge listens on `http://127.0.0.1:8090`.

### Environment variables

| Variable            | Default          | Description                                  |
| ------------------- | ---------------- | -------------------------------------------- |
| `ATEM_BRIDGE_PORT`  | `8090`           | HTTP listen port                             |
| `ATEM_IP`           | `192.168.30.20`  | ATEM address used when auto-connecting       |
| `ATEM_AUTO_CONNECT` | `0`              | Set to `1` to connect at startup             |
| `LOG_LEVEL`         | `INFO`           | `DEBUG`, `INFO`, `WARN`, or `ERROR`          |

By default the bridge starts the HTTP server and waits for the backend to call
`POST /connect`. Set `ATEM_AUTO_CONNECT=1` to connect immediately at startup.

## API Endpoints

| Method | Path             | Description                          |
| ------ | ---------------- | ------------------------------------ |
| GET    | `/health`        | Liveness check                       |
| GET    | `/status`        | Full ATEM state (+ `last_change`, per-input tally, `capabilities`) |
| GET    | `/inputs`        | Enumerated external inputs           |
| POST   | `/connect`       | Connect (`{"atem_ip": "..."}`)        |
| POST   | `/disconnect`    | Disconnect                           |
| POST   | `/program`       | Set program (`{"input_id": N}`)       |
| POST   | `/preview`       | Set preview (`{"input_id": N}`)       |
| POST   | `/cut`           | Cut transition                       |
| POST   | `/auto`          | Auto transition                      |
| GET    | `/stream/status` | Streaming state                      |
| GET    | `/stream/diagnostics` | Read-only RTMP telemetry: state/error, cache (0-1), bitrate (bps), duration (frames), timecode, service, ingest host, `key_configured` (never the key), recent status transitions. See `docs/livestream-health.md` |
| POST   | `/stream/start`  | Start streaming                      |
| POST   | `/stream/stop`   | Stop streaming                       |
| GET    | `/record/status` | Recording state                      |
| POST   | `/record/start`  | Start recording                      |
| POST   | `/record/stop`   | Stop recording                       |

See [../docs/atem.md](../docs/atem.md) for full API documentation.

`GET /status` also reports:

- `last_change` — Unix time of the last SDK callback that changed cached
  state (`0` until the first change). If it stops advancing while the
  switcher is in use, the SDK callbacks have gone quiet; restart the bridge.
- `inputs[].program_tally` / `inputs[].preview_tally` — live tally from the
  SDK (`IsProgramTallied` / `IsPreviewTallied`), refreshed by per-input
  callbacks.
- `capabilities` — `{"audio_mute": false, "tally": true, "last_change": true}`.
  The backend checks these before calling optional endpoints.

## Known gaps

- **No audio control.** There are no `/audio/*` endpoints; Fairlight mute
  requires `IBMDSwitcherFairlightAudioMixer` / `...Input` / `...Source`
  (`SetMixOption`/`SetFaderGain`) and is not implemented. The backend reports
  mic mute as unsupported (`capabilities.audio_mute == false`).
- **`inputs[].connected` is not signal presence.** The Switchers SDK offers no
  per-input "signal present" query, so `connected` means the switcher
  reports the port; use tally for what is actually on air.
- **No push channel.** State changes are cached and served on poll; the
  backend polls `/status` every `ATEM_POLL_SECONDS` (default 1 s). A
  WebSocket/SSE feed would cut cut-detection latency further.
- **Compiled in CI, not hardware-tested.** CI builds the bridge on a hosted
  Windows runner with `scripts/rebuild-atem-bridge.ps1 -NoRestart` and checks its
  HTTP API (`/health`, `/status` capabilities, `/stream/diagnostics`). The
  runner has no ATEM or ATEM Switchers runtime, so SDK behaviour is still
  verified only on the production PC.

## Architecture

The bridge consists of:
- `atem_controller.cpp` — ATEM connection and state management (COM/SDK)
- `atem_callbacks.cpp` — SDK callback handlers that refresh cached state
- `http_server.cpp` — HTTP API server (cpp-httplib)
- `main.cpp` — startup, signal handling, graceful shutdown

> **Note:** SDK access is guarded by `#ifdef _WIN32`. On non-Windows platforms
> the project still compiles (the HTTP server runs), but connection attempts
> return an error — useful for editing and inspection off-Windows.

## State Management

The bridge maintains:
- Current program input
- Current preview input
- All ATEM inputs and their status
- Streaming state
- Recording state
- Transition state
- Recent RTMP status transitions (last 50, for `/stream/diagnostics`)

State is updated via SDK callbacks and cached for HTTP responses. Stream
telemetry (cache, bitrate, duration, timecode) is read from the SDK on each
`/stream/diagnostics` request, which also calls `RequestDuration()` so the next
request sees the timer advance. Those frequent telemetry callbacks do not
update `last_change`.

## Thread Safety

All ATEM operations are serialized through a command queue to ensure:
- No concurrent SDK calls
- Consistent state
- Safe WebSocket broadcasting

## Logging

Logs are written to:
- `console` — for debugging
- `atem-bridge.log` — persistent file logging

Set environment variable `LOG_LEVEL=DEBUG` for verbose logging.

## Troubleshooting

### ATEM Not Found

1. Verify ATEM IP matches configuration
2. Check network connectivity
3. Ensure ATEM is powered on and booted
4. Check Windows Firewall

### Failed to create switcher discovery instance

The installed ATEM Switchers runtime doesn't match the SDK this bridge was built
against (see [SDK Interface](#sdk-interface)). Install the matching version and restart the bridge.

### HTTP Server Not Starting

1. Verify port 8090 is not in use
2. Check for permission errors
3. Verify SDK libraries are loaded correctly

### State Inconsistency

1. Check ATEM network connection
2. Review logs for SDK errors
3. Restart bridge if necessary
