"""Whole-system pre-service check. Read-only.

One pass over everything a service depends on: the route to each camera, a
fresh decoded frame, the PTZ link, the ATEM bridge and its session with the
switcher, the mixer's meter feed and the USB audio device, EasyWorship, the
database and its migration, the director's model and its latency, the
livestream path, the configuration, and this PC's load.

What it may do: read each subsystem's own status, ask the cameras the same
position inquiry the readiness poll asks, test that the database answers,
and (only when ``deep`` is asked for) run one short inference on the
director's model. With a real switcher, the livestream group is the existing
stream check: it pings the router and the switcher, looks one internet name
up, and opens and closes one connection to the streaming server. With a mock
switcher none of that is sent. ``TRAFFIC`` is this list, and it is part of
the answer.

What it never does: move a camera, cut or transition, start or stop the
stream or the recording, change a mixer setting, change a slide, or change
what any part of the app will do next (it does not reopen the memory gate or
start a reconnect of its own). Nothing here calls a method that does.

A check passes on evidence, not on a socket being open: a decoded frame
inside the age limit, a switcher session, meters that are arriving, a model
that is loaded. The answer is for the authenticated API: it may name LAN
addresses, and never a credential.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence

from app.config import settings
from app.health import capabilities
from app.logging_config import get_logger
from app.version import APP_VERSION

logger = get_logger(__name__)

PASS, WARN, FAIL, SKIP = "pass", "warn", "fail", "skip"

GROUP_TIMEOUT_SECONDS = 20.0
CPU_GUARDRAIL_PERCENT = 70.0
RAM_GUARDRAIL_PERCENT = 80.0

# What was left alone, said in the answer so the operator can rely on it.
NOTHING_CHANGED = (
    "no camera was moved",
    "no cut or transition was made",
    "the stream and the recording were not started or stopped",
    "no mixer setting was changed",
    "no slide was changed",
    "no connection was restarted",
)

# What the check puts on the network, said in the answer so "read-only" is
# not taken to mean "silent".
TRAFFIC = (
    "status reads from the services the app already talks to",
    "one position inquiry to each camera",
    "one test query to the database",
    "livestream group, real switcher only: ping to the router and the switcher, one internet "
    "name lookup, one connection opened and closed to the streaming server",
    "deep only: one short inference on the director's model",
)

# The test inference must finish inside its group's time limit.
DEEP_INFERENCE_SECONDS = 15.0

# The component each group of checks belongs to, for required versus optional.
_GROUP_COMPONENT = {
    "network": "cameras",
    "vision": "vision",
    "ptz": "cameras",
    "atem": "atem",
    "mixer": "mixer",
    "audio": "audio",
    "easyworship": "easyworship",
    "database": "database",
    "memory": "memory",
    "model": "ai_director",
    "livestream": "livestream",
}


def _check(check_id: str, group: str, label: str, status: str, detail: str, **data: Any) -> dict:
    check = {"id": check_id, "group": group, "label": label, "status": status, "detail": detail}
    if data:
        check["data"] = data
    return check


# -- network: is there a route to each camera -------------------------------------


def _local_address_for(host: str) -> Optional[str]:
    """The address this PC would send from to reach ``host``. Connecting a
    UDP socket asks the routing table and sends nothing."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect((host, 9))
        except OSError:
            return None
        return probe.getsockname()[0]


def _interface_networks() -> Optional[Dict[str, ipaddress.IPv4Network]]:
    """This PC's IPv4 addresses and the networks they are on, or None when
    that cannot be read (psutil is optional)."""
    try:
        import psutil
    except Exception:  # noqa: BLE001 - optional dependency
        return None
    networks = {}
    for addresses in psutil.net_if_addrs().values():
        for address in addresses:
            network = _network_of(address)
            if network is not None:
                networks[address.address] = network
    return networks


def _network_of(address: Any) -> Optional[ipaddress.IPv4Network]:
    if address.family != socket.AF_INET or not address.netmask:
        return None
    try:
        return ipaddress.ip_interface(f"{address.address}/{address.netmask}").network
    except ValueError:
        return None


