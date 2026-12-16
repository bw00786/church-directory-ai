# ATEM Integration Guide

## Overview

The ATEM integration architecture uses a **native C++ bridge** to abstract the Blackmagic SDK from the FastAPI application.

```
FastAPI
  ↓ HTTP (localhost:8090)
C++ ATEM Bridge
  ↓ COM / Blackmagic SDK
ATEM Mini Pro ISO
  ↓ Ethernet (192.168.30.20)
Physical ATEM Hardware
```

## ATEM Bridge (C++)

The C++ bridge:
- Encapsulates all Blackmagic SDK code
- Provides a simple HTTP API
- Manages ATEM connection state
- Handles callbacks and state changes
- Operates independently of Python/FastAPI

### Bridge HTTP API

Default: `http://127.0.0.1:8090`

#### Connection

```http
GET /health
Response: { "ok": true }

GET /status
Response:
{
  "connected": true,
  "program_input": 2,
  "preview_input": 3,
  "streaming": false,
  "recording": false,
  "inputs": [
    {"id": 0, "name": "Pastor", "connected": true},
    {"id": 1, "name": "Congregation", "connected": true},
    {"id": 2, "name": "Wide Shot", "connected": true},
    {"id": 3, "name": "Piano", "connected": true}
  ]
}

POST /connect
Body: { "atem_ip": "192.168.30.20" }
Response: { "ok": true } or error

POST /disconnect
Response: { "ok": true }
```

#### ATEM Control

```http
POST /program
Body: { "input_id": 2 }
Response: { "ok": true, "program_input": 2 }

POST /preview
Body: { "input_id": 3 }
Response: { "ok": true, "preview_input": 3 }

POST /cut
Response: { "ok": true }

POST /auto
Response: { "ok": true }
```

#### Streaming & Recording

```http
GET /stream/status
Response: { "streaming": true }

GET /stream/diagnostics
Response: {
  "supported": true, "sdk_connected": true, "is_streaming": true,
  "state": "streaming", "error": "none",
  "cache_used": 0.02, "encoding_bitrate_bps": 4000000,
  "duration_frames": 18000, "timecode": "00:10:00:00",
  "service_name": "Restream.io", "url_host": "live.restream.io",
  "key_configured": true,
  "video_bitrate_low_bps": 3000000, "video_bitrate_high_bps": 6000000,
  "can_stream_rtmps": true, "last_status_change": 1797274300,
  "timestamp": 1797274900,
  "recent_events": [{ "timestamp": 1797274300, "state": "streaming", "error": "none" }]
}
# Read-only telemetry for the livestream health monitor (docs/livestream-health.md).
# The stream key is never returned, and only the host part of the RTMP URL is.

POST /stream/start
Response: { "ok": true }

POST /stream/stop
Response: { "ok": true }

GET /record/status
Response: { "recording": true }

POST /record/start
Response: { "ok": true }

POST /record/stop
Response: { "ok": true }
```

## FastAPI ATEM Service

The `AtemService` in Python:
- Communicates via HTTP to the C++ bridge
- Never uses SDK directly
- Validates commands
- Verifies state changes
- Handles reconnection

### Architecture

```python
class AtemService:
    async def connect(atem_ip: str = None):
        """Connect to ATEM via bridge"""
    
    async def disconnect():
        """Disconnect"""
    
    async def is_connected() -> bool:
        """Check connection status"""
    
    async def get_state() -> AtemState:
        """Get current ATEM state"""
    
    async def set_program(input_id: int) -> AtemState:
        """Switch program to camera"""
    
    async def set_preview(input_id: int) -> AtemState:
        """Set preview camera"""
    
    async def cut() -> AtemState:
        """Execute cut transition"""
    
    async def auto() -> AtemState:
        """Execute auto transition"""
    
    async def start_stream() -> bool:
        """Start streaming"""
    
    async def stop_stream() -> bool:
        """Stop streaming"""
    
    async def start_recording() -> bool:
        """Start recording"""
    
    async def stop_recording() -> bool:
        """Stop recording"""
```

### Polling and events

