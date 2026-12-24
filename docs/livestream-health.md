# Livestream health monitoring

The livestream health monitor watches the ATEM's RTMP stream and alerts the
operator when the stream is failing even though the ATEM still shows ON AIR.
Alerts appear in the operator UI (banner, toasts, tab title, optional desktop
notifications, Livestream panel) and, if enabled, on the voice headset. The
UI alerts work for operators who aren't wearing the headset.

## Why it exists

In December 2026 the ATEM Mini Pro ISO showed ON AIR while its streaming timer
sat at 00:00:00 and its cache climbed to 100%. The church internet, the router
and DNS all worked from the production PC. A power cycle of the ATEM fixed it,
but the power cycle also wiped the stream key.

The old `STREAM_FAILURE` alert fires only when `streaming` flips from true to
false. That never happened, so nothing alerted. The monitor watches the cache
and the on-air timer instead.

## How it works

```
ATEM ──SDK──> atem-bridge  GET /stream/diagnostics   (C++, read-only)
                  │
                  ▼
backend  app/diagnostics/monitor.py   polls every 2 s
         app/diagnostics/stream_health.py   deterministic rules + diagnosis
         app/diagnostics/network.py   router / DNS / ingest / ATEM probes from this PC
                  │
                  ├── GET /atem/stream/diagnostics (polled every 2 s) → UI banner, toasts,
                  │       tab title, desktop notifications, Livestream panel
                  ├── event_bus: LIVESTREAM_WARNING / _CRITICAL / _RECOVERED → headset voice
                  ├── GET /health/ready  "livestream" row → System Status panel
                  └── assistant tools (troubleshoot_atem, get_livestream_health, ...)
```

The monitor uses no LLM, so it keeps working when Ollama is slow or down.

### Telemetry (from the ATEM SDK)

| Field | SDK source | Unit |
|---|---|---|
| `state`, `error` | `IBMDSwitcherStreamRTMP::GetStatus` | idle / connecting / streaming / stopping |
| `cache_used` | `GetCacheUsed` | 0.0–1.0 |
| `encoding_bitrate_bps` | `GetEncodingBitrate` | bits per second |
| `duration_frames`, `timecode` | `GetDuration` / `GetTimecode`, refreshed with `RequestDuration` on every poll | frames, HH:MM:SS:FF |
| `service_name`, `url_host` | `GetServiceName`, `GetUrl` (host only) | |
| `key_configured` | `GetKey` (the key itself is never returned) | bool |

Units come from the ATEM Switchers SDK manual, section 11.3.1.

### Rules

| Rule | Condition | Severity |
|---|---|---|
| ATEM-001 | Bridge lost the ATEM SDK connection while on air | critical |
| ATEM-002 | Cache ≥ 50% for 10 s | warning |
| ATEM-003 | Cache ≥ 80% for 15 s | critical |
| ATEM-004 | Cache full (100%) | critical |
| ATEM-005 | On air but the stream timer has not advanced for 15 s | critical |
| ATEM-006 | SDK streaming error while on air (`invalid_state` is a warning) | critical |
| ATEM-007 | Stuck "connecting" for 20 s | critical |
| ATEM-008 | Cache ≥ 20% and rising fast enough to be full within 120 s ("full in ~N s") | warning |
| ATEM-011 | No telemetry from the bridge for 10 s while on air | critical |

All thresholds are settings (`STREAM_CACHE_WARN`, `STREAM_CACHE_WARN_SECONDS`,
`STREAM_CACHE_CRITICAL`, `STREAM_CACHE_CRITICAL_SECONDS`, `STREAM_STALL_SECONDS`,
`STREAM_CONNECTING_SECONDS`, `STREAM_TELEMETRY_STALE_SECONDS`,
`STREAM_CACHE_ETA_MIN`, `STREAM_CACHE_ETA_WARN_SECONDS`). They are
starting points. Tune them against real services.

The time-to-full prediction uses the cache's fill rate over the last 20
seconds, and needs at least 6 seconds of data. It appears in the report as
`cache_trend.seconds_to_full`. In the December pattern (about 4% a second) it
warns at roughly 24% full, about 15 seconds before the cache-building rule
would.

## Alerts in the operator UI

| What | When | Behaviour |
|---|---|---|
| **Red banner** pinned under the page header | Level is critical (cache full, timer stopped, not connecting, telemetry lost) | Shows the fault, likely cause and "Do now" step. **Acknowledge** collapses it to one line, but it stays until the stream recovers. **Details** jumps to the Livestream panel. |
| **Amber toast** at the top of the page | Level rises to warning, e.g. "Stream cache filling: cache 24%, full in ~19s" | Stays until dismissed or the level changes |
| **Green toast** | Stream recovered | Hides itself after 6 s |
| **Tab title** | Warning or critical | Prefixed `⚠ Stream warning ·` or `⛔ STREAM CRITICAL ·`, visible while EasyWorship or another window is on top |
| **Desktop notification** | Level rises while the browser tab is hidden | Opt-in: turn on **Desktop alerts** in the Livestream panel and allow notifications. Critical alerts stay on screen until clicked. |
| **Livestream panel** (under the ATEM panel) | Always | State, timer, bitrate, cache meter with time-to-full, stream key warning, firing rules with the likely cause, **Troubleshoot ATEM** (the layered check with next steps), and with the mock ATEM, buttons to rehearse a fault |