def _route_check(camera_id: int, host: str, networks: Optional[Dict[str, Any]]) -> dict:
    label = f"Route to camera {camera_id}"
    try:
        target = ipaddress.ip_address(host)
    except ValueError:
        # Looking a name up would send a query; this check sends nothing.
        return _check(
            f"route_camera_{camera_id}",
            "network",
            label,
            SKIP,
            "the camera is configured by name; the route is checked for addresses only",
        )
    local = _local_address_for(host)
    if local is None:
        return _check(
            f"route_camera_{camera_id}",
            "network",
            label,
            FAIL,
            "this PC has no route to the camera",
        )
    on_link = None if networks is None or local not in networks else target in networks[local]
    if on_link is False:
        return _check(
            f"route_camera_{camera_id}",
            "network",
            label,
            WARN,
            f"{host} is not on any network this PC has an address on; it is reached through the router "
            f"from {local}. If the camera is on an older subnet, this PC needs an address there.",
            local=local,
            on_link=False,
        )
    return _check(
        f"route_camera_{camera_id}",
        "network",
        label,
        PASS,
        f"{host} reached from {local}",
        local=local,
        on_link=on_link,
    )


def _network_checks_blocking() -> List[dict]:
    from app.rig.profile import rig

    cameras = [camera for camera in rig().cameras if camera.host and camera.driver != "mock"]
    if not cameras:
        return [
            _check(
                "route_cameras",
                "network",
                "Route to the cameras",
                SKIP,
                "no camera address is configured",
            )
        ]
    networks = _interface_networks()
    return [_route_check(camera.id, camera.host, networks) for camera in cameras]


async def _network_checks() -> List[dict]:
    return await asyncio.to_thread(_network_checks_blocking)


# -- vision: a decoded frame inside the age limit -----------------------------------


def _frame_check(tag: str, info: dict) -> dict:
    state = info.get("state")
    label = f"Camera frames: {tag}"
    data = {
        key: info.get(key)
        for key in ("source", "endpoint", "resolution", "fps", "age", "reconnects")
    }
    if state == "ready":
        detail = f"{info.get('resolution') or 'frames'} at {info.get('fps') or 0:.1f} fps, last frame {info.get('age')}s ago"
        return _check(f"frames_{tag}", "vision", label, PASS, detail, **data)
    if state == "disabled":
        return _check(f"frames_{tag}", "vision", label, SKIP, "this input is switched off", **data)
    if state == "connecting":
        return _check(f"frames_{tag}", "vision", label, WARN, "connecting; no frame yet", **data)
    reason = info.get("failure") or info.get("detail") or "no fresh frame"
    return _check(f"frames_{tag}", "vision", label, FAIL, f"{state}: {reason}", **data)


async def _vision_checks() -> List[dict]:
    if not settings.vision_enabled:
        return [_check("frames", "vision", "Camera frames", SKIP, "camera vision is switched off")]
    from app.vision.frame_capture import frame_capture

    inputs = frame_capture.status()
    if not inputs:
        return [
            _check(
                "frames",
                "vision",
                "Camera frames",
                FAIL,
                "camera vision is on but no input is configured",
            )
        ]
    return [_frame_check(tag, info) for tag, info in inputs.items()]


# -- PTZ: the camera answers a position inquiry -------------------------------------


def _ptz_check(camera: dict) -> dict:
    camera_id = camera.get("camera_id")
    label = f"PTZ control: {camera.get('name') or f'camera {camera_id}'}"
    detail = camera.get("connection_detail") or ""
    if camera.get("host") == "mock":
        return _check(
            f"ptz_{camera_id}", "ptz", label, WARN, "a mock camera is configured, not a PTZ camera"
        )
    if camera.get("connected") and camera.get("connection_method") == "visca":
        return _check(
            f"ptz_{camera_id}", "ptz", label, PASS, detail or "answered a position inquiry"
        )
    if camera.get("connected"):
        # The camera's web page answering is not the camera taking commands.
        return _check(
            f"ptz_{camera_id}",
            "ptz",
            label,
            WARN,
            "answers over HTTP only; it did not answer a position inquiry",
        )
    if camera.get("reachable"):
        return _check(
            f"ptz_{camera_id}",
            "ptz",
            label,
            WARN,
            detail or "reachable, but control is not verified",
        )
    return _check(f"ptz_{camera_id}", "ptz", label, FAIL, detail or "not answering")


