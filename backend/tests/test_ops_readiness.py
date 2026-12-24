"""WO-OPS without hardware: what the room can do, required versus optional,
failure and recovery events, and the read-only pre-service check.

The integrated cases (I01-I05) are in test_ops_integration.py.
"""

import asyncio
import io
import ipaddress
import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.diagnostics import system_preflight as preflight
from app.health import capabilities as caps
from app.health import registry, transitions
from app.health.transitions import HealthWatch
from app.rig import profile as rig_profile
from app.rig.profile import ReadinessSpec, RigProfile


def rows(**statuses):
    """Every component ok, except those named."""
    return {name: {"status": statuses.get(name, "ok"), "detail": ""} for name in caps.COMPONENTS}


def _set(monkeypatch, **values):
    for name, value in values.items():
        monkeypatch.setitem(settings.__dict__, name, value)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


# -- what the room can do ----------------------------------------------------------


def test_the_registry_and_the_capability_table_name_the_same_components():
    assert tuple(registry.PROBES) == caps.COMPONENTS
    used = {name for capability in caps.CAPABILITIES for name in capability.needs + capability.uses}
    assert used <= set(caps.COMPONENTS)


@pytest.mark.parametrize(
    "statuses, capability, state, because",
    [
        ({}, "manual_control", "available", ""),
        ({"atem": "down"}, "manual_control", "unavailable", "atem down"),
        ({"cameras": "down"}, "manual_control", "degraded", "cameras down"),
        ({"atem": "mock"}, "manual_control", "mock", "atem mock"),
        ({"vision": "off"}, "vision_framing", "disabled", "vision off"),
        ({"vision": "degraded"}, "vision_framing", "degraded", "vision degraded"),
        ({"vision": "down"}, "vision_framing", "unavailable", "vision down"),
        (
            {"vision": "off", "cameras": "down"},
            "vision_framing",
            "disabled",
            "vision off, cameras down",
        ),
        ({"audio": "off"}, "audio_cues", "available", "audio off"),
        ({"mixer": "down"}, "audio_cues", "unavailable", "mixer down"),
        ({"audio": "degraded"}, "audio_cues", "degraded", "audio degraded"),
        ({"easyworship": "down"}, "presentation", "unavailable", "easyworship down"),
        ({"slide_verification": "off"}, "presentation", "available", "slide_verification off"),
        ({"livestream": "off"}, "stream_telemetry", "disabled", "livestream off"),
        ({"memory": "degraded"}, "memory", "degraded", "memory degraded"),
        ({"database": "down"}, "memory", "unavailable", "database down"),
        (
            {"ollama": "off", "ai_director": "off"},
            "advisory_ai",
            "disabled",
            "ollama off, ai_director off",
        ),
        ({"ai_director": "degraded"}, "advisory_ai", "degraded", "ai_director degraded"),
    ],
)
def test_capability_states(statuses, capability, state, because):
    report = caps.capability_report(rows(**statuses))

    assert report[capability]["state"] == state
    assert report[capability]["detail"] == because


def test_switched_off_and_broken_are_never_the_same_word():
    off = caps.capability_report(rows(vision="off"))["vision_framing"]["state"]
    broken = caps.capability_report(rows(vision="down"))["vision_framing"]["state"]
    limping = caps.capability_report(rows(vision="degraded"))["vision_framing"]["state"]

    assert len({off, broken, limping}) == 3 and off == "disabled"


def test_a_component_that_does_not_report_is_a_problem_not_a_pass():
    components = rows()
    del components["atem"]
    components["mixer"] = {"detail": "no status key"}

    report = caps.capability_report(components)

    assert report["manual_control"]["state"] == "degraded"
    assert report["audio_cues"]["state"] == "degraded"


def test_the_ai_being_down_leaves_manual_control_available():
    report = caps.capability_report(
        rows(ollama="down", ai_director="down", database="down", memory="degraded")
    )

    assert (
        report["advisory_ai"]["state"] == "unavailable"
        and report["memory"]["state"] == "unavailable"
    )
    assert report["manual_control"]["state"] == "available"
    assert report["presentation"]["state"] == "available"


# -- required and optional ---------------------------------------------------------


@pytest.mark.parametrize(
    "statuses, expected",
    [
        ({}, "ready"),
        ({"vision": "off", "atem": "mock"}, "ready"),
        ({"vision": "degraded"}, "degraded"),
        ({"voice": "down"}, "not_ready"),
    ],
)
def test_with_no_list_every_component_counts_as_before(statuses, expected):
    assert caps.verdict(rows(**statuses)) == expected
    assert registry.overall_status(rows(**statuses)) == expected


@pytest.mark.parametrize(
    "statuses, expected, reasons",
    [
        ({}, "ready", []),
        ({"voice": "down", "vision": "down"}, "degraded", []),
        ({"vision": "degraded"}, "degraded", []),
        ({"atem": "down"}, "not_ready", ["atem down"]),
        ({"atem": "mock"}, "not_ready", ["atem required, but running as a mock"]),
        ({"mixer": "off"}, "not_ready", ["mixer required, but switched off"]),
        ({"atem": "degraded"}, "degraded", []),
        (
            {"atem": "down", "easyworship": "mock"},
            "not_ready",
            ["atem down", "easyworship required, but running as a mock"],
        ),
    ],
)
def test_with_a_list_only_the_required_components_can_block(statuses, expected, reasons):
    required = ["atem", "easyworship", "mixer"]
    components = rows(**statuses)

    assert caps.verdict(components, required) == expected
    assert [
        f"{b['component']} {b['reason']}" for b in caps.blocking(components, required)
    ] == reasons


def test_a_required_name_nothing_reports_under_blocks():
    assert caps.verdict(rows(), ["atem", "projector"]) == "not_ready"
    assert caps.blocking(rows(), ["projector"]) == [
        {"component": "projector", "reason": "required, but not reporting"}
    ]


def test_the_report_marks_each_row_and_lists_what_is_mocked():
    report = registry.build_report(
        rows(atem="mock", mixer="mock", vision="down"), ["atem", "cameras"]
    )

    assert report["status"] == "not_ready"
    assert report["components"]["atem"]["required"] is True
    assert report["components"]["vision"]["required"] is False
    assert report["mock"] == ["atem", "mixer"], "a mock is never just another green row"
    assert report["required"] == ["atem", "cameras"]
    assert registry.build_report(rows(), None)["required"] == "all"


