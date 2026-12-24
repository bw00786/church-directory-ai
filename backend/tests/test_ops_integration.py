"""WO-OPS, integrated: the whole room on mocks, one thing broken at a time,
and no action taken on an input that cannot be trusted.

I01 all mock end to end; I02 one failed subsystem is not all dead; I03 the
operator panel and the backend use the same words; I04 no autonomous action
from invalid sensor inputs; I05 no secrets in logs.

Nothing here opens a socket: the switcher, mixer and EasyWorship are the
app's own mocks, the model is the in-process fake Ollama, the camera is a
list.
"""

import io
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from _fake_ollama import BASE_URL, CONTINUE, CUT_TO_PASTOR, MODEL, FakeOllama

import app.agents.director_model as director_model_module
import app.agents.llm as llm_module
from app.agents.director_model import DirectorModel
from app.ai.service_director import AIServiceDirector
from app.atem.service import AtemService
from app.config import settings
from app.database.schema_state import SchemaState
from app.diagnostics import system_preflight as preflight
from app.director.action_engine import ActionEngine
from app.director.action_models import DirectorAction, DirectorActionType
from app.director.ai_director_runtime import AIDirectorRuntime
from app.domain.observations import VisionObservation
from app.domain.service_context import ServiceContext, TranscriptLine
from app.easyworship.driver import MockDriver
from app.easyworship.service import EasyWorshipService
from app.health import capabilities as caps
from app.health import registry, transitions
from app.health.transitions import HealthWatch
from app.memory.capability import memory_capability
from app.mixer.service import MixerService
from app.policy.engine import PolicyEngine

REPO = Path(__file__).resolve().parents[2]
FIXTURE = REPO / "frontend" / "src" / "test" / "fixtures" / "health-ready.json"

READY_SCHEMA = SchemaState(
    has_table=True,
    columns=frozenset({"id", "text", "embedding", "embedding_space", "metadata"}),
    pgvector_installed="0.8.1",
    indexes=tuple(f"memory_embedding_hnsw_{d}" for d in (256, 768, 1024, 1536)),
)
SET_PROGRAM_2 = (
    '{"decision": "transition", "confidence": 0.95, "reason": "slides", '
    '"actions": [{"type": "ATEM_SET_PROGRAM", "atem_input": 2}]}'
)
NEXT_SLIDE = (
    '{"decision": "transition", "confidence": 0.95, "reason": "next verse", '
    '"actions": [{"type": "EASYWORSHIP_NEXT_SLIDE"}]}'
)
CUT_AND_MOVE = (
    '{"decision": "transition", "confidence": 0.95, "reason": "pastor is speaking", '
    '"actions": [{"type": "ATEM_CUT"}, {"type": "PTZ_SELECT_ROLE", "camera_role": "pastor"}]}'
)


def _set(monkeypatch, **values):
    for name, value in values.items():
        monkeypatch.setitem(settings.__dict__, name, value)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Room:
    """Everything a service depends on, as the app's own mocks."""

    def __init__(self):
        self.moved = []
        self.published = []
        self.camera = {
            "camera_id": 1,
            "name": "Camera 1",
            "host": "192.0.2.201",
            "connected": True,
            "reachable": True,
            "connection_detail": "VISCA position inquiry succeeded",
            "connection_method": "visca",
        }
        self.frames = {
            "camera_1": {
                "state": "ready",
                "healthy": True,
                "fps": 1.0,
                "age": 0.4,
                "resolution": "640x360",
            }
        }

    async def report(self, required=None):
        components = await registry.component_health_async()
        self.watch.observe(components, required)
        return registry.build_report(components, required)

    def action(self, kind, **fields):
        return DirectorAction(type=kind, confidence=0.99, reason="test", **fields)