async def _ptz_checks() -> List[dict]:
    from app.cameras.service import camera_service

    cameras = await camera_service.probe_cameras()
    if not cameras:
        return [_check("ptz", "ptz", "PTZ control", SKIP, "no cameras are configured")]
    return [_ptz_check(camera) for camera in cameras]


# -- ATEM: the bridge, and the bridge's session with the switcher --------------------


def _bridge_check(status: dict) -> dict:
    reachable = status.get("bridge_reachable")
    if reachable is None:
        return _check("atem_bridge", "atem", "ATEM bridge", WARN, "not checked yet")
    if not reachable:
        return _check(
            "atem_bridge", "atem", "ATEM bridge", FAIL, "the bridge process is not answering"
        )
    return _check(
        "atem_bridge",
        "atem",
        "ATEM bridge",
        PASS,
        "the bridge process is answering",
        **status.get("bridge", {}),
    )


def _session_check(status: dict) -> dict:
    label = "ATEM switcher session"
    if status.get("connected") and status.get("state_fresh"):
        age = status.get("state_age_seconds")
        return _check(
            "atem_session", "atem", label, PASS, f"connected; switcher state read {age}s ago"
        )
    if status.get("connected"):
        return _check(
            "atem_session",
            "atem",
            label,
            WARN,
            "connected, but the switcher state has not been read yet",
        )
    reason = status.get("last_error") or "the bridge has no session with the switcher"
    retry = status.get("next_retry_in")
    return _check(
        "atem_session",
        "atem",
        label,
        FAIL,
        f"not connected: {reason}",
        session_state=status.get("session_state"),
        connect_attempts=status.get("connect_attempts"),
        next_retry_in=retry,
    )


async def _atem_checks() -> List[dict]:
    from app.dependencies import get_atem_service_instance

    status = get_atem_service_instance().status()
    if status.get("mock"):
        return [
            _check(
                "atem_session",
                "atem",
                "ATEM switcher session",
                WARN,
                "a mock switcher is in use, not the ATEM",
            )
        ]
    return [_bridge_check(status), _session_check(status)]


# -- mixer meters and the USB audio device -------------------------------------------


def _mixer_check(status: dict) -> dict:
    label = "Mixer meter feed"
    if status.get("mock"):
        return _check("mixer_feed", "mixer", label, WARN, "mock meters are in use, not the mixer")
    if not status.get("connected"):
        return _check(
            "mixer_feed",
            "mixer",
            label,
            FAIL,
            "the mixer companion service is not connected",
            reconnect_attempts=status.get("reconnect_attempts"),
            next_retry_in=status.get("next_retry_in"),
        )
    age = status.get("last_meter_age")
    if status.get("stale"):
        return _check(
            "mixer_feed",
            "mixer",
            label,
            FAIL,
            f"connected, but the last meter is {age}s old",
            last_meter_age=age,
        )
    channels = len(status.get("channels") or {})
    if not channels:
        return _check("mixer_feed", "mixer", label, WARN, "connected; no meters received yet")
    return _check(
        "mixer_feed",
        "mixer",
        label,
        PASS,
        f"{channels} channels, last meter {age}s ago",
        last_meter_age=age,
    )


async def _mixer_checks() -> List[dict]:
    from app.mixer.service import mixer_service

    return [_mixer_check(mixer_service.status())]


def _device_check(listing: dict) -> dict:
    label = "USB audio device"
    if listing.get("note"):
        return _check("audio_device", "audio", label, FAIL, listing["note"])
    devices = listing.get("devices") or []
    seen = [{"index": d["index"], "name": d["name"], "hostapi": d.get("hostapi")} for d in devices]
    matches = [d for d in devices if d.get("matches_configured")]
    if not matches:
        return _check(
            "audio_device",
            "audio",
            label,
            FAIL,
            "the configured input device is not visible to this PC",
            visible=seen,
        )
    if len(matches) > 1 and getattr(settings, "mgx_usb_device_index", None) in (None, ""):
        return _check(
            "audio_device",
            "audio",
            label,
            WARN,
            f"{len(matches)} input devices match the configured name; set MGX_USB_DEVICE_INDEX to choose one",
            visible=seen,
        )
    device = matches[0]
    detail = f"{device['name']} ({device.get('hostapi') or 'unknown host API'}), {device['max_input_channels']} inputs"
    return _check("audio_device", "audio", label, PASS, detail)