The service polls the bridge every `ATEM_POLL_SECONDS` (default 1 s) and
publishes `PROGRAM_CHANGED` / `PREVIEW_CHANGED` on the event bus whenever a poll
differs from the last one, with `previous_input`, `source: "poll"` and
`commanded` (true when this backend issued the matching command within 5 s,
false for a panel press). `ATEM_CONNECTION_CHANGED` fires on every
connect/disconnect transition. These are the inputs for the AI director's
context sync and the operator shot recorder.

**AUTO transitions.** `auto()` polls `transition_in_progress` (every 0.1 s,
capped at 3 s) and returns as soon as the switcher reports the transition
finished, so slow and fast transition rates both verify correctly.

**Undo last cut.** `POST /atem/program/undo` cuts program back to the input
that was live before the most recent change (human or AI), using the polled
program history; a second undo redoes. The operator panel exposes it as the
**Undo** button next to Cut/Auto. Returns 409 when there is nothing to undo.

**Mic mute.** The C++ bridge has no `/audio/*` endpoints yet. The service checks
`/status.capabilities.audio_mute` (or remembers a 404) and raises
`AtemFeatureUnsupported`, which the API maps to HTTP 501 with a clear message.
The mock ATEM supports it. `/status` also carries per-input `program_tally` /
`preview_tally`, `last_change` (Unix time of the last SDK callback) and
`capabilities`.