@pytest.fixture
async def room(monkeypatch):
    import app.dependencies as dependencies
    from app.cameras.service import camera_service

    room = Room()
    _set(
        monkeypatch, vision_enabled=True, enable_ai_director=True, ai_director_evidence_fusion=False
    )

    # The model: the fake Ollama, checked and loaded.
    room.ollama = FakeOllama()
    client = room.ollama.client()
    monkeypatch.setattr(llm_module, "get_director_llm", lambda: client)
    monkeypatch.setattr(llm_module, "ollama_base_url", lambda: BASE_URL)
    monkeypatch.setattr(
        llm_module, "director_backoff", llm_module.InferenceBackoff(prefix="AI_DIRECTOR")
    )
    _set(monkeypatch, ollama_fast_model=MODEL, ai_director_model="")
    memory = "app.memory.production_memory.memory_manager."
    monkeypatch.setattr(memory + "retrieve_similar_moments", lambda *a, **k: [])
    monkeypatch.setattr(memory + "summarize_house_style", lambda *a, **k: [])
    room.model = DirectorModel(transport=room.ollama.transport)
    monkeypatch.setattr(director_model_module, "director_model_state", room.model)
    await room.model.prepare()

    # The switcher, the mixer and EasyWorship: the app's mocks.
    room.atem = AtemService(mock=True)
    await room.atem.connect()
    monkeypatch.setattr(dependencies, "_atem_service", room.atem)
    room.mixer = MixerService(mock=True)
    monkeypatch.setattr("app.mixer.service.mixer_service", room.mixer)
    room.ew = EasyWorshipService(MockDriver())
    await room.ew.start()
    monkeypatch.setattr("app.easyworship.service.easyworship_service", room.ew)

    # One camera that answers, and one input delivering fresh frames.
    async def move_to_role(role):
        room.moved.append(role)
        return True

    monkeypatch.setattr(camera_service, "move_to_role", move_to_role)
    monkeypatch.setattr(camera_service, "list_cameras", lambda: [dict(room.camera)])
    monkeypatch.setattr(
        camera_service, "probe_cameras", AsyncMock(side_effect=lambda: [dict(room.camera)])
    )
    monkeypatch.setattr("app.vision.frame_capture.frame_capture.status", lambda: room.frames)

    # The database answers and is migrated.
    room.database = {"status": "ok", "detail": "reachable in 1 ms"}
    monkeypatch.setitem(registry.PROBES, "database", lambda: dict(room.database))
    monkeypatch.setitem(registry.PROBES, "voice", lambda: registry._component("off", "disabled"))
    # Whether a server address is configured depends on the machine's own
    # settings; the room has one (the fake above).
    monkeypatch.setitem(
        registry.PROBES, "ollama", lambda: registry._component("ok", "configured (static)")
    )
    memory_capability.note_schema(READY_SCHEMA)

    # The director: the real reasoner, queue, policy and action engine.
    room.clock = Clock()
    room.context = ServiceContext()
    room.director = AIServiceDirector()
    monkeypatch.setattr("app.director.ai_director_runtime.ai_service_director", room.director)
    monkeypatch.setattr("app.director.ai_director_runtime.service_context", room.context)
    monkeypatch.setattr("app.director.action_engine.service_context", room.context)
    policy = PolicyEngine(
        min_camera_hold_seconds=0,
        action_confidence_thresholds={
            "camera_change": 0.85,
            "slide_change": 0.85,
            "atem_transition": 0.85,
        },
    )
    room.engine = ActionEngine(policy, clock=room.clock)
    room.runtime = AIDirectorRuntime(action_engine=room.engine)
    monkeypatch.setattr(room.runtime, "_task", SimpleNamespace(), raising=False)
    monkeypatch.setattr("app.director.ai_director_runtime.ai_director_runtime", room.runtime)
    monkeypatch.setattr("app.director.ai_director_runtime.event_bus.publish", room.published.append)
    monkeypatch.setattr("app.director.action_engine.event_bus.publish", room.published.append)

    room.outcomes = []
    monkeypatch.setattr(
        "app.director.ai_director_runtime.cycle_log.log_action_outcome",
        lambda _cycle, action, status, detail=None: room.outcomes.append((action, status)),
    )

    room.watch = HealthWatch()
    monkeypatch.setattr(transitions, "health_watch", room.watch)
    monkeypatch.setattr(transitions.event_bus, "publish", room.published.append)
    try:
        yield room
    finally:
        await room.ew.stop()
        await room.atem.stop()


def event_names(room):
    return [message["event"] for message in room.published if isinstance(message, dict)]


def statuses(report):
    return {name: row["status"] for name, row in report["components"].items()}


def states(report):
    return {name: capability["state"] for name, capability in report["capabilities"].items()}


async def check_groups(skip=("network", "livestream", "host")):
    groups = {name: group for name, group in preflight._groups(False).items() if name not in skip}
    return await preflight.run_system_preflight(groups=groups)