def _capture_check(perception: dict) -> dict:
    label = "USB audio capture"
    capture = perception.get("capture") or {}
    if not perception.get("usb_active"):
        return _check(
            "audio_capture",
            "audio",
            label,
            FAIL,
            "not running; the meter feed is the only audio source",
            reopen_attempts=perception.get("usb_reopen_attempts"),
        )
    if capture.get("stalled"):
        return _check("audio_capture", "audio", label, FAIL, "open, but no audio is arriving")
    return _check(
        "audio_capture", "audio", label, PASS, f"running at {capture.get('sample_rate')} Hz"
    )


async def _audio_checks() -> List[dict]:
    if not settings.mgx_usb_enabled:
        return [
            _check(
                "audio_device",
                "audio",
                "USB audio device",
                SKIP,
                "USB capture is switched off (meter feed only)",
            )
        ]
    from app.api.setup import list_audio_devices
    from app.audio.audio_observer import audio_observer

    listing = await asyncio.to_thread(list_audio_devices)
    return [_device_check(listing), _capture_check(audio_observer.perception_status())]


# -- EasyWorship ---------------------------------------------------------------------

_EASYWORSHIP_STAGE = {
    "not_paired": "the service answers, but this device is not paired: approve it in EasyWorship",
    "service_unreachable": "the EasyWorship remote service is not answering",
    "not_found": "no EasyWorship server was found",
    "ambiguous": "several EasyWorship servers are advertised and none is chosen: pin the host",
    "connecting": "connecting",
}


async def _easyworship_checks() -> List[dict]:
    from app.easyworship.service import easyworship_service

    status = easyworship_service.status()
    label = "EasyWorship control"
    driver = str(status.get("driver", ""))
    if "Mock" in driver:
        return [
            _check("easyworship", "easyworship", label, WARN, "a mock is in use, not EasyWorship")
        ]
    if status.get("connected") and status.get("confirms_actions"):
        return [
            _check(
                "easyworship",
                "easyworship",
                label,
                PASS,
                f"connected ({driver}); position is read back",
            )
        ]
    if status.get("connected"):
        # A driver that cannot read EasyWorship back knows only that it
        # found it once, when it connected.
        return [
            _check(
                "easyworship",
                "easyworship",
                label,
                WARN,
                f"connected when the app started ({driver}); this driver cannot confirm that "
                "EasyWorship is still there or that a command was taken",
            )
        ]
    stage = (status.get("connection") or {}).get("stage")
    return [
        _check(
            "easyworship",
            "easyworship",
            label,
            FAIL,
            _EASYWORSHIP_STAGE.get(stage, "not connected"),
            stage=stage,
        )
    ]


# -- database and its migration ------------------------------------------------------

_MEMORY_BLOCKED = {
    "pgvector_not_installed": "pgvector is not installed on the database server",
    "pgvector_no_privilege": "the database user may not create the pgvector extension",
    "pgvector_too_old": "pgvector is older than 0.8.0",
}


def _database_checks_blocking() -> List[dict]:
    from app.health.registry import _database_probe
    from app.memory.capability import memory_capability

    probe = _database_probe()
    if probe["status"] != "ok":
        return [_check("database", "database", "Database", FAIL, "the database cannot be reached")]
    checks = [_check("database", "database", "Database", PASS, probe["detail"])]
    # The gate's own last reading. Reading the catalogs again here would
    # reopen a gate the app closed on purpose and reset its backoff.
    status = memory_capability.status()
    state = status.get("state")
    label = "Memory schema"
    if state == "unknown":
        return checks + [
            _check("memory_schema", "memory", label, WARN, "not checked yet", state=state)
        ]
    if state == "ready":
        checks.append(
            _check(
                "memory_schema",
                "memory",
                label,
                PASS,
                "migrated; history and similarity search available",
            )
        )
    elif state == "migration_blocked":
        reason = _MEMORY_BLOCKED.get(
            status.get("blocker"), "the vector part of the migration is not applied"
        )
        checks.append(
            _check(
                "memory_schema",
                "memory",
                label,
                WARN,
                f"history is recorded; similarity search is off: {reason}",
                blocker=status.get("blocker"),
            )
        )
    else:
        checks.append(
            _check(
                "memory_schema",
                "memory",
                label,
                FAIL,
                "the memory migration has not been applied",
                state=state,
            )
        )
    return checks