**Livestream telemetry.** The livestream health monitor reads
`GET /stream/diagnostics` from the bridge every 2 s through
`AtemService.get_stream_telemetry()`. An older bridge without the endpoint
raises `AtemFeatureUnsupported`, and the **Livestream** health row asks for a
bridge rebuild. Backend routes: `GET /atem/troubleshoot` (layered diagnosis
with next steps, also the assistant's `troubleshoot_atem` tool),
`GET /atem/stream/diagnostics`,
`GET /atem/stream/incidents`, `POST /atem/stream/preflight` and the mock-only
`POST /atem/stream/simulate-fault`. See [livestream-health.md](livestream-health.md).

### State Verification

After every command, the service:

1. Sends command to bridge
2. Reads new ATEM state
3. Verifies expected change occurred
4. Returns result to caller

Example:

```python
async def set_program(self, input_id: int) -> AtemState:
    # Validate input
    if not await self.is_valid_input(input_id):
        raise ValueError(f"Invalid input: {input_id}")
    
    # Send command
    response = await self.bridge_client.post("/program", {
        "input_id": input_id
    })
    
    if not response["ok"]:
        raise RuntimeError(f"Failed to set program: {response.get('error')}")
    
    # Verify state changed
    state = await self.get_state()
    if state.program_input != input_id:
        raise RuntimeError("Program verification failed")
    
    return state
```

## ATEM State Model

```python
class AtemInput(BaseModel):
    id: int
    name: str
    short_name: str
    type: str  # "HDMI", "Component", "Composite", etc.
    connected: bool

class AtemState(BaseModel):
    connected: bool
    program_input: int
    preview_input: int
    streaming: bool
    recording: bool
    inputs: List[AtemInput]
    transition_in_progress: bool
    timestamp: datetime
```

## Input Mapping

The ATEM SDK uses **internal IDs** that don't always correspond to HDMI numbers.

**Critical:** Always discover input IDs from ATEM.

```python
# ❌ WRONG
switcher.set_program_input(2)  # Assumes HDMI 2 = ID 2

# ✅ CORRECT
inputs = await atem_service.get_inputs()
pastor_camera = next(i for i in inputs if i.name == "Pastor")
await atem_service.set_program(pastor_camera.id)
```

The frontend displays **human-friendly names**, but internally uses **SDK IDs**.

## Configuration

In `.env`:

```
ATEM_IP=192.168.30.20
ATEM_BRIDGE_HOST=127.0.0.1
ATEM_BRIDGE_PORT=8090
STREAM_HEALTH_ENABLED=true        # livestream monitor (docs/livestream-health.md)
NETWORK_GATEWAY_IP=192.168.4.1    # church router, for stream-failure diagnosis
```

## Error Handling

### Connection Failures

If the bridge cannot connect to ATEM:

```
AtemService.connect() → Bridge returns 503
FastAPI returns 503 Service Unavailable
Frontend shows "ATEM OFFLINE"
```

The system automatically retries every 5 seconds.

### Command Verification Failures

If a command is sent but verification fails:

```
set_program(2)
  ↓
ATEM accepts command
  ↓
Backend reads state
  ↓
program_input still == 1
  ↓
RuntimeError: "Program verification failed"
  ↓
Frontend shows error: "Failed to switch camera"
```

### Transient Failures

If ATEM temporarily disconnects:

```
Connection Lost
  ↓
AtemService detects disconnect
  ↓
Publishes WebSocket: {"event": "atem_disconnected"}
  ↓
Autonomous actions pause
  ↓
Connection attempts resume
  ↓
Connection succeeds
  ↓
State refresh
  ↓
Publishes WebSocket: {"event": "atem_connected"}
  ↓
Autonomous actions resume (if enabled)
```

## Streaming & Recording Support

Streaming and recording availability depends on the ATEM model and firmware.

The ATEM Mini Pro ISO supports:
- Streaming to RTMP service
- Recording to USB storage (physical)

**Policy:** By default, AI cannot autonomously start/stop stream or recording.

```env
AUTONOMOUS_STREAM_START=false
AUTONOMOUS_STREAM_STOP=false
AUTONOMOUS_RECORDING=false
```

If enabled, the policy engine still enforces cooldowns and prevents rapid toggling.

**Stream health.** The ATEM can report ON AIR while nothing reaches viewers:
the stream timer stays frozen and the cache fills. The livestream health monitor
alerts on that ([livestream-health.md](livestream-health.md)), and the
pre-service stream check catches an empty stream key.

## Testing

### Mock ATEM

For development without hardware, use the MockAtemClient:

```python
from app.atem.mock import MockAtemClient

mock = MockAtemClient()
state = await mock.get_state()
assert state.program_input == 1   # real ATEM Mini ids: HDMI 1-4 -> 1-4, 0 is Black

await mock.set_program(2)
state = await mock.get_state()
assert state.program_input == 2
```

The mock uses the real ATEM Mini SDK input ids, matching `ATEM_CAMERA1_INPUT=1`
/ `ATEM_CAMERA2_INPUT=2`; CUT/AUTO swap program and preview like the switcher,
and `auto_transition_polls` keeps `transition_in_progress` set for N polls so
transition handling can be tested.

### Hardware Tests

Real ATEM tests are marked with `@pytest.mark.hardware`:

```bash
# Skip hardware tests
pytest -m "not hardware"

# Run only hardware tests
pytest -m hardware
```

## Deployment

For Windows production setup, see [deployment-windows.md](deployment-windows.md).

## Troubleshooting

### ATEM Not Found

Start with `GET /atem/troubleshoot`, or ask the assistant to troubleshoot the
ATEM. It reports whether the bridge is running, the bridge's last connect error,
whether the ATEM answers ping, and which address was tried. If the ATEM took a
new DHCP address, confirm the assistant's `request_atem_reconnect` with
`rescan_address=true`. Manual checks:

1. Check ATEM IP in `.env`
2. Verify network connectivity: `ping 192.168.30.20`
3. Ensure ATEM is powered on and booted
4. Check Windows firewall

### ON AIR but Viewers See Nothing

The **Livestream** row or headset reports a stalled stream: timer at
00:00:00, cache rising.

1. Read the diagnosis (`GET /atem/stream/diagnostics` or the System Status
   tooltip). `ATEM_OUTBOUND_FAILURE` means the PC reaches the internet and the
   streaming server but the ATEM's stream does not get out.
2. Stop the stream, check the ATEM's network settings, then power-cycle the ATEM.
3. Confirm the stream key is still set (a power cycle has wiped it), then
   **File > Save Startup State** in ATEM Software Control.
4. Run the pre-service stream check, then start the stream and watch the timer.

### Bridge HTTP Failures

```bash
# Test bridge directly
curl http://127.0.0.1:8090/health

# Should return
{"ok": true}
```

### Verification Failures

1. Check ATEM is fully responsive
2. Verify input IDs are correct
3. Check for interference/network issues
4. Restart ATEM bridge

### State Out of Sync

If frontend state doesn't match ATEM:

1. Refresh page (reads current state)
2. Check bridge logs for errors
3. Verify network connectivity
4. Restart bridge if necessary

## Next Steps

When implementation begins:
1. Inspect Blackmagic SDK headers for exact method names
2. Implement C++ bridge connection/disconnection
3. Implement state callbacks
4. Test with real ATEM hardware