# -- I01 all mock, end to end ---------------------------------------------------------


async def test_i01_the_whole_room_on_mocks_reports_itself_as_mocks(room, monkeypatch):
    report = await room.report()

    assert statuses(report) == {
        "database": "ok",
        "memory": "ok",
        "atem": "mock",
        "livestream": "off",
        "cameras": "ok",
        "easyworship": "mock",
        "mixer": "mock",
        "audio": "off",
        "ollama": "ok",
        "ai_director": "ok",
        "slide_verification": "off",
        "vision": "ok",
        "voice": "off",
    }
    assert report["mock"] == ["atem", "easyworship", "mixer"]
    assert states(report) == {
        "manual_control": "mock",
        "vision_framing": "available",
        "audio_cues": "mock",
        "presentation": "mock",
        "stream_telemetry": "disabled",
        "memory": "available",
        "advisory_ai": "available",
    }
    assert "COMPONENT_HEALTH" not in event_names(
        room
    ), "nothing is failing, so nothing is announced"

    live = await room.report(required=["atem", "easyworship", "mixer"])
    assert (
        live["status"] == "not_ready"
    ), "a rig that requires the switcher is not ready on a mock of it"
    assert {b["component"]: b["reason"] for b in live["blocking"]} == {
        "atem": "required, but running as a mock",
        "easyworship": "required, but running as a mock",
        "mixer": "required, but running as a mock",
    }


async def test_i01_the_pre_service_check_runs_on_mocks_and_says_so(room, monkeypatch):
    from app.diagnostics import network

    monkeypatch.setattr(registry, "_database_probe", lambda: dict(room.database))
    monkeypatch.setattr(transitions, "health_watch", room.watch)
    monkeypatch.setattr(
        "app.dependencies.get_atem_service_instance", lambda: room.atem, raising=False
    )
    dialled = AsyncMock(side_effect=AssertionError("a mock must not put probes on the network"))
    monkeypatch.setattr(network, "probe_network", dialled)
    refreshed = Mock(side_effect=AssertionError("the check must not reopen the memory gate"))
    monkeypatch.setattr(memory_capability, "refresh", refreshed)

    result = await check_groups(skip=("network", "host"))

    by_id = {check["id"]: check for check in result["checks"]}
    assert result["read_only"] is True and result["summary"]["fail"] == 0
    assert result["status"] == "warn", "mocks are warnings: this is not the real equipment"
    assert by_id["readiness"]["status"] == "warn"
    assert by_id["readiness"]["detail"] == "running on mocks: atem, easyworship, mixer"
    assert by_id["stream"]["status"] == "warn", "the mock's made-up stream settings are not a pass"
    assert not [c for c in result["checks"] if c["group"] == "livestream" and c["status"] == "pass"]
    dialled.assert_not_awaited()
    assert any("livestream group, real switcher only" in line for line in result["traffic"])
    assert by_id["atem_session"]["detail"] == "a mock switcher is in use, not the ATEM"
    assert by_id["mixer_feed"]["status"] == "warn" and by_id["easyworship"]["status"] == "warn"
    assert by_id["frames_camera_1"]["status"] == "pass" and by_id["ptz_1"]["status"] == "pass"
    assert by_id["database"]["status"] == "pass" and by_id["memory_schema"]["status"] == "pass"
    assert by_id["model"]["status"] == "pass" and by_id["model"]["detail"].endswith(": loaded")
    assert room.moved == [] and room.ew._driver.last_action is None, "the check moved nothing"


async def test_i01_a_decision_travels_from_the_model_to_the_mock_equipment(room):
    room.runtime.set_mode("assisted")
    room.ollama.reply = CUT_TO_PASTOR
    await room.runtime.tick()
    (pending,) = room.runtime.pending_proposals()
    assert room.moved == [], "assisted: nothing moves until the operator says so"

    approved = await room.runtime.approve_pending(pending["id"])
    assert approved["executed"] is True and room.moved == ["pastor"]

    before = (await room.atem.get_state()).program_input
    target = next(i.id for i in (await room.atem.get_state()).inputs if i.id != before)
    cut = await room.engine.execute(
        room.action(DirectorActionType.ATEM_SET_PROGRAM, parameters={"atem_input": target})
    )
    slide = await room.engine.execute(room.action(DirectorActionType.EASYWORSHIP_NEXT_SLIDE))

    assert cut.executed and (await room.atem.get_state()).program_input == target
    assert slide.executed and room.ew._driver.last_action is not None