async def _database_checks() -> List[dict]:
    return await asyncio.to_thread(_database_checks_blocking)


# -- the director's model ------------------------------------------------------------

_MODEL_STATE = {
    "warm": (PASS, "loaded"),
    "checking": (WARN, "being checked"),
    "warming": (WARN, "loading"),
    "unknown": (WARN, "not checked yet"),
    "missing": (FAIL, "the configured model is not installed on the Ollama server"),
    "unsuitable": (FAIL, "the configured model does not generate text"),
    "unreachable": (FAIL, "the Ollama server is not answering"),
    "failed": (FAIL, "the model did not load within its time limit"),
}


def _latency_check(latency: dict) -> dict:
    label = "Director latency"
    samples, p95 = latency.get("samples", 0), latency.get("p95_ms")
    if samples < 10 or p95 is None:
        return _check(
            "model_latency",
            "model",
            label,
            SKIP,
            f"not enough cycles yet ({samples}); run a rehearsal first",
        )
    deadline_ms = float(settings.ai_director_deadline_seconds) * 1000
    limit_ms = float(settings.ai_director_autonomous_max_latency_seconds) * 1000
    measured = f"p50 {latency.get('p50_ms'):.0f} ms, p95 {p95:.0f} ms over {samples} cycles"
    if p95 > deadline_ms:
        return _check(
            "model_latency",
            "model",
            label,
            FAIL,
            f"{measured}: over the {deadline_ms:.0f} ms deadline",
            **latency,
        )
    if limit_ms and p95 > limit_ms:
        return _check(
            "model_latency",
            "model",
            label,
            WARN,
            f"{measured}: the AI will ask for approval instead of acting",
            **latency,
        )
    return _check("model_latency", "model", label, PASS, measured, **latency)


async def _inference_check() -> dict:
    """One short answer from the model the director uses (not the
    assistant's), inside a limit shorter than the group's, so a slow model
    is this check's failure and does not erase the others."""
    from app.agents.llm import get_director_llm, invoke_llm, response_text

    started = time.monotonic()
    problem = ""
    try:
        reply = await invoke_llm(
            get_director_llm(),
            [("user", "Reply with the shortest valid answer.")],
            timeout=DEEP_INFERENCE_SECONDS,
        )
        if not response_text(reply):
            problem = "the model returned nothing"
    except asyncio.TimeoutError:
        problem = f"no answer within {DEEP_INFERENCE_SECONDS:.0f}s"
    except Exception as error:  # noqa: BLE001 - the text can hold the server's address
        problem = f"failed ({type(error).__name__})"
    elapsed = round(time.monotonic() - started, 2)
    if problem:
        return _check("model_inference", "model", "Test inference", FAIL, problem, seconds=elapsed)
    return _check(
        "model_inference",
        "model",
        "Test inference",
        PASS,
        f"the director's model answered in {elapsed}s",
        seconds=elapsed,
    )


async def _model_checks(deep: bool) -> List[dict]:
    if not settings.enable_ai_director:
        return [_check("model", "model", "Director model", SKIP, "the AI director is switched off")]
    from app.agents.director_model import director_model_state
    from app.ai.service_director import ai_service_director

    model = director_model_state.status()
    status, wording = _MODEL_STATE.get(model.get("state"), (WARN, str(model.get("state"))))
    checks = [
        _check(
            "model",
            "model",
            "Director model",
            status,
            f"{model.get('model') or 'model'}: {wording}",
            state=model.get("state"),
            context_tokens=model.get("effective_context_tokens"),
            deadline_seconds=model.get("deadline_seconds"),
            warmup_seconds=model.get("warmup_seconds"),
        ),
        _latency_check(ai_service_director.latency.status()),
    ]
    if deep:
        checks.append(await _inference_check())
    return checks