def test_the_rig_profile_names_what_is_required(monkeypatch):
    profile = RigProfile(readiness=ReadinessSpec(required=["ATEM", " cameras ", "atem"]))
    assert profile.required_components() == ["atem", "cameras"]

    with pytest.raises(ValueError, match="unknown component.*projector"):
        ReadinessSpec(required=["atem", "projector"])

    assert RigProfile().required_components() is None, "nothing said: the older rule applies"
    _set(monkeypatch, readiness_required_components="atem, Mixer")
    assert RigProfile().required_components() == ["atem", "mixer"]
    assert profile.required_components() == ["atem", "cameras"], "the profile wins over the setting"
    assert RigProfile(readiness=ReadinessSpec(required=[])).required_components() == []


def test_the_readiness_section_survives_a_yaml_round_trip():
    profile = RigProfile(readiness=ReadinessSpec(required=["atem", "easyworship"]))

    again = RigProfile.model_validate(__import__("yaml").safe_load(profile.to_yaml()))

    assert again.readiness.required == ["atem", "easyworship"]


def test_the_sample_files_show_the_new_settings_with_their_real_defaults():
    root = Path(__file__).resolve().parents[2]
    sample = re.search(
        r"^# readiness:\n#   required: \[(.+)\]$",
        (root / "rig.example.yaml").read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    assert sample, "the example profile shows the readiness section"
    names = [name.strip() for name in sample.group(1).split(",")]
    assert ReadinessSpec(required=names).required == names

    env = (root / ".env.example").read_text(encoding="utf-8")
    for field in (
        "readiness_required_components",
        "health_watch_interval_seconds",
        "health_sustained_seconds",
        "health_reminder_seconds",
    ):
        line = re.search(rf"^{field.upper()}=(.*)$", env, re.MULTILINE)
        assert line, f"{field.upper()} is in .env.example"
        default = type(settings).model_fields[field].default
        assert (line.group(1) or "") == ("" if default == "" else f"{default:g}")


def test_a_broken_rig_profile_does_not_take_readiness_down(monkeypatch):
    monkeypatch.setattr(
        rig_profile, "rig", Mock(side_effect=RuntimeError("bad yaml at C:\\church\\rig.yaml"))
    )

    assert registry.required_components() is None


@pytest.fixture
def ready_rows(monkeypatch):
    """Readiness built from rows a test supplies, with nothing probed."""
    current = {"rows": rows()}
    monkeypatch.setattr(
        registry, "component_health_async", AsyncMock(side_effect=lambda: current["rows"])
    )
    monkeypatch.setattr(registry, "required_components", lambda: current.get("required"))
    watch = HealthWatch()
    monkeypatch.setattr(transitions, "health_watch", watch)
    current["watch"] = watch
    return current


def test_health_ready_keeps_its_old_keys_and_adds_the_new_ones(ready_rows):
    from app.main import app

    ready_rows["rows"] = rows(atem="mock", vision="off", memory="degraded")
    body = TestClient(app).get("/health/ready").json()

    assert body["status"] == "degraded" and body["checks"] == {"api": "ok"} and body["version"]
    assert set(body["components"]) == set(caps.COMPONENTS)
    assert body["components"]["atem"] == {"status": "mock", "detail": "", "required": True}
    assert body["capabilities"]["vision_framing"]["state"] == "disabled"
    assert body["capabilities"]["memory"]["state"] == "degraded"
    assert body["mock"] == ["atem"] and body["blocking"] == [] and body["required"] == "all"


def test_every_readiness_poll_feeds_the_health_watch(ready_rows):
    from app.main import app

    client = TestClient(app)
    ready_rows["rows"] = rows(mixer="down")
    ready_rows["required"] = ["atem"]
    client.get("/health/ready")

    events = ready_rows["watch"].history()
    assert [(e["component"], e["kind"], e["required"]) for e in events] == [
        ("mixer", "first_failure", False)
    ]


# -- failure and recovery events ------------------------------------------------------


@pytest.fixture
def watch(monkeypatch):
    published = []
    monkeypatch.setattr(transitions.event_bus, "publish", published.append)
    clock = Clock()
    watch = HealthWatch(clock=clock, wall_clock=lambda: 1_800_000_000.0)
    return watch, clock, published


def kinds(events, component="atem"):
    return [e["payload"]["kind"] for e in events if e["payload"]["component"] == component]


def test_first_failure_sustained_failure_and_recovery_share_one_id(watch):
    watch, clock, published = watch
    watch.observe(rows())
    watch.observe(rows(atem="down"))
    for _ in range(11):
        clock.now += 10
        watch.observe(rows(atem="down"))
    clock.now += 10
    watch.observe(rows())
    clock.now += 10
    watch.observe(rows())

    assert kinds(published) == ["first_failure", "sustained_failure", "recovery"]
    assert {e["event"] for e in published} == {"COMPONENT_HEALTH"}
    first, sustained, recovery = (e["payload"] for e in published)
    assert first["correlation_id"] and first["correlation_id"] == sustained["correlation_id"]
    assert recovery["correlation_id"] == first["correlation_id"]
    assert first["status"] == "down" and first["previous"] is None and first["failing_seconds"] == 0
    assert sustained["failing_seconds"] == 60 and sustained["failed_observations"] == 7
    assert (
        recovery["status"] == "ok"
        and recovery["previous"] == "down"
        and recovery["failing_seconds"] == 130
    )
    assert first["last_ok_seconds_ago"] == 0 and sustained["last_ok_seconds_ago"] == 60


def test_a_long_failure_is_repeated_only_at_the_reminder_interval(watch, monkeypatch):
    watch, clock, published = watch
    _set(monkeypatch, health_sustained_seconds=60.0, health_reminder_seconds=300.0)
    watch.observe(rows(atem="down"))
    for _ in range(360):  # an hour of ten-second polls
        clock.now += 10
        watch.observe(rows(atem="down"))

    assert kinds(published) == ["first_failure"] + ["sustained_failure"] * 12
    assert len(published) == 13, "one line every five minutes, not one per poll"


def test_a_component_that_keeps_flipping_is_one_failure(watch):
    watch, clock, published = watch
    for step in range(40):
        clock.now += 5
        watch.observe(rows(atem="down" if step % 2 == 0 else "ok"))

    assert kinds(published)[:1] == ["first_failure"]
    assert "recovery" not in kinds(published), "seen working once is not recovered"
    assert len({e["payload"]["correlation_id"] for e in published}) == 1
    assert watch.status()["components"]["atem"]["failures"] == 1


def test_a_change_of_status_inside_a_failure_is_announced_at_a_bounded_rate(watch):
    watch, clock, published = watch
    watch.observe(rows(vision="degraded"))
    clock.now += 5
    watch.observe(rows(vision="down"))
    for step in range(10):  # flipping every 2 s for 20 s
        clock.now += 2
        watch.observe(rows(vision="degraded" if step % 2 == 0 else "down"))

    assert kinds(published, "vision") == ["first_failure", "changed"]
    changed = published[1]["payload"]
    assert (changed["previous"], changed["status"]) == ("degraded", "down")

    clock.now += 30
    watch.observe(rows(vision="degraded"))
    assert kinds(published, "vision")[-1] == "changed"


def test_off_and_mock_are_not_failures_and_starting_broken_is_one(watch):
    watch, clock, published = watch
    watch.observe(rows(vision="off", atem="mock", memory="degraded"))

    assert [(e["payload"]["component"], e["payload"]["kind"]) for e in published] == [
        ("memory", "first_failure")
    ]
    assert published[0]["payload"]["last_ok_seconds_ago"] is None, "it has never been seen working"


def test_each_component_has_its_own_failure(watch):
    watch, clock, published = watch
    watch.observe(rows(atem="down", mixer="down"))

    ids = {e["payload"]["component"]: e["payload"]["correlation_id"] for e in published}
    assert set(ids) == {"atem", "mixer"} and ids["atem"] != ids["mixer"]
    assert watch.status()["failing"] == ["atem", "mixer"]


def test_recovery_needs_time_as_well_as_two_good_readings(watch):
    watch, clock, published = watch
    watch.observe(rows(atem="down"))
    for _ in range(300):  # a fast poller: one bad reading, then two good, over and over
        clock.now += 0.1
        watch.observe(rows(atem="down"))
        for _ in range(2):
            clock.now += 0.1
            watch.observe(rows())

    assert kinds(published)[0] == "first_failure" and "recovery" not in kinds(published)
    assert len({e["payload"]["correlation_id"] for e in published}) == 1, "still one failure"

    for _ in range(3):
        clock.now += transitions.RECOVERY_MIN_SECONDS / 2
        watch.observe(rows())
    assert kinds(published)[-1] == "recovery"


def test_a_component_that_stops_reporting_is_a_failure_not_a_pass(watch):
    watch, clock, published = watch
    watch.observe(rows())
    silent = rows()
    del silent["mixer"]
    silent["atem"] = {"detail": "a row with no status"}

    watch.observe(silent)

    seen = {e["payload"]["component"]: e["payload"] for e in published}
    assert set(seen) == {"atem", "mixer"}
    assert seen["mixer"]["status"] == "unknown" and seen["mixer"]["detail"] == "not reporting"
    assert seen["atem"]["kind"] == "first_failure" and seen["atem"]["status"] == "unknown"


def test_the_history_is_bounded_and_the_status_counts(watch):
    watch, clock, published = watch
    for cycle in range(150):
        clock.now += 60
        watch.observe(rows(atem="down"))
        clock.now += 60
        watch.observe(rows())
        clock.now += 60
        watch.observe(rows())

    assert len(watch.history(1000)) == transitions.HISTORY_SIZE
    assert len(watch.history(5)) == 5 and watch.history(5)[-1]["kind"] == "recovery"
    status = watch.status()["components"]["atem"]
    assert (status["failures"], status["recoveries"], status["correlation_id"]) == (150, 150, None)


def test_events_carry_the_public_row_and_nothing_else(watch):
    watch, clock, published = watch
    components = rows()
    components["cameras"] = {
        "status": "down",
        "detail": "0/1 verified; 0/1 reachable",
        "cameras": [
            {"camera_id": 1, "host": "192.0.2.201", "connection_detail": "refused by 192.0.2.201"}
        ],
    }

    watch.observe(components)

    payload = published[0]["payload"]
    assert payload["detail"] == "0/1 verified; 0/1 reachable"
    assert "192.0.2.201" not in json.dumps(published) and "192.0.2.201" not in json.dumps(
        watch.history()
    )


def test_events_say_how_often_it_has_retried_and_when_it_tries_next(watch):
    watch, _clock, published = watch
    watch.observe(
        rows(atem="down", mixer="down"),
        retries={"atem": {"retries": 4, "next_retry_seconds": 7.5}},
    )

    by_component = {e["payload"]["component"]: e["payload"] for e in published}
    assert by_component["atem"]["retries"] == 4
    assert by_component["atem"]["next_retry_seconds"] == 7.5
    assert by_component["mixer"]["retries"] is None, "a component that keeps no count says so"
    assert by_component["mixer"]["next_retry_seconds"] is None


def test_retry_numbers_are_read_from_each_service_and_are_only_numbers(monkeypatch):
    from app.health import retries

    readers = {
        "atem": lambda: retries._entry(3, 12.34),
        "easyworship": lambda: retries._entry("192.0.2.10", "soon"),
        "vision": lambda: retries._combined(
            [retries._entry(2, None), retries._entry(5, 9.0), retries._entry(None, 4.0)]
        ),
        "memory": Mock(side_effect=RuntimeError("could not reach 192.0.2.20")),
    }
    monkeypatch.setattr(retries, "READERS", readers)

    state = retries.retry_state()

    assert state["atem"] == {"retries": 3, "next_retry_seconds": 12.3}
    assert state["easyworship"] == {"retries": None, "next_retry_seconds": None}
    assert state["vision"] == {"retries": 7, "next_retry_seconds": 4.0}
    assert "memory" not in state, "a status that cannot be read is left out, not guessed"
    assert "192.0.2" not in json.dumps(state)


async def test_the_real_services_report_retry_numbers_without_their_addresses():
    from app.health import retries

    state = retries.retry_state()

    assert set(state) <= set(retries.READERS) and set(retries.READERS) <= set(caps.COMPONENTS)
    assert {"atem", "mixer", "memory", "ai_director"} <= set(state)
    for entry in state.values():
        assert set(entry) == {"retries", "next_retry_seconds"}
        assert all(v is None or isinstance(v, (int, float)) for v in entry.values())


async def test_the_watch_reads_only_when_nobody_else_has(monkeypatch):
    _set(monkeypatch, health_watch_interval_seconds=0.02)
    watch = HealthWatch()
    reads = []

    async def read():
        reads.append(1)
        watch.observe(rows())

    await watch.start(read)
    await asyncio.sleep(0.09)
    quiet = len(reads)
    for _ in range(10):  # the operator's panel is polling readiness
        watch.observe(rows())
        await asyncio.sleep(0.01)
    busy = len(reads) - quiet
    await watch.stop()

    assert quiet >= 2 and busy == 0


async def test_the_watch_outlives_a_read_that_fails_and_can_be_switched_off(monkeypatch):
    _set(monkeypatch, health_watch_interval_seconds=0.01)
    watch = HealthWatch()
    read = AsyncMock(side_effect=RuntimeError("probe blew up at 192.0.2.9"))

    await watch.start(read)
    await asyncio.sleep(0.05)
    assert read.await_count >= 2 and not watch._task.done()
    await watch.stop()
    await watch.stop()

    _set(monkeypatch, health_watch_interval_seconds=0)
    await watch.start(read)
    assert watch._task is None


# -- the pre-service check: each piece of evidence -------------------------------------


def status_of(check):
    return check["status"]


@pytest.mark.parametrize(
    "info, status, detail",
    [
        (
            {"state": "ready", "resolution": "640x360", "fps": 1.0, "age": 0.4},
            "pass",
            "640x360 at 1.0 fps, last frame 0.4s ago",
        ),
        ({"state": "connecting"}, "warn", "connecting; no frame yet"),
        ({"state": "disabled"}, "skip", "this input is switched off"),
        ({"state": "stale", "age": 9.0}, "fail", "stale: no fresh frame"),
        ({"state": "auth_failed", "failure": "auth_failed"}, "fail", "auth_failed: auth_failed"),
        (
            {"state": "empty_response", "failure": "empty_response"},
            "fail",
            "empty_response: empty_response",
        ),
    ],
)
def test_a_camera_passes_on_a_fresh_frame_and_nothing_less(info, status, detail):
    check = preflight._frame_check("camera_1", info)

    assert (check["status"], check["detail"]) == (status, detail)


async def test_vision_switched_off_is_skipped_and_on_with_no_input_fails(monkeypatch):
    _set(monkeypatch, vision_enabled=False)
    assert [status_of(c) for c in await preflight._vision_checks()] == ["skip"]

    _set(monkeypatch, vision_enabled=True)
    monkeypatch.setattr("app.vision.frame_capture.frame_capture.status", lambda: {})
    assert [status_of(c) for c in await preflight._vision_checks()] == ["fail"]


@pytest.mark.parametrize(
    "camera, status",
    [
        (
            {
                "camera_id": 1,
                "connected": True,
                "reachable": True,
                "connection_detail": "VISCA position inquiry succeeded",
                "connection_method": "visca",
            },
            "pass",
        ),
        (
            {
                "camera_id": 1,
                "connected": True,
                "reachable": True,
                "connection_detail": "HTTP camera endpoint responded (200)",
                "connection_method": "http",
            },
            "warn",
        ),
        (
            {
                "camera_id": 1,
                "host": "mock",
                "connected": False,
                "reachable": False,
                "connection_detail": "no active camera driver",
            },
            "warn",
        ),
        (
            {
                "camera_id": 1,
                "connected": False,
                "reachable": True,
                "connection_detail": "HTTP answered; control not verified",
            },
            "warn",
        ),
        (
            {
                "camera_id": 1,
                "connected": False,
                "reachable": False,
                "connection_detail": "no reply",
            },
            "fail",
        ),
    ],
)
def test_ptz_passes_only_when_the_camera_answered_an_inquiry(camera, status):
    assert preflight._ptz_check(camera)["status"] == status


@pytest.mark.parametrize(
    "status, expected",
    [
        (
            {
                "bridge_reachable": True,
                "connected": True,
                "state_fresh": True,
                "state_age_seconds": 0.5,
            },
            ["pass", "pass"],
        ),
        (
            {
                "bridge_reachable": True,
                "connected": False,
                "session_state": "hardware_disconnected",
            },
            ["pass", "fail"],
        ),
        ({"bridge_reachable": False, "connected": False}, ["fail", "fail"]),
        ({"bridge_reachable": None, "connected": False}, ["warn", "fail"]),
        ({"bridge_reachable": True, "connected": True, "state_fresh": False}, ["pass", "warn"]),
    ],
)
def test_a_bridge_that_answers_is_not_a_switcher_session(status, expected):
    assert [
        preflight._bridge_check(status)["status"],
        preflight._session_check(status)["status"],
    ] == expected


async def test_a_mock_switcher_is_a_warning_not_a_pass(monkeypatch):
    atem = SimpleNamespace(status=lambda: {"mock": True, "connected": True, "state_fresh": True})
    monkeypatch.setattr("app.dependencies.get_atem_service_instance", lambda: atem)

    checks = await preflight._atem_checks()

    assert [(c["status"], c["detail"]) for c in checks] == [
        ("warn", "a mock switcher is in use, not the ATEM")
    ]


@pytest.mark.parametrize(
    "status, expected",
    [
        ({"mock": True}, "warn"),
        ({"connected": False, "reconnect_attempts": 24}, "fail"),
        ({"connected": True, "stale": True, "last_meter_age": 12.0}, "fail"),
        ({"connected": True, "stale": False, "channels": {}}, "warn"),
        (
            {"connected": True, "stale": False, "channels": {1: {}, 2: {}}, "last_meter_age": 0.1},
            "pass",
        ),
    ],
)
def test_the_mixer_passes_on_meters_that_are_arriving(status, expected):
    assert preflight._mixer_check(status)["status"] == expected


def device(index, name, matches, hostapi="Windows WASAPI"):
    return {
        "index": index,
        "name": name,
        "max_input_channels": 16,
        "hostapi": hostapi,
        "matches_configured": matches,
    }


@pytest.mark.parametrize(
    "listing, index, status",
    [
        (
            {
                "devices": [],
                "note": "sounddevice (PortAudio) is not installed; USB capture is unavailable",
            },
            None,
            "fail",
        ),
        ({"devices": [device(3, "Microphone Array", False)], "note": None}, None, "fail"),
        ({"devices": [device(5, "Yamaha MGX16", True)], "note": None}, None, "pass"),
        (
            {
                "devices": [
                    device(5, "Yamaha MGX16", True),
                    device(9, "Yamaha MGX16", True, "ASIO"),
                ],
                "note": None,
            },
            None,
            "warn",
        ),
        (
            {
                "devices": [
                    device(5, "Yamaha MGX16", True),
                    device(9, "Yamaha MGX16", True, "ASIO"),
                ],
                "note": None,
            },
            9,
            "pass",
        ),
    ],
)
def test_the_audio_device_must_be_visible_and_unambiguous(monkeypatch, listing, index, status):
    _set(monkeypatch, mgx_usb_device_index=index)

    check = preflight._device_check(listing)

    assert check["status"] == status
    if status == "fail" and listing["devices"]:
        assert check["data"]["visible"] == [
            {"index": 3, "name": "Microphone Array", "hostapi": "Windows WASAPI"}
        ]


@pytest.mark.parametrize(
    "perception, status",
    [
        ({"usb_active": False, "usb_reopen_attempts": 4}, "fail"),
        ({"usb_active": True, "capture": {"stalled": True}}, "fail"),
        ({"usb_active": True, "capture": {"stalled": False, "sample_rate": 48000}}, "pass"),
    ],
)
def test_an_open_audio_device_passes_only_while_audio_arrives(perception, status):
    assert preflight._capture_check(perception)["status"] == status


@pytest.mark.parametrize(
    "status, expected, detail",
    [
        ({"driver": "MockDriver", "connected": True}, "warn", "a mock is in use, not EasyWorship"),
        (
            {"driver": "RemoteDriver", "connected": True, "confirms_actions": True},
            "pass",
            "connected (RemoteDriver); position is read back",
        ),
        (
            {"driver": "HttpAgentDriver", "connected": True, "confirms_actions": False},
            "warn",
            "connected when the app started (HttpAgentDriver); this driver cannot confirm that "
            "EasyWorship is still there or that a command was taken",
        ),
        (
            {"driver": "RemoteDriver", "connected": False, "connection": {"stage": "not_paired"}},
            "fail",
            "the service answers, but this device is not paired: approve it in EasyWorship",
        ),
        (
            {"driver": "RemoteDriver", "connected": False, "connection": {"stage": "not_found"}},
            "fail",
            "no EasyWorship server was found",
        ),
        (
            {"driver": "RemoteDriver", "connected": False, "connection": None},
            "fail",
            "not connected",
        ),
    ],
)
async def test_easyworship_says_how_far_the_connection_got(monkeypatch, status, expected, detail):
    monkeypatch.setattr("app.easyworship.service.easyworship_service.status", lambda: status)

    (check,) = await preflight._easyworship_checks()

    assert (check["status"], check["detail"]) == (expected, detail)


@pytest.mark.parametrize(
    "probe, state, blocker, expected",
    [
        ("down", "unavailable", None, ["fail"]),
        ("ok", "ready", None, ["pass", "pass"]),
        ("ok", "migration_blocked", "pgvector_not_installed", ["pass", "warn"]),
        ("ok", "reachable", None, ["pass", "fail"]),
        ("ok", "unknown", None, ["pass", "warn"]),
    ],
)
def test_a_database_that_answers_is_not_a_migrated_one(
    monkeypatch, probe, state, blocker, expected
):
    from app.memory import capability

    gate = Mock(status=Mock(return_value={"state": state, "blocker": blocker}))
    monkeypatch.setattr(capability, "memory_capability", gate)
    monkeypatch.setattr(
        registry, "_database_probe", lambda: {"status": probe, "detail": "reachable in 2 ms"}
    )

    checks = preflight._database_checks_blocking()

    assert [c["status"] for c in checks] == expected
    gate.refresh.assert_not_called(), "reading the gate must not reopen it"
    if blocker:
        assert "pgvector is not installed on the database server" in checks[1]["detail"]


@pytest.mark.parametrize(
    "latency, status",
    [
        ({"samples": 3, "p50_ms": 900.0, "p95_ms": 950.0}, "skip"),
        ({"samples": 30, "p50_ms": 900.0, "p95_ms": 1400.0}, "pass"),
        ({"samples": 30, "p50_ms": 2400.0, "p95_ms": 3600.0}, "fail"),
    ],
)
def test_latency_is_judged_against_the_deadline(monkeypatch, latency, status):
    _set(
        monkeypatch,
        ai_director_deadline_seconds=3.0,
        ai_director_autonomous_max_latency_seconds=5.0,
    )

    assert preflight._latency_check(latency)["status"] == status


def test_a_model_inside_a_long_deadline_but_too_slow_to_act_alone_is_a_warning(monkeypatch):
    _set(
        monkeypatch,
        ai_director_deadline_seconds=12.0,
        ai_director_autonomous_max_latency_seconds=5.0,
    )

    check = preflight._latency_check({"samples": 30, "p50_ms": 6000.0, "p95_ms": 8000.0})

    assert check["status"] == "warn" and "ask for approval" in check["detail"]


@pytest.mark.parametrize(
    "state, status",
    [
        ("warm", "pass"),
        ("warming", "warn"),
        ("unknown", "warn"),
        ("missing", "fail"),
        ("unreachable", "fail"),
    ],
)
async def test_the_model_passes_only_when_it_is_loaded(monkeypatch, state, status):
    from app.agents import director_model

    _set(monkeypatch, enable_ai_director=True)
    model = Mock(status=Mock(return_value={"state": state, "model": "qwen-test:latest"}))
    monkeypatch.setattr(director_model, "director_model_state", model)
    probe = AsyncMock(side_effect=AssertionError("no inference unless asked"))
    monkeypatch.setattr("app.agents.llm.check_ollama_connection", probe)

    checks = await preflight._model_checks(deep=False)

    assert checks[0]["status"] == status and checks[0]["detail"].startswith("qwen-test:latest: ")
    assert [c["id"] for c in checks] == ["model", "model_latency"]


async def test_the_test_inference_runs_only_when_asked(monkeypatch):
    from app.agents import director_model

    _set(monkeypatch, enable_ai_director=True)
    monkeypatch.setattr(
        director_model, "director_model_state", Mock(status=Mock(return_value={"state": "warm"}))
    )
    directors_model = object()
    monkeypatch.setattr("app.agents.llm.get_director_llm", lambda: directors_model)
    answers = [
        SimpleNamespace(content="{}"),
        httpx.ConnectError("refused by 192.0.2.9:11434"),
        asyncio.TimeoutError(),
        SimpleNamespace(content=""),
    ]
    asked = AsyncMock(side_effect=answers)
    monkeypatch.setattr("app.agents.llm.invoke_llm", asked)
    monkeypatch.setattr(
        "app.agents.llm.check_ollama_connection",
        AsyncMock(side_effect=AssertionError("that tests the assistant's model")),
    )

    good = await preflight._model_checks(deep=True)
    bad = (await preflight._model_checks(deep=True))[-1]
    slow = await preflight._model_checks(deep=True)
    empty = (await preflight._model_checks(deep=True))[-1]

    assert (good[-1]["id"], good[-1]["status"]) == ("model_inference", "pass")
    assert asked.await_args.args[0] is directors_model, "the director's model, not another"
    assert asked.await_args.kwargs["timeout"] == preflight.DEEP_INFERENCE_SECONDS
    assert preflight.DEEP_INFERENCE_SECONDS < preflight.GROUP_TIMEOUT_SECONDS
    assert (bad["status"], bad["detail"]) == ("fail", "failed (ConnectError)")
    assert (slow[-1]["status"], slow[-1]["detail"]) == ("fail", "no answer within 15s")
    assert [c["id"] for c in slow] == [
        "model",
        "model_latency",
        "model_inference",
    ], "a slow answer is its own failure; the other model checks are kept"
    assert empty["status"] == "fail"

    _set(monkeypatch, enable_ai_director=False)
    assert [c["status"] for c in await preflight._model_checks(deep=True)] == ["skip"]


# -- the route to the camera -----------------------------------------------------------


@pytest.mark.parametrize(
    "local, networks, status, on_link",
    [
        ("192.0.2.200", {"192.0.2.200": ipaddress.ip_network("192.0.2.0/24")}, "pass", True),
        (
            "198.51.100.19",
            {"198.51.100.19": ipaddress.ip_network("198.51.100.0/22")},
            "warn",
            False,
        ),
        ("192.0.2.200", None, "pass", None),
        (None, None, "fail", None),
    ],
    ids=["same network", "only through the router", "netmask unknown", "no route"],
)
def test_the_route_to_the_camera(monkeypatch, local, networks, status, on_link):
    monkeypatch.setattr(preflight, "_local_address_for", lambda host: local)

    check = preflight._route_check(1, "192.0.2.201", networks)

    assert check["status"] == status
    if status == "warn":
        assert "this PC needs an address there" in check["detail"]
    if local:
        assert check["data"]["local"] == local and check["data"].get("on_link") == on_link


@pytest.mark.parametrize(
    "report, status, detail",
    [
        (
            {
                "status": "not_ready",
                "mock": [],
                "blocking": [{"component": "vision", "reason": "required, but switched off"}],
            },
            "fail",
            "not ready: vision required, but switched off",
        ),
        (
            {"status": "ready", "mock": ["atem", "mixer"], "blocking": []},
            "warn",
            "running on mocks: atem, mixer",
        ),
        (
            {"status": "degraded", "mock": [], "blocking": []},
            "warn",
            "degraded; see the components",
        ),
        (
            {"status": "ready", "mock": [], "blocking": []},
            "pass",
            "every required component is working",
        ),
    ],
    ids=["not ready", "ready on mocks", "degraded", "ready"],
)
async def test_the_check_cannot_pass_while_the_system_is_not_ready_or_on_mocks(
    monkeypatch, report, status, detail
):
    monkeypatch.setattr(registry, "readiness_report", AsyncMock(return_value=report))

    result = await preflight.run_system_preflight(
        groups={
            "readiness": preflight._readiness_checks,
            "skipped": group(("x", "vision", "Camera frames", "skip", "switched off")),
        }
    )

    (check,) = [c for c in result["checks"] if c["id"] == "readiness"]
    assert (check["status"], check["detail"], check["required"]) == (status, detail, True)
    assert result["status"] == status, "a required part that is skipped cannot make it pass"


def test_no_key_in_force_is_not_reported_as_keys_set(monkeypatch):
    _set(monkeypatch, api_auth_enabled=True, api_key="", api_admin_key="")
    assert preflight._keys_check()["status"] == "warn"
    _set(monkeypatch, api_auth_enabled=False, api_key="operator-key-0123456789abcdef")
    assert preflight._keys_check()["status"] == "warn"
    _set(monkeypatch, api_auth_enabled=True)
    assert preflight._keys_check()["status"] == "pass"


def test_mock_cameras_are_a_mock_row_and_real_ones_beside_them_are_judged_alone():
    mock = {
        "camera_id": 2,
        "host": "mock",
        "connected": False,
        "reachable": False,
        "connection_detail": "no active camera driver",
    }
    real = {
        "camera_id": 1,
        "host": "192.0.2.201",
        "connected": True,
        "reachable": True,
        "connection_detail": "VISCA position inquiry succeeded",
    }

    only_mocks = registry._camera_component([mock])
    mixed = registry._camera_component([real, mock])
    broken = registry._camera_component([{**real, "connected": False, "reachable": False}, mock])

    assert only_mocks["status"] == "mock", "a mock camera is a mock, not a camera that is down"
    assert (mixed["status"], mixed["detail"]) == ("ok", "1/1 verified; 1/1 reachable")
    assert broken["status"] == "down", "a mock beside it does not excuse a real camera"
    assert "192.0.2.201" not in json.dumps([only_mocks, mixed, broken])
    assert len(mixed["cameras"]) == 2


def test_a_camera_configured_by_name_is_not_looked_up(monkeypatch):
    asked = Mock()
    monkeypatch.setattr(preflight, "_local_address_for", asked)

    check = preflight._route_check(1, "camera-1.example", None)

    assert check["status"] == "skip" and "by name" in check["detail"]
    asked.assert_not_called()


async def test_requests_that_overlap_share_one_run(monkeypatch):
    started, release = [], asyncio.Event()

    async def one_run(deep=False, groups=None):
        started.append(deep)
        number = len(started)
        await release.wait()
        return {"status": "pass", "deep": deep, "run": number}

    monkeypatch.setattr(preflight, "run_system_preflight", one_run)

    first = asyncio.ensure_future(preflight.run_shared())
    second = asyncio.ensure_future(preflight.run_shared())
    deep = asyncio.ensure_future(preflight.run_shared(deep=True))
    for _ in range(5):
        await asyncio.sleep(0)
    release.set()

    assert await first == await second
    assert (await first)["deep"] is False and (await deep)["deep"] is True
    assert sorted(started) == [False, True], "one run of each kind, not one per request"
    assert preflight._running == {}
    assert (await preflight.run_shared())["run"] == 3, "the next request runs again"


async def test_a_run_that_fails_does_not_block_the_next(monkeypatch):
    monkeypatch.setattr(preflight, "run_system_preflight", AsyncMock(side_effect=RuntimeError))
    with pytest.raises(RuntimeError):
        await preflight.run_shared()
    monkeypatch.setattr(
        preflight, "run_system_preflight", AsyncMock(return_value={"status": "pass"})
    )
    assert await preflight.run_shared() == {"status": "pass"}


def test_asking_the_routing_table_sends_nothing(monkeypatch):
    sent = []

    class Socket:
        def __init__(self, family, kind):
            self.kind = kind

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def connect(self, address):
            self.address = address

        def getsockname(self):
            return ("192.0.2.200", 50000)

        def send(self, *a):
            sent.append(a)

        sendto = send

    monkeypatch.setattr(preflight.socket, "socket", Socket)

    assert preflight._local_address_for("192.0.2.201") == "192.0.2.200"
    assert sent == []


def test_mock_cameras_and_cameras_with_no_address_have_no_route_to_check(monkeypatch):
    from app.rig.profile import CameraSpec

    cameras = [
        CameraSpec(id=1, driver="mock", host="192.0.2.201", atem_input=1),
        CameraSpec(id=2, atem_input=3),
    ]
    monkeypatch.setattr(rig_profile, "rig", lambda: RigProfile(cameras=cameras))
    monkeypatch.setattr(
        preflight, "_local_address_for", Mock(side_effect=AssertionError("not asked"))
    )

    assert [c["status"] for c in preflight._network_checks_blocking()] == ["skip"]


# -- the pre-service check as a whole ---------------------------------------------------


def group(*checks):
    async def run():
        return [preflight._check(*check) for check in checks]

    return run


@pytest.mark.parametrize(
    "required, checks, expected",
    [
        (None, [("a", "atem", "A", "pass", "")], "pass"),
        (None, [("a", "atem", "A", "pass", ""), ("m", "mixer", "M", "skip", "")], "pass"),
        (None, [("a", "atem", "A", "warn", "")], "warn"),
        (None, [("a", "mixer", "A", "fail", "")], "fail"),
        (["atem"], [("a", "mixer", "A", "fail", "")], "warn"),
        (["atem"], [("a", "atem", "A", "fail", "")], "fail"),
        (["atem"], [("c", "configuration", "C", "fail", "")], "fail"),
    ],
)
async def test_only_a_required_check_can_fail_the_whole(monkeypatch, required, checks, expected):
    monkeypatch.setattr(registry, "required_components", lambda: required)

    result = await preflight.run_system_preflight(groups={"g": group(*checks)})

    assert result["status"] == expected


async def test_the_answer_says_it_changed_nothing_and_counts_its_checks(monkeypatch):
    monkeypatch.setattr(registry, "required_components", lambda: ["atem"])
    groups = {
        "atem": group(("atem_session", "atem", "ATEM", "pass", "connected")),
        "mixer": group(("mixer_feed", "mixer", "Mixer", "fail", "not connected")),
        "vision": group(("frames", "vision", "Frames", "skip", "off")),
    }

    result = await preflight.run_system_preflight(groups=groups)

    assert result["read_only"] is True and result["deep"] is False
    assert (
        "no camera was moved" in result["nothing_changed"] and len(result["nothing_changed"]) == 6
    )
    assert result["summary"] == {"pass": 1, "warn": 0, "fail": 1, "skip": 1}
    assert [(c["id"], c["required"]) for c in result["checks"]] == [
        ("atem_session", True),
        ("mixer_feed", False),
        ("frames", False),
    ]


async def test_a_check_that_cannot_run_is_a_finding_and_the_rest_still_run(monkeypatch):
    monkeypatch.setattr(registry, "required_components", lambda: None)
    monkeypatch.setattr(preflight, "GROUP_TIMEOUT_SECONDS", 0.05)

    async def explodes():
        raise ConnectionError("refused by 192.0.2.44:9000 with token abc123")

    async def hangs():
        await asyncio.sleep(5)

    groups = {
        "mixer": explodes,
        "atem": hangs,
        "vision": group(("frames", "vision", "Frames", "pass", "ok")),
    }
    result = await preflight.run_system_preflight(groups=groups)

    by_group = {c["group"]: c for c in result["checks"]}
    assert by_group["mixer"]["status"] == "fail"
    assert by_group["mixer"]["detail"] == "the check could not run (ConnectionError)"
    assert by_group["atem"]["detail"] == "did not finish within 0s"
    assert by_group["vision"]["status"] == "pass"
    assert "192.0.2.44" not in json.dumps(result) and "abc123" not in json.dumps(result)


async def test_placeholder_secrets_fail_unless_everything_is_a_mock(monkeypatch):
    from app.director import ai_director_runtime as runtime_module
    from app.security import auth, secrets_check

    monkeypatch.setattr(auth, "startup_auth_check", lambda: ["API_ADMIN_KEY is empty"])
    monkeypatch.setattr(secrets_check, "placeholder_secret_problems", lambda s: [])
    monkeypatch.setattr(runtime_module, "ai_director_runtime", SimpleNamespace(mode="ai_directed"))
    _set(monkeypatch, enable_mock_atem=True, enable_mock_mixer=True, enable_mock_easyworship=True)
    _set(monkeypatch, service_auto_start_enabled=True)

    mocked = {c["id"]: c for c in await preflight._configuration_checks()}
    _set(monkeypatch, enable_mock_atem=False)
    real = {c["id"]: c for c in await preflight._configuration_checks()}

    assert mocked["security"]["status"] == "warn" and real["security"]["status"] == "fail"
    assert real["security"]["data"]["problems"] == ["API_ADMIN_KEY is empty"]
    assert (
        real["ai_mode"]["status"] == "warn" and "acts without approval" in real["ai_mode"]["detail"]
    )
    assert real["auto_start"]["status"] == "warn"


def test_load_is_measured_only_when_it_can_be(monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "psutil", None)
    assert [c["status"] for c in preflight._resource_checks_blocking()] == ["skip"]

    busy = SimpleNamespace(
        cpu_percent=lambda interval: 91.0, virtual_memory=lambda: SimpleNamespace(percent=55.0)
    )
    monkeypatch.setitem(sys.modules, "psutil", busy)
    (check,) = preflight._resource_checks_blocking()
    assert check["status"] == "warn" and check["data"] == {"cpu_percent": 91.0, "ram_percent": 55.0}

    calm = SimpleNamespace(
        cpu_percent=lambda interval: 20.0, virtual_memory=lambda: SimpleNamespace(percent=55.0)
    )
    monkeypatch.setitem(sys.modules, "psutil", calm)
    assert [c["status"] for c in preflight._resource_checks_blocking()] == ["pass"]


# -- the API and the command line --------------------------------------------------------


@pytest.fixture
def api(monkeypatch):
    from app.main import app

    for name, value in {
        "api_auth_enabled": True,
        "api_allow_unauthenticated_reads": False,
        "api_key": "operator-key-0123456789abcdef",
        "api_admin_key": "admin-key-0123456789abcdef",
    }.items():
        monkeypatch.setitem(settings.__dict__, name, value)
    ran = AsyncMock(return_value={"status": "pass", "checks": [], "read_only": True})
    monkeypatch.setattr(preflight, "run_system_preflight", ran)
    return TestClient(app), ran


def test_the_pre_service_check_needs_a_key_and_is_a_read(api):
    client, ran = api
    key = {"X-API-Key": "operator-key-0123456789abcdef"}

    assert client.get("/system/preflight").status_code == 401
    assert client.get("/system/health/events").status_code == 401
    ran.assert_not_awaited()

    assert client.get("/system/preflight", headers=key).json()["status"] == "pass"
    ran.assert_awaited_once_with(deep=False)
    client.get("/api/v1/system/preflight?deep=true", headers=key)
    ran.assert_awaited_with(deep=True)
    assert client.post("/system/preflight", headers=key).status_code == 405


def test_a_caller_with_no_key_cannot_put_the_model_to_work(api, monkeypatch):
    client, ran = api
    monkeypatch.setitem(settings.__dict__, "api_allow_unauthenticated_reads", True)

    assert client.get("/system/preflight?deep=true").status_code == 200
    ran.assert_awaited_with(deep=False)

    client.get(
        "/system/preflight?deep=true", headers={"X-API-Key": "operator-key-0123456789abcdef"}
    )
    ran.assert_awaited_with(deep=True)


def test_the_health_events_route_returns_the_watch(api, monkeypatch):
    client, _ = api
    watch = HealthWatch()
    monkeypatch.setattr(transitions, "health_watch", watch)
    monkeypatch.setattr(transitions.event_bus, "publish", lambda message: None)
    watch.observe(rows(mixer="down"))

    body = client.get(
        "/system/health/events?limit=10", headers={"X-API-Key": "operator-key-0123456789abcdef"}
    ).json()

    assert body["failing"] == ["mixer"] and body["observations"] == 1
    assert [(e["component"], e["kind"]) for e in body["events"]] == [("mixer", "first_failure")]
    assert (
        client.get(
            "/system/health/events?limit=0", headers={"X-API-Key": "operator-key-0123456789abcdef"}
        ).status_code
        == 422
    )


READY = {
    "status": "not_ready",
    "blocking": [{"component": "atem", "reason": "down"}],
    "mock": ["mixer"],
    "capabilities": {
        "manual_control": {
            "label": "Manual control from the app",
            "state": "unavailable",
            "detail": "atem down",
        },
        "presentation": {"label": "Presentation (slides)", "state": "available", "detail": ""},
    },
}
PREFLIGHT = {
    "status": "fail",
    "version": "1.1.0",
    "summary": {"pass": 1, "warn": 0, "fail": 1, "skip": 0},
    "nothing_changed": ["no camera was moved", "no cut or transition was made"],
    "checks": [
        {
            "id": "atem_session",
            "group": "atem",
            "label": "ATEM switcher session",
            "status": "fail",
            "detail": "not connected",
            "required": True,
        },
        {
            "id": "frames_camera_1",
            "group": "vision",
            "label": "Camera frames: camera_1",
            "status": "pass",
            "detail": "640x360",
            "required": False,
        },
    ],
}


def backend(preflight_status=200, seen=None):
    def handle(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        if request.url.path == "/health/ready":
            return httpx.Response(200, json=READY)
        return httpx.Response(
            preflight_status,
            json=PREFLIGHT if preflight_status == 200 else {"detail": "Invalid API key"},
        )

    return httpx.MockTransport(handle)


def run_cli(argv, transport):
    import scripts.preflight as cli

    out = io.StringIO()
    code = cli.main(argv, transport=transport, out=out)
    return code, out.getvalue()


def test_the_command_line_prints_the_check_and_exits_with_its_verdict(monkeypatch):
    monkeypatch.setenv("API_KEY", "operator-key-0123456789abcdef")
    seen = []

    code, text = run_cli(["--deep"], backend(seen=seen))

    assert code == 2
    assert "Readiness: not_ready    Preflight: fail" in text
    assert "not ready because: atem down" in text
    assert "MOCK in use (not the real equipment): mixer" in text
    assert "unavailable  Manual control from the app  (atem down)" in text
    assert "FAIL  ATEM switcher session: not connected" in text
    assert "PASS  Camera frames: camera_1 (optional): 640x360" in text
    assert "Nothing was changed: no camera was moved; no cut or transition was made." in text
    assert [r.method for r in seen] == ["GET", "GET"] and seen[1].url.params["deep"] == "true"
    assert seen[1].headers["x-api-key"] == "operator-key-0123456789abcdef"
    assert "x-api-key" not in seen[0].headers, "the public readiness read is not sent the key"
    assert "operator-key" not in text, "the key is sent, never shown"


@pytest.mark.parametrize(
    "readiness, status, code",
    [
        ("ready", "pass", 0),
        ("degraded", "warn", 1),
        ("ready", "fail", 2),
        ("not_ready", "pass", 2),
        ("not_ready", "warn", 2),
    ],
)
def test_the_exit_code_follows_the_verdict(monkeypatch, readiness, status, code):
    monkeypatch.delenv("API_KEY", raising=False)
    monkeypatch.setitem(READY, "status", readiness)
    monkeypatch.setitem(PREFLIGHT, "status", status)

    assert run_cli([], backend())[0] == code, "never better than failed while not ready"


def test_the_command_line_does_not_mistake_another_server_for_the_backend(monkeypatch):
    monkeypatch.delenv("API_KEY", raising=False)
    for body in ("<html>router login</html>", "[]"):
        code, text = run_cli([], httpx.MockTransport(lambda r, b=body: httpx.Response(200, text=b)))
        assert code == 3 and "not as the Church Production Director does" in text


def test_the_command_line_says_when_it_could_not_ask(monkeypatch):
    monkeypatch.setenv("CHURCH_KEY", "wrong-key-0123456789")

    def refuse(request):
        raise httpx.ConnectError("refused")

    code, text = run_cli(["--url", "http://127.0.0.1:8000"], httpx.MockTransport(refuse))
    assert (
        code == 3
        and text.strip() == "the backend at http://127.0.0.1:8000 did not answer (ConnectError)"
    )

    code, text = run_cli(["--key-env", "CHURCH_KEY"], backend(preflight_status=401))
    assert code == 3 and "refused the API key (HTTP 401); set CHURCH_KEY" in text
    assert "wrong-key" not in text


def test_the_command_line_can_print_the_raw_answers(monkeypatch):
    monkeypatch.delenv("API_KEY", raising=False)

    code, text = run_cli(["--json"], backend())

    assert json.loads(text) == {"ready": READY, "preflight": PREFLIGHT}