The UI never plays a sound. On the production PC, browser audio can reach the
stream or the PA, which is the same routing risk the voice system guards
against.

### Diagnosis

On a critical finding the monitor probes the network from this PC, at most
once a minute: the router (`NETWORK_GATEWAY_IP`), DNS, a TCP connection to
the streaming server (ports 1935 and 443), and a ping to the ATEM. It reports
one likely cause:

| Code | Meaning |
|---|---|
| `ATEM_UNREACHABLE` | The PC lost contact with the ATEM |
| `STREAM_KEY_MISSING` | No stream key on the ATEM |
| `UPLOAD_BACKPRESSURE` | Timer advancing but the cache is filling: the upload is too slow |
| `STREAM_STALLING` | Cache filling and the timer has been still briefly (early warning) |
| `LOCAL_NETWORK_FAILURE` | PC cannot reach the router |
| `DNS_FAILURE` | PC cannot resolve internet names |
| `INGEST_UNREACHABLE` | PC cannot reach the streaming server |
| `ATEM_OUTBOUND_FAILURE` | The network and the streaming server work from the PC, but the ATEM's stream is not getting out (the December incident) |

The probes run on the PC. A pass shows the church network works, not that the
ATEM can reach the internet, so `ATEM_OUTBOUND_FAILURE` is reported with
medium confidence.

## Pre-service check

About 20 minutes before worship, press **Check** on the System Status panel's
**Pre-service check (changes nothing)** row. That runs the whole-system check
(`GET /system/preflight`, see
[operations-readiness.md](operations-readiness.md#pre-service-check)), which
includes the stream checks below as its `livestream` group. To run the stream
part alone, call `POST /atem/stream/preflight` or ask the assistant to "run
the stream preflight". It checks:

- the bridge reports stream telemetry
- a streaming service and server are configured
- a stream key is set (keys can be lost across an ATEM power cycle)
- the router, DNS and streaming server are reachable from the PC
- the ATEM answers ping

Off air, it reminds you to start a short test stream and watch the timer
advance, because only that proves the ATEM's own path to the internet.

## Troubleshooting with the assistant

Ask the assistant things like "the stream isn't working", "why can't we
switch cameras?" or "what happened to the stream earlier?". It calls:

| Tool | What it does |
|---|---|
| `troubleshoot_atem` | Checks each layer in order: bridge process (`/health`), bridge-to-switcher session with the last connect error (e.g. *Incompatible ATEM firmware*), ATEM ping (configured, resolved and last-connected IP), stream telemetry support, stream health and stream key, router/DNS/streaming server from the PC. Returns each check and ordered `next_steps`. Also at `GET /atem/troubleshoot`. |
| `get_livestream_health` | Current telemetry, firing rules, diagnosis, recent stream status changes |
| `get_stream_incidents` | Past incidents with timeline, rules, diagnosis and samples |
| `check_network_path` | Router, DNS, streaming server and ATEM probes, run now |
| `run_stream_preflight` | The pre-service check |
| `request_atem_reconnect` | **Needs confirmation.** Drops and re-opens the bridge's switcher session; `rescan_address=true` rediscovers the ATEM's IP first. Program/preview and the stream are unaffected. |
| `request_restart_stream` | **Needs confirmation.** Stops the stream, waits for the ATEM to report idle (up to 15 s), then starts it again. Viewers see a short gap. Requires both stop- and start-stream permission. |

The next steps are fixed rules in
[app/diagnostics/atem_troubleshoot.py](../backend/app/diagnostics/atem_troubleshoot.py),
not LLM output. The assistant does not request a fix unprompted during a
service. Some steps stay with the operator because the SDK cannot do them, or
because they involve secrets:
- power-cycling the ATEM
- changing its network settings
- entering the stream key (the assistant never asks for or repeats it)
- File > Save Startup State in ATEM Software Control

## Rehearsing an alert (mock ATEM only)

```
POST /atem/stream/start
POST /atem/stream/simulate-fault  {"fault": "outbound_blocked"}   # December incident
POST /atem/stream/simulate-fault  {"fault": "slow_upload"}
POST /atem/stream/simulate-fault  {"fault": "key_missing"}
POST /atem/stream/simulate-fault  {"fault": "none"}
```

The endpoint returns 409 when a real ATEM bridge is in use. With the mock ATEM,
the Livestream panel has the same faults as buttons: start the stream, press
**Stall (Dec incident)**, and the toast, then the banner, appear within about
20 seconds.

## API

| Method | Path | Purpose |
|---|---|---|
| GET | `/atem/troubleshoot` | Layered ATEM diagnosis with next steps (`?check_internet=false` skips the internet probes) |
| GET | `/atem/stream/diagnostics` | Current telemetry, firing rules, diagnosis, last network probe |
| GET | `/atem/stream/incidents` | Recent incidents with samples (kept in memory since backend start) |
| POST | `/atem/stream/preflight` | Pre-service check |
| POST | `/atem/stream/simulate-fault` | Mock-only fault injection |

Incidents are also written to the structured backend log ("Livestream health
degraded" / "Livestream incident closed"), which the log retention task keeps.

## Not covered yet

- The SDK does not expose the ATEM's internal network state (ARP, DNS, TCP,
  CPU, temperature). The monitor infers ATEM-side failures; it cannot observe
  them.
- Confirmation from the streaming service's side (Restream API) is not
  integrated.
- Incidents are not stored in the database and do not feed the assistant's
  memory or RAG.