# -- livestream path (the existing pre-service stream check) ---------------------------


async def _stream_checks() -> List[dict]:
    from app.dependencies import get_atem_service_instance
    from app.diagnostics.preflight import run_preflight

    atem = get_atem_service_instance()
    if getattr(atem, "mock", False):
        # The mock's stream settings are made up: checking them, or dialling
        # the server it names, proves nothing about the real stream.
        return [
            _check(
                "stream",
                "livestream",
                "Livestream path",
                WARN,
                "a mock switcher is in use; the stream path was not checked",
            )
        ]
    result = await run_preflight(atem)
    return [
        _check(
            f"stream_{check['id']}", "livestream", check["label"], check["status"], check["detail"]
        )
        for check in result["checks"]
    ]


# -- configuration and this PC ---------------------------------------------------------


def _keys_check() -> dict:
    """No startup problem is not the same as a key being set: on this PC's
    own address the API may run with none."""
    from app.security.auth import keys_configured

    if settings.api_auth_enabled and keys_configured():
        return _check(
            "security",
            "configuration",
            "Keys and secrets",
            PASS,
            "API keys set; no placeholder secrets",
        )
    return _check(
        "security",
        "configuration",
        "Keys and secrets",
        WARN,
        "no API key is in force; the API answers anyone who can reach it on this PC",
    )


async def _readiness_checks() -> List[dict]:
    """The readiness verdict, so this check cannot pass while the system
    says it is not ready, and cannot pass on mocks."""
    from app.health.registry import readiness_report

    report = await readiness_report()
    label = "Readiness"
    blocking = "; ".join(f"{b['component']} {b['reason']}" for b in report["blocking"])
    if report["status"] == capabilities.NOT_READY:
        return [_check("readiness", "readiness", label, FAIL, f"not ready: {blocking}")]
    if report["mock"]:
        mocks = ", ".join(report["mock"])
        return [_check("readiness", "readiness", label, WARN, f"running on mocks: {mocks}")]
    if report["status"] == capabilities.DEGRADED:
        return [_check("readiness", "readiness", label, WARN, "degraded; see the components")]
    return [_check("readiness", "readiness", label, PASS, "every required component is working")]


async def _configuration_checks() -> List[dict]:
    from app.director.ai_director_runtime import ai_director_runtime
    from app.security.auth import startup_auth_check
    from app.security.secrets_check import placeholder_secret_problems

    problems = startup_auth_check() + placeholder_secret_problems(settings)
    # Placeholders are tolerated only where every integration is a mock (a
    # developer's machine), exactly as at startup.
    all_mocked = (
        settings.enable_mock_atem
        and settings.enable_mock_mixer
        and settings.enable_mock_easyworship
    )
    security = (
        _check(
            "security",
            "configuration",
            "Keys and secrets",
            WARN if all_mocked else FAIL,
            f"{len(problems)} problem(s)",
            problems=problems,
        )
        if problems
        else _keys_check()
    )
    mode = getattr(ai_director_runtime, "mode", "unknown")
    autonomy = (
        _check(
            "ai_mode",
            "configuration",
            "AI director mode",
            WARN,
            "ai_directed: the AI acts without approval",
        )
        if mode == "ai_directed"
        else _check(
            "ai_mode", "configuration", "AI director mode", PASS, f"{mode}: the operator decides"
        )
    )
    auto_start = (
        _check(
            "auto_start",
            "configuration",
            "Automatic service start",
            WARN,
            "on: the service starts on schedule",
        )
        if settings.service_auto_start_enabled
        else _check("auto_start", "configuration", "Automatic service start", PASS, "off")
    )
    return [security, autonomy, auto_start]