# -- I02 one failed subsystem is not all dead -------------------------------------------


def break_atem(room, monkeypatch):
    room.atem.mock = False
    room.atem._connected = False
    room.atem._bridge_reachable = True


def break_mixer(room, monkeypatch):
    room.mixer.mock = False
    room.mixer._connected = False


def break_easyworship(room, monkeypatch):
    lost = {
        "driver": "RemoteDriver",
        "connected": False,
        "connection": {"stage": "service_unreachable"},
    }
    monkeypatch.setattr(room.ew, "status", lambda: lost)


def break_model(room, monkeypatch):
    room.model.state = "unreachable"


def break_database(room, monkeypatch):
    room.database = {"status": "down", "detail": "unreachable: OperationalError"}
    memory_capability.note_failure(ConnectionError("refused"), "store")


def break_vision(room, monkeypatch):
    room.frames = {"camera_1": {"state": "stale", "healthy": False, "fps": 0.0, "age": 40.0}}


def break_camera(room, monkeypatch):
    room.camera.update(connected=False, reachable=False, connection_detail="no reply")


BREAKS = {
    "atem": (break_atem, {"atem": "down"}, {"manual_control": "unavailable"}),
    "mixer": (break_mixer, {"mixer": "down"}, {"audio_cues": "unavailable"}),
    "easyworship": (break_easyworship, {"easyworship": "down"}, {"presentation": "unavailable"}),
    "model": (break_model, {"ai_director": "degraded"}, {"advisory_ai": "degraded"}),
    "database": (
        break_database,
        {"database": "down", "memory": "degraded"},
        {"memory": "unavailable"},
    ),
    "vision": (break_vision, {"vision": "down"}, {"vision_framing": "unavailable"}),
    "camera": (
        break_camera,
        {"cameras": "down"},
        {"manual_control": "degraded", "vision_framing": "unavailable"},
    ),
}


@pytest.mark.parametrize("broken", BREAKS)
async def test_i02_one_broken_subsystem_changes_its_own_rows_and_no_others(
    room, monkeypatch, broken
):
    break_it, changed_rows, changed_capabilities = BREAKS[broken]
    before = await room.report()
    room.published.clear()

    break_it(room, monkeypatch)
    after = await room.report()

    assert statuses(after) == {**statuses(before), **changed_rows}
    assert states(after) == {**states(before), **changed_capabilities}
    announced = [
        (m["payload"]["component"], m["payload"]["kind"])
        for m in room.published
        if m["event"] == "COMPONENT_HEALTH"
    ]
    assert announced == [
        (name, "first_failure") for name in changed_rows
    ], "one event per row, once"


@pytest.mark.parametrize("broken", BREAKS)
async def test_i02_the_rest_of_the_room_still_works(room, monkeypatch, broken):
    BREAKS[broken][0](room, monkeypatch)

    if broken != "camera":
        moved = await room.engine.execute(
            room.action(DirectorActionType.PTZ_SELECT_ROLE, target="pastor")
        )
        assert moved.executed and room.moved == ["pastor"]
    if broken != "easyworship":
        slide = await room.engine.execute(room.action(DirectorActionType.EASYWORSHIP_NEXT_SLIDE))
        assert slide.executed and room.ew._driver.last_action is not None
    if broken != "atem":
        state = await room.atem.get_state()
        target = next(i.id for i in state.inputs if i.id != state.program_input)
        cut = await room.engine.execute(
            room.action(DirectorActionType.ATEM_SET_PROGRAM, parameters={"atem_input": target})
        )
        assert cut.executed

    report = await room.report()
    working = [name for name, state in states(report).items() if state in ("available", "mock")]
    assert len(working) >= 3, "most of the room is still usable"


async def test_i02_a_switcher_that_is_down_fails_its_own_action_and_not_the_cycle(room):
    break_atem(room, None)
    room.runtime.set_mode("ai_directed")
    room.ollama.reply = CUT_AND_MOVE

    await room.runtime.tick()  # used to raise ConnectionError out of the tick

    assert room.moved == ["pastor"], "the camera move in the same decision still ran"
    failed = [m["payload"] for m in room.published if m["event"] == "AI_ACTION_FAILED"]
    assert [f["type"] for f in failed] == ["ATEM_CUT"]
    assert failed[0]["reason"] == (
        "did not complete (ConnectionError); the equipment may or may not have acted: "
        "check it before repeating"
    )
    assert room.runtime.pending_actions == [], "nothing is left looking approved and undone"
    outcomes = {a["type"]: status for a, status in room.outcomes}
    assert outcomes == {
        "ATEM_CUT": "failed",
        "PTZ_SELECT_ROLE": "executed",
    }, "an equipment failure is not recorded as the policy saying no"


async def test_i02_an_approval_that_cannot_be_carried_out_says_so(room):
    room.runtime.set_mode("assisted")
    room.ollama.reply = SET_PROGRAM_2
    await room.runtime.tick()
    (pending,) = room.runtime.pending_proposals()
    break_atem(room, None)

    result = await room.runtime.approve_pending(pending["id"])

    assert result["executed"] is False and "did not complete (ConnectionError)" in result["detail"]
    assert result["failed"] is True and result["approved"] is True
    assert [status for _action, status in room.outcomes] == [
        "pending_approval",
        "failed_after_approval",
    ]
    assert (
        room.context.current_atem_program is None
    ), "the context does not record a cut that did not happen"


# -- I03 the panel and the backend use the same words ------------------------------------


def frontend_source(*parts):
    return (REPO / "frontend" / "src").joinpath(*parts).read_text(encoding="utf-8")


def union_members(source, type_name):
    declared = re.search(rf"export type {type_name} =([^\n]+)", source)
    return set(re.findall(r"'([a-z_]+)'", declared.group(1)))


def test_i03_every_word_the_backend_can_say_has_a_place_on_the_panel():
    hook = frontend_source("hooks", "useHealth.ts")

    assert union_members(hook, "ComponentStatus") == {"ok", "degraded", "down", "off", "mock"}
    assert union_members(hook, "CapabilityState") == {
        caps.AVAILABLE,
        caps.DEGRADED,
        caps.UNAVAILABLE,
        caps.DISABLED,
        caps.MOCK,
    }
    labels = re.search(r"COMPONENT_LABELS: Record<string, string> = \{(.*?)\n\}", hook, re.S).group(
        1
    )
    assert set(re.findall(r"^\s*([a-z_]+):", labels, re.M)) == set(registry.PROBES)
    assert union_members(hook, "PreflightStatus") == {
        preflight.PASS,
        preflight.WARN,
        preflight.FAIL,
        preflight.SKIP,
    }


def test_i03_the_fixture_the_panel_is_tested_with_is_a_real_backend_answer():
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    components = {
        name: {key: value for key, value in row.items() if key != "required"}
        for name, row in fixture["components"].items()
    }
    required = None if fixture["required"] == "all" else fixture["required"]

    rebuilt = registry.build_report(components, required)

    assert set(components) == set(registry.PROBES)
    for key in ("status", "components", "capabilities", "blocking", "mock", "required"):
        assert fixture[key] == rebuilt[key], key
    seen = {row["status"] for row in components.values()}
    assert seen == {"ok", "degraded", "down", "off", "mock"}, "the fixture shows every status once"
    assert {c["state"] for c in rebuilt["capabilities"].values()} == {
        "available",
        "degraded",
        "unavailable",
        "disabled",
        "mock",
    }


# -- I04 no autonomous action from invalid sensor inputs ------------------------------------


def hardware_touched(room):
    return bool(room.moved) or room.ew._driver.last_action is not None


@pytest.mark.parametrize(
    "reply",
    [
        "not json at all",
        '{"decision": "transition", "confidence": 0.99',
        '{"decision": "transition"}',
    ],
    ids=["malformed", "cut off", "schema"],
)
async def test_i04_an_invalid_answer_from_the_model_moves_nothing(room, reply):
    room.runtime.set_mode("ai_directed")
    room.ollama.reply = reply

    await room.runtime.tick()

    assert not hardware_touched(room) and room.runtime.pending_actions == []