def _resource_checks_blocking() -> List[dict]:
    try:
        import psutil
    except Exception:  # noqa: BLE001 - optional dependency
        return [
            _check(
                "resources",
                "host",
                "CPU and memory",
                SKIP,
                "psutil is not installed; load was not measured",
            )
        ]
    cpu = psutil.cpu_percent(interval=0.5)
    ram = psutil.virtual_memory().percent
    over = cpu > CPU_GUARDRAIL_PERCENT or ram > RAM_GUARDRAIL_PERCENT
    detail = f"CPU {cpu:.0f}% (guide {CPU_GUARDRAIL_PERCENT:.0f}%), memory {ram:.0f}% (guide {RAM_GUARDRAIL_PERCENT:.0f}%)"
    return [
        _check(
            "resources",
            "host",
            "CPU and memory",
            WARN if over else PASS,
            detail,
            cpu_percent=cpu,
            ram_percent=ram,
        )
    ]


async def _resource_checks() -> List[dict]:
    return await asyncio.to_thread(_resource_checks_blocking)


# -- running them ----------------------------------------------------------------------

Group = Callable[[], Awaitable[List[dict]]]


def _groups(deep: bool) -> Dict[str, Group]:
    return {
        "readiness": _readiness_checks,
        "network": _network_checks,
        "vision": _vision_checks,
        "ptz": _ptz_checks,
        "atem": _atem_checks,
        "mixer": _mixer_checks,
        "audio": _audio_checks,
        "easyworship": _easyworship_checks,
        "database": _database_checks,
        "model": lambda: _model_checks(deep),
        "livestream": _stream_checks,
        "configuration": _configuration_checks,
        "host": _resource_checks,
    }


async def _run_group(name: str, group: Group) -> List[dict]:
    """A group that raises or runs out of time is itself a finding. The
    error's text can hold an address or a path; its type is enough."""
    try:
        return await asyncio.wait_for(group(), GROUP_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        return [
            _check(
                name,
                name,
                f"{name} checks",
                FAIL,
                f"did not finish within {GROUP_TIMEOUT_SECONDS:.0f}s",
            )
        ]
    except Exception as error:  # noqa: BLE001
        logger.warning("Preflight check failed to run", group=name, error=type(error).__name__)
        return [
            _check(
                name,
                name,
                f"{name} checks",
                FAIL,
                f"the check could not run ({type(error).__name__})",
            )
        ]


def _overall(checks: Sequence[dict]) -> str:
    if any(check["status"] == FAIL and check["required"] for check in checks):
        return FAIL
    if any(check["status"] in (WARN, FAIL) for check in checks):
        return WARN
    return PASS


_running: Dict[bool, "asyncio.Future[dict]"] = {}


async def run_shared(deep: bool = False) -> dict:
    """One run at a time. A caller that arrives while a run of the same kind
    is under way gets that run's answer, so repeated requests cannot pile up
    probes on the cameras or inferences on the model."""
    running = _running.get(deep)
    if running is None:
        running = asyncio.ensure_future(run_system_preflight(deep=deep))
        _running[deep] = running
        running.add_done_callback(lambda _done: _running.pop(deep, None))
    return await asyncio.shield(running)


async def run_system_preflight(
    deep: bool = False, groups: Optional[Dict[str, Group]] = None
) -> dict:
    """Run every group at once and report. ``deep`` adds one short inference."""
    from app.health.registry import required_components

    started = time.monotonic()
    selected = _groups(deep) if groups is None else groups
    results = await asyncio.gather(*(_run_group(name, group) for name, group in selected.items()))
    required = required_components()
    checks = [check for group in results for check in group]
    for check in checks:
        component = _GROUP_COMPONENT.get(check["group"])
        check["required"] = component is None or capabilities.is_required(component, required)
    status = _overall(checks)
    counts = {
        word: sum(1 for check in checks if check["status"] == word)
        for word in (PASS, WARN, FAIL, SKIP)
    }
    logger.info(
        "System preflight",
        status=status,
        deep=deep,
        failed=[check["id"] for check in checks if check["status"] == FAIL],
        **counts,
    )
    return {
        "status": status,
        "read_only": True,
        "nothing_changed": list(NOTHING_CHANGED),
        "traffic": list(TRAFFIC),
        "deep": deep,
        "version": APP_VERSION,
        "ran_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "duration_ms": round((time.monotonic() - started) * 1000),
        "summary": counts,
        "checks": checks,
    }