async def test_i04_a_camera_with_no_fresh_frame_is_unknown_to_the_model_not_empty(room):
    room.context.record_vision(
        VisionObservation(input="camera_1", role="pastor", frame_health="no_frame", stale=True)
    )
    room.context.record_vision(
        VisionObservation(input="camera_2", role="choir", frame_health="ok", person_present=False)
    )
    room.ollama.reply = CONTINUE

    await room.director.decide(room.context)
    prompt = room.ollama.user_prompt()

    assert "- pastor: person: unknown; ROI: unknown; frame no_frame" in prompt
    assert "No usable frame for: pastor. That is not evidence the stage is empty" in prompt
    assert (
        "- choir: EMPTY (no person); not in ROI; frame ok" in prompt
    ), "a frame that was looked at still counts"
    snapshot = room.context.vision_snapshot()["cameras"]
    assert snapshot["pastor"] == {
        "person_present": None,
        "person_in_roi": None,
        "frame_health": "no_frame",
        "stale": True,
    }


@pytest.mark.parametrize(
    "health, stale", [("no_frame", True), ("no_frame", False), ("black", False)]
)
async def test_i04_a_camera_move_is_refused_when_its_own_feed_cannot_be_seen(
    room, monkeypatch, health, stale
):
    _set(monkeypatch, ai_director_evidence_fusion=True)
    room.runtime.set_mode("ai_directed")
    room.context.record_vision(
        VisionObservation(input="camera_1", role="pastor", frame_health=health, stale=stale)
    )
    room.ollama.reply = CUT_TO_PASTOR

    await room.runtime.tick()

    assert room.moved == []
    rejected = [
        m["payload"]["reason"] for m in room.published if m["event"] == "AI_ACTION_REJECTED"
    ]
    assert rejected == [f"vision: pastor feed is {health}"]


async def test_i04_no_audio_from_the_person_on_air_is_not_a_pause_to_cut_on(room):
    room.runtime.set_mode("ai_directed")
    room.context.current_camera_role = "liturgist"
    room.context.set_speaking("liturgist", False, available=False)
    room.ollama.reply = CUT_TO_PASTOR

    await room.runtime.tick()

    assert room.moved == []
    (held,) = room.runtime.pending_proposals()
    assert held["held_reason"] == "speech boundary unknown: no audio for liturgist"

    room.context.set_speaking("liturgist", False, available=True)  # heard, and quiet
    room.ollama.reply = CONTINUE
    await room.runtime.tick()
    assert room.moved == ["pastor"], "it goes when the silence is real"


async def test_i04_a_slide_command_that_cannot_be_sent_is_not_counted_as_done(room, monkeypatch):
    room.runtime.set_mode("ai_directed")

    class Unreachable:
        """EasyWorship with no link: the command never leaves this app."""

        confirms_actions = True
        asked = 0

        async def next_slide_in_item(self):
            self.asked += 1
            return False

        def last_result(self):
            return {"outcome": "not_sent"}

        def commanded_within(self, seconds):
            return False

    easyworship = Unreachable()
    monkeypatch.setattr("app.easyworship.service.easyworship_service", easyworship)
    room.ollama.reply = NEXT_SLIDE

    await room.runtime.tick()
    await room.runtime.tick()

    assert easyworship.asked >= 1 and room.ew._driver.last_action is None
    assert room.runtime.pending_actions == []
    slide_notes = [entry for entry in room.context.last_actions if "EASYWORSHIP" in entry]
    assert slide_notes and all("not sent" in entry for entry in slide_notes), slide_notes
    assert (
        room.runtime.queue.effect_conflict(room.action(DirectorActionType.EASYWORSHIP_NEXT_SLIDE))
        is None
    ), "an unsent slide move is not remembered as an effect"


async def test_i04_a_lost_switcher_session_sends_nothing(room):
    break_atem(room, None)
    room.runtime.set_mode("ai_directed")
    room.ollama.reply = SET_PROGRAM_2
    posted = []
    room.atem._client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: posted.append(request) or httpx.Response(500))
    )

    await room.runtime.tick()

    assert posted == [], "refused before anything was sent to the bridge"
    assert "AI_ACTION_FAILED" in event_names(room) and room.context.current_atem_program is None


# -- I05 no secrets in logs -------------------------------------------------------------------

SECRETS = {
    "api_key": "op-key-7f3a9c1e5b2d4860",
    "api_admin_key": "admin-key-1c8e4b7a9d3f2056",
    "postgres_password": "pg-pass-Zx9!vQ2#mL7",
    "camera_1_password": "cam-pass-Rt5$kW8@nB3",
    "secret_key": "app-secret-4d6f8a0c2e1b3957",
}
RTSP_WITH_LOGIN = "rtsp://operator:rtsp-pass-Hj4%25yU6@192.0.2.201:554/2"
ADDRESSES = ("192.0.2.201", "192.0.2.44", "198.51.100.7")
# What was said in the room, with a name in it: for the model, never for diagnostics.
PRIVATE_LINE = "please pray for Dorcas Example who is in hospital this week"


def leaked(text, words):
    return [word for word in words if word in text]


async def test_i05_no_secret_reaches_the_logs_the_events_or_the_answers(
    room, monkeypatch, capsys, caplog
):
    from fastapi.testclient import TestClient

    import scripts.preflight as cli
    from app.main import app
    from app.vision.endpoints import mask_url

    caplog.set_level(logging.DEBUG)
    _set(monkeypatch, api_auth_enabled=True, api_allow_unauthenticated_reads=False, **SECRETS)
    secrets = [*SECRETS.values(), "rtsp-pass-Hj4", "operator:rtsp"]
    room.frames = {
        "camera_1": {
            "state": "auth_failed",
            "healthy": False,
            "failure": "auth_failed",
            "endpoint": mask_url(RTSP_WITH_LOGIN),
            "last_error": "401 for " + (mask_url(RTSP_WITH_LOGIN) or ""),
        }
    }

    def loud(*args, **kwargs):
        raise ConnectionError(
            f"refused by 192.0.2.44:9000 password={SECRETS['postgres_password']} "
            f"Authorization: Bearer {SECRETS['api_key']} url={RTSP_WITH_LOGIN}"
        )

    monkeypatch.setitem(registry.PROBES, "mixer", loud)
    monkeypatch.setitem(registry.PROBES, "database", loud)
    monkeypatch.setattr(registry, "_database_probe", loud)
    monkeypatch.setattr(room.mixer, "status", loud)
    monkeypatch.setattr(room.ew, "status", loud)
    monkeypatch.setattr(transitions, "health_watch", room.watch)
    monkeypatch.setattr(preflight, "_stream_checks", loud)
    monkeypatch.setattr(preflight, "_network_checks", loud)
    room.context.transcript.append(
        TranscriptLine(
            speaker_role="pastor",
            text=PRIVATE_LINE,
            timestamp=datetime.now(timezone.utc),
            confidence=0.9,
        )
    )
    room.runtime.set_mode("ai_directed")
    break_atem(room, None)
    room.ollama.reply = CUT_AND_MOVE
    await room.runtime.tick()
    assert PRIVATE_LINE in json.dumps(room.ollama.last_chat), "the line was live in the room"

    client = TestClient(app)
    key = {"X-API-Key": SECRETS["api_key"]}
    public = client.get("/health/ready")
    refused = client.get("/system/preflight")
    answered = client.get("/system/preflight", headers=key)
    events = client.get("/system/health/events", headers=key)
    printed = io.StringIO()
    monkeypatch.setenv("API_KEY", SECRETS["api_key"])
    cli.main(
        [],
        transport=httpx.MockTransport(
            lambda r: httpx.Response(
                200, json=(public if r.url.path == "/health/ready" else answered).json()
            )
        ),
        out=printed,
    )

    assert public.status_code == 200 and refused.status_code == 401 and answered.status_code == 200
    captured = capsys.readouterr()
    logs = captured.out + captured.err + caplog.text
    assert (
        "Component failing" in logs and "System preflight" in logs
    ), "the log lines under test were written"
    everything = {
        "logs": logs,
        "bus events": json.dumps(room.published, default=str),
        "public readiness": public.text,
        "preflight": answered.text,
        "health events": events.text,
        "command line": printed.getvalue(),
    }
    for where, text in everything.items():
        assert leaked(text, secrets) == [], where
    for where in ("logs", "bus events", "public readiness", "health events"):
        assert leaked(everything[where], ADDRESSES) == [], f"{where}: no LAN address either"
    for where, text in everything.items():
        assert PRIVATE_LINE not in text and "Dorcas" not in text, f"{where}: no transcript or name"
    statuses_seen = {c["id"]: c["status"] for c in answered.json()["checks"]}
    assert statuses_seen["mixer"] == "fail" and statuses_seen["frames_camera_1"] == "fail"
