"""The AI director against a fake Ollama (WO-AI, tests L01-L06).

The server is tests/_fake_ollama.FakeOllama: the director's real client
stack talks to it in-process. Nothing here opens a socket, and nothing the
model says reaches a camera, the switcher or EasyWorship without passing the
same queue, policy and approval gates as in production.
"""

import asyncio
import time
from pathlib import Path
from unittest.mock import Mock

import pytest
from _fake_ollama import BASE_URL, CONTINUE, CUT_TO_PASTOR, MODEL, FakeOllama

from app.agents import director_model as director_model_module
from app.agents import llm as llm_module
from app.agents.director_model import DirectorModel
from app.ai import prompt_builder
from app.ai.cycle_metrics import LatencyWindow, response_metadata
from app.ai.prompt_builder import build_director_prompt, prompt_token_budget, token_calibration
from app.ai.service_director import MEMORY_BUSY, MEMORY_SLOW, AIServiceDirector, system_prompt
from app.config import settings
from app.director.action_engine import ActionEngine
from app.director.action_models import DirectorAction, DirectorActionType
from app.director.ai_director_runtime import AIDirectorRuntime
from app.director.proposals import ProposalQueue
from app.domain.service_context import ServiceContext
from app.policy.engine import PolicyEngine


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _set(monkeypatch, **values) -> None:
    for name, value in values.items():
        monkeypatch.setitem(settings.__dict__, name, value)


@pytest.fixture
def ollama(monkeypatch):
    """A healthy fake server, and the director wired to it."""
    fake = FakeOllama()
    client = fake.client()
    monkeypatch.setattr(llm_module, "get_director_llm", lambda: client)
    monkeypatch.setattr(llm_module, "ollama_base_url", lambda: BASE_URL)
    monkeypatch.setattr(
        llm_module, "director_backoff", llm_module.InferenceBackoff(prefix="AI_DIRECTOR")
    )
    _set(monkeypatch, ollama_fast_model=MODEL, ai_director_model="")
    memory = "app.memory.production_memory.memory_manager."
    monkeypatch.setattr(memory + "retrieve_similar_moments", lambda *a, **k: [])
    monkeypatch.setattr(memory + "summarize_house_style", lambda *a, **k: [])
    return fake


@pytest.fixture
def events(monkeypatch):
    published = []
    monkeypatch.setattr(llm_module.event_bus, "publish", published.append)
    return published


def _names(events) -> list[str]:
    return [event["event"] for event in events]


def _model_state(monkeypatch, fake: FakeOllama, clock=time.monotonic) -> DirectorModel:
    state = DirectorModel(transport=fake.transport, clock=clock)
    monkeypatch.setattr(director_model_module, "director_model_state", state)
    return state


@pytest.fixture
def rig(monkeypatch, ollama):
    """A runtime on the real reasoner and action engine; the camera is a list."""
    director = AIServiceDirector()
    context = ServiceContext()
    monkeypatch.setattr("app.director.ai_director_runtime.ai_service_director", director)
    monkeypatch.setattr("app.director.ai_director_runtime.service_context", context)
    # The engine paces against the context's last cut: not another test's.
    monkeypatch.setattr("app.director.action_engine.service_context", context)
    moved = []

    async def move_to_role(role):
        moved.append(role)
        return True

    from app.cameras.service import camera_service

    monkeypatch.setattr(camera_service, "move_to_role", move_to_role)
    policy = PolicyEngine(action_confidence_thresholds={"camera_change": 0.85})
    runtime = AIDirectorRuntime(action_engine=ActionEngine(policy))
    ollama.reply = CUT_TO_PASTOR
    return runtime, director, moved


# -- L01 prompt budget ----------------------------------------------------------


def test_l01_budget_is_the_context_less_the_system_prompt_and_the_reply_reserve(monkeypatch):
    _set(monkeypatch, ai_director_max_tokens=320)

    assert prompt_token_budget(2676, 4096) == 4096 - 2676 - 512
    assert (
        prompt_token_budget(2676, 2048) < 0
    ), "nothing fits: there is no floor to pretend otherwise"

    _set(monkeypatch, ai_director_max_tokens=1000)
    assert prompt_token_budget(0, 8192) == 8192 - (
        1000 + 128
    ), "a larger reply needs a larger reserve"


def test_l01_memory_and_transcript_are_given_up_before_the_house_rules():
    snapshot = {
        "service_state": "sermon",
        "transcript_recent": [
            {
                "role": "pastor",
                "text": f"sentence number {n} of the sermon " * 6,
                "age_seconds": 60 - n,
            }
            for n in range(12)
        ],
    }
    history = [
        {"text": f"remembered moment {n} " * 12, "similarity": 0.9, "metadata": {}}
        for n in range(5)
    ]
    rules = "Never cut away from the pastor during the benediction.\n" * 4
    roomy = build_director_prompt(
        snapshot, history=history, house_rules=rules, token_budget=100_000
    )

    tight = build_director_prompt(
        snapshot, history=history, house_rules=rules, token_budget=roomy.token_estimate - 300
    )

    assert roomy.fits and roomy.trimmed == []
    assert tight.fits and tight.trimmed[:2] == ["memory", "transcript"]
    assert "house_rules" not in tight.trimmed
    assert rules.strip() in tight.sections["HOUSE RULES"], "the operator's rules are intact"
    assert "sentence number 11" in tight.sections["RECENT TRANSCRIPT"], "the newest lines are kept"
    for essential in ("TIMING", "WHO IS SPEAKING", "PLAN CURSOR", "ON AIR", "VISION"):
        assert tight.sections[essential] == roomy.sections[essential]


def test_l01_one_enormous_item_cannot_crowd_out_the_prompt():
    snapshot = {
        "transcript_recent": [{"role": "pastor", "text": "word " * 5000, "age_seconds": 1}],
        "last_actions": ["x" * 9000],
    }
    history = [{"text": "y" * 9000, "similarity": 0.9, "metadata": {}}] * 50

    built = build_director_prompt(
        snapshot, history=history, house_rules="rule", token_budget=100_000
    )

    assert len(built.sections["RECENT TRANSCRIPT"]) < 600
    assert len(built.sections["RECENT ACTIONS + PREVIOUS DECISION"]) < 400
    assert built.sections["MEMORY"].count("\n- ") == 8, "no more remembered moments than the cap"
    assert len(built.sections["MEMORY"]) < 8 * 400


async def test_l01_a_prompt_that_cannot_fit_is_never_sent(ollama, monkeypatch):
    _set(monkeypatch, ollama_num_ctx=2048)  # smaller than the system prompt alone
    director = AIServiceDirector()

    first = await director.decide(ServiceContext())
    second = await director.decide(ServiceContext())

    assert first.decision == "continue" and first.confidence == 0.0 and first.actions == []
    assert first.reason.startswith("prompt rejected") and second.reason.startswith(
        "prompt rejected"
    )
    assert ollama.chats == 0, "an oversized prompt would be cut from the top by the server"
    assert llm_module.director_backoff.consecutive_failures == 0, "not an Ollama failure"
    assert (
        director.status()["prompt"]["rejected"] == 2
        and director.status()["prompt"]["fits"] is False
    )


async def test_l01_the_models_own_context_caps_the_budget(ollama, monkeypatch):
    _set(monkeypatch, ollama_num_ctx=16384)
    state = _model_state(monkeypatch, ollama)
    state.model_context = 2048  # what /api/show said, less than OLLAMA_NUM_CTX

    decision = await AIServiceDirector().decide(ServiceContext())

    assert state.effective_context() == 2048
    assert decision.reason.startswith("prompt rejected") and ollama.chats == 0


async def test_l01_the_estimate_follows_the_token_count_the_model_reports(ollama):
    director = AIServiceDirector()
    context = ServiceContext()
    await director.decide(context)
    sent = len(system_prompt()) + len(ollama.user_prompt())
    assumed = token_calibration.chars_per_token

    ollama.prompt_tokens = int(sent / 2.8)  # a denser tokenizer than assumed
    await director.decide(context)
    after_one = token_calibration.chars_per_token
    await director.decide(context)
    after_two = token_calibration.chars_per_token

    ollama.prompt_tokens = 40  # only the uncached tail: not the whole prompt
    await director.decide(context)

    assert assumed == 3.5 and after_one == 3.5, "one reply alone changes nothing"
    assert 2.7 < after_two < 2.9, "two in a row are believed"
    assert token_calibration.chars_per_token == after_two, "an implausible count is ignored"
    assert director.status()["prompt"]["calibration"]["samples"] == 2


def test_l01_one_odd_reply_cannot_shrink_the_budget_until_a_restart():
    calibration = prompt_builder.TokenCalibration()

    calibration.observe(12000, 5850)  # 2.05 characters per token, once
    assert calibration.chars_per_token == 3.5
    for _ in range(50):
        calibration.observe(12000, 3600)  # 3.33, as before and after

    assert round(calibration.chars_per_token, 2) == 3.33, "the usual reading, not the odd one"


def test_l01_the_estimate_is_never_more_optimistic_than_the_starting_assumption():
    calibration = prompt_builder.TokenCalibration()

    for _ in range(200):
        calibration.observe(12000, 2700)  # 4.4: sparse, or only most of the prompt counted
    assert calibration.chars_per_token == 3.5

    calibration.observe(12000, 4300)
    calibration.observe(12000, 4200)  # dense twice: the less extreme of the two
    assert round(calibration.chars_per_token, 2) == round(12000 / 4200, 2)

    for _ in range(200):
        calibration.observe(12000, 3000)  # sparse again: back towards the assumption, no further
    assert 3.4 < calibration.chars_per_token <= 3.5


async def test_l01_what_was_learned_about_one_model_is_forgotten_when_another_is_loaded(
    ollama, monkeypatch
):
    state = _model_state(monkeypatch, ollama)
    token_calibration.observe(12000, 4300)
    token_calibration.observe(12000, 4300)
    assert token_calibration.chars_per_token < 3.0

    await state.prepare()

    assert token_calibration.chars_per_token == 3.5


@pytest.mark.parametrize("over_by", range(40, 700, 20))
def test_l01_house_rules_are_cut_last_and_the_result_fits(over_by):
    snapshot = {
        "service_state": "sermon",
        "transcript_recent": [
            {"role": "pastor", "text": f"sentence number {n} of the sermon", "age_seconds": 30 - n}
            for n in range(6)
        ],
    }
    history = [
        {"text": f"remembered moment {n}", "similarity": 0.9, "metadata": {}} for n in range(4)
    ]
    rules = "".join(f"Rule {n}: never cut away during the benediction.\n" for n in range(120))
    style = ["hold the wide shot"]
    roomy = build_director_prompt(
        snapshot, history=history, house_rules=rules, house_style=style, token_budget=100_000
    )
    least = build_director_prompt(
        snapshot, history="None.", house_rules="x" * 200, token_budget=100_000
    )
    budget = max(roomy.token_estimate - over_by, least.token_estimate + 60)

    tight = build_director_prompt(
        snapshot, history=history, house_rules=rules, house_style=style, token_budget=budget
    )

    assert tight.fits, "cutting the rules must end in a prompt that fits, note included"
    assert tight.token_estimate <= tight.budget
    if "house_rules" in tight.trimmed:
        assert tight.trimmed[-1] == "house_rules" and "memory_dropped" in tight.trimmed
        assert tight.sections["HOUSE RULES"].startswith("Rule 0:")
        assert tight.sections["HOUSE RULES"].endswith(
            "(house rules truncated to fit the context window)"
        )
        assert tight.sections["MEMORY"].startswith("None (left out")
        assert "sentence number 5" in tight.sections["RECENT TRANSCRIPT"]


def test_l01_the_later_trimming_steps_are_reached():
    snapshot = {
        "transcript_recent": [
            {"role": "pastor", "text": f"line {n} " * 30, "age_seconds": n} for n in range(12)
        ]
    }
    history = [{"text": f"moment {n} " * 30, "similarity": 0.9, "metadata": {}} for n in range(5)]
    rules = "Keep the pastor on camera.\n" * 200
    least = build_director_prompt(
        snapshot, history="None.", house_rules="x" * 200, token_budget=100_000
    )

    cut = build_director_prompt(
        snapshot, history=history, house_rules=rules, token_budget=least.token_estimate + 150
    )
    hopeless = build_director_prompt(snapshot, history=history, house_rules=rules, token_budget=50)

    assert cut.fits and cut.trimmed[-3:] == [
        "memory_dropped",
        "transcript_last_line",
        "house_rules",
    ]
    assert not hopeless.fits, "and when even that is not enough, it says so"


# -- L02 timeouts and cancellation ----------------------------------------------


async def test_l02_a_reply_past_the_deadline_is_cancelled_not_awaited(ollama, monkeypatch):
    _set(monkeypatch, ai_director_deadline_seconds=0.05)
    ollama.delay = 5.0
    ollama.reply = CUT_TO_PASTOR
    director = AIServiceDirector()

    started = time.monotonic()
    decision = await director.decide(ServiceContext())

    assert time.monotonic() - started < 1.0
    assert decision.decision == "continue" and decision.actions == []
    assert "deadline of 0.05s exceeded" in decision.reason
    assert (
        ollama.cancelled == 1 and ollama.in_flight == 0
    ), "the request was dropped, not left running"
    assert llm_module.director_backoff.degraded
    assert (
        director.latency.status()["samples"] == 1
    ), "a timeout counts towards the measured latency"


async def test_l02_a_server_that_hangs_up_or_refuses_yields_continue_without_its_address(ollama):
    director = AIServiceDirector()

    ollama.drop_chat = True
    dropped = await director.decide(ServiceContext())
    llm_module.director_backoff.record_success()  # look at the next failure on its own
    ollama.down = True
    refused = await director.decide(ServiceContext())

    for decision in (dropped, refused):
        assert (
            decision.decision == "continue"
            and decision.confidence == 0.0
            and decision.actions == []
        )
        assert decision.reason.startswith("inference failed: ")
        assert "ollama.test" not in decision.reason and "11434" not in decision.reason


async def test_l02_events_during_a_decision_do_not_start_a_second_one(ollama):
    ollama.delay = 0.1
    director = AIServiceDirector()
    context = ServiceContext()

    decisions = await asyncio.gather(*(director.decide(context) for _ in range(4)))

    assert ollama.chats == 1 and ollama.most_in_flight == 1
    waiting = [d for d in decisions if "still in flight" in d.reason]
    assert len(waiting) == 3 and all(d.decision == "continue" and not d.actions for d in waiting)
    assert director.skipped_in_flight == 3
    assert len({d.cycle_id for d in decisions}) == 4, "every cycle has an id of its own"
    assert (await director.decide(context)).reason == "ok", "and the next one runs"


def test_l02_nudges_before_a_cycle_are_answered_by_that_one_cycle():
    runtime = AIDirectorRuntime(action_engine=Mock())

    for _ in range(5):
        runtime.nudge()

    assert runtime._take_queue_ms() is not None
    assert runtime._take_queue_ms() is None


async def test_l02_slow_memory_retrieval_is_left_behind_and_never_piles_up(ollama, monkeypatch):
    _set(monkeypatch, ai_director_retrieval_timeout_seconds=0.05)
    calls = []

    def slow(*args, **kwargs):
        calls.append(1)
        time.sleep(0.25)
        return []

    monkeypatch.setattr(
        "app.memory.production_memory.memory_manager.retrieve_similar_moments", slow
    )
    director = AIServiceDirector()
    context = ServiceContext()

    first = await director.decide(context)
    first_prompt = ollama.user_prompt()
    second = await director.decide(context)
    second_prompt = ollama.user_prompt()
    await asyncio.sleep(0.3)

    assert first.reason == "ok" and second.reason == "ok", "the cycle goes on without memory"
    assert MEMORY_SLOW in first_prompt and MEMORY_BUSY in second_prompt
    assert len(calls) == 1, "no second retrieval while the first is still running"
    assert director.status()["retrieval"] == {
        "timeout_seconds": 0.05,
        "timed_out": 1,
        "skipped_busy": 1,
    }
    assert director.status()["last_timings"]["retrieval_ms"] < 200


async def test_l02_memory_unavailable_costs_the_cycle_nothing(ollama, monkeypatch):
    from app.memory import production_memory
    from app.memory.capability import SEARCH, MemoryCapability

    read = Mock()
    gate = MemoryCapability(read_schema=read, clock=Clock())
    gate.note_failure(ConnectionError("refused"), SEARCH)
    monkeypatch.setattr(
        production_memory, "memory_manager", production_memory.MemoryManager(capability=gate)
    )
    monkeypatch.setattr(
        production_memory, "get_session", Mock(side_effect=AssertionError("database touched"))
    )
    director = AIServiceDirector()

    decisions = [await director.decide(ServiceContext()) for _ in range(5)]

    assert all(d.reason == "ok" for d in decisions)
    prompt = ollama.user_prompt()
    assert "None (memory not searched: the database is not ready for similarity search)." in prompt
    assert "None found" not in prompt, "not looking is not the same as finding nothing"
    read.assert_not_called()


# -- L03 cold start ---------------------------------------------------------------


async def test_l03_cycles_wait_for_the_warm_up_and_then_run(ollama, monkeypatch):
    state = _model_state(monkeypatch, ollama)
    ollama.delay, ollama.load_ms = 0.15, 4200
    director = AIServiceDirector()

    state.start()
    await asyncio.sleep(0.05)
    during = await director.decide(ServiceContext())
    warm_up = dict(ollama.last_chat)
    await state._task
    ollama.delay = 0.0
    after = await director.decide(ServiceContext())

    assert "model warming up" in during.reason and during.actions == []
    assert llm_module.director_backoff.consecutive_failures == 0, "loading is not a failure"
    assert state.state == "warm" and state.status()["model_load_seconds"] == 4.2
    assert after.reason == "ok" and ollama.chats == 2, "one warm-up, one decision"
    for same in ("model", "options", "format", "keep_alive"):
        assert (
            warm_up[same] == ollama.last_chat[same]
        ), "or the server reloads the model for the real cycle"


async def test_l03_a_warm_up_over_its_own_limit_is_given_up_and_retried_later(ollama, monkeypatch):
    _set(monkeypatch, ai_director_warmup_timeout_seconds=0.05)
    clock = Clock()
    state = _model_state(monkeypatch, ollama, clock)
    ollama.delay = 5.0

    assert await state.prepare() == "failed"
    assert state.blocks_inference() is None, "cycles go ahead; the backoff handles what follows"
    assert "0.05s" in state.detail and ollama.cancelled == 1

    ollama.delay = 0.0
    clock.now += 61
    state.blocks_inference()  # the retry is due: starts it in the background
    await state._task
    assert state.state == "warm"


async def test_l03_a_missing_model_tag_is_reported_and_never_called(ollama, monkeypatch):
    clock = Clock()
    state = _model_state(monkeypatch, ollama, clock)
    ollama.tags = ["some-other-model:7b"]
    director = AIServiceDirector()

    assert await state.prepare() == "missing"
    decisions = [await director.decide(ServiceContext()) for _ in range(3)]

    assert all("not installed" in d.reason and d.decision == "continue" for d in decisions)
    assert ollama.chats == 0 and "/api/chat" not in ollama.paths
    assert llm_module.director_backoff.consecutive_failures == 0
    assert state.status()["model_installed"] is False

    ollama.tags.append(MODEL)  # someone pulls the model
    clock.now += 61
    await director.decide(ServiceContext())
    await state._task
    assert state.state == "warm" and (await director.decide(ServiceContext())).reason == "ok"


async def test_l03_a_server_found_at_a_new_address_is_checked_and_loaded_again(ollama, monkeypatch):
    from app.agents import ollama_discovery

    state = _model_state(monkeypatch, ollama)
    assert await state.prepare() == "warm"
    for factory in ("get_llm", "get_fast_llm", "get_vision_llm"):
        monkeypatch.setattr(llm_module, factory, Mock())
    monkeypatch.setattr(llm_module.get_director_llm, "cache_clear", Mock(), raising=False)

    ollama_discovery._reset_llm_clients()
    assert "model warming up" in state.blocks_inference(), "the cycle that notices already waits"
    await state._task

    assert state.state == "warm" and ollama.paths.count("/api/tags") == 2 and ollama.chats == 2


async def test_l03_a_recheck_asked_for_during_a_check_is_not_lost(ollama, monkeypatch):
    state = _model_state(monkeypatch, ollama)
    ollama.delay = 0.1

    state.start()
    await asyncio.sleep(0.03)
    state.recheck()  # Ollama was found at another address while this one was loading
    await state._task
    ollama.delay = 0.0

    assert state.state == "warm" and state._recheck_due()
    assert "model warming up" in state.blocks_inference()
    await state._task
    assert state.state == "warm" and not state._recheck_due()
    assert ollama.paths.count("/api/tags") == 2


async def test_l03_a_tag_without_a_version_means_latest(ollama, monkeypatch):
    _set(monkeypatch, ollama_fast_model=MODEL.split(":")[0])
    state = _model_state(monkeypatch, ollama)

    await state.inspect()

    assert state.installed is True


async def test_l03_a_model_that_cannot_generate_text_is_not_asked_to(ollama, monkeypatch):
    state = _model_state(monkeypatch, ollama)
    ollama.capabilities = ["embedding"]

    assert await state.prepare() == "unsuitable"
    assert "does not generate text" in state.blocks_inference() and ollama.chats == 0


async def test_l03_an_unreachable_server_is_a_state_without_its_address(ollama, monkeypatch):
    from app.health import registry

    state = _model_state(monkeypatch, ollama)
    ollama.down = True

    assert await state.prepare() == "unreachable"
    assert "ollama.test" not in state.detail and "refused" not in state.detail
    assert state.blocks_inference() is None
    assert registry._director_problem(Mock(advisory_only=False)) == "Ollama not answering"


async def test_l03_effective_configuration_says_what_is_used_and_where_it_came_from(
    ollama, monkeypatch
):
    _set(
        monkeypatch,
        ollama_num_ctx=16384,
        ai_director_deadline_seconds=3.0,
        ai_director_max_tokens=320,
    )
    state = _model_state(monkeypatch, ollama)
    ollama.context_length = 8192

    await state.inspect()
    config = state.effective_config()

    assert config["server"] == BASE_URL and config["model"] == MODEL
    assert config["model_source"] == "OLLAMA_FAST_MODEL" and config["model_installed"] is True
    assert (config["configured_context_tokens"], config["model_context_tokens"]) == (16384, 8192)
    assert config["effective_context_tokens"] == 8192
    assert config["output_reserve_tokens"] == 512 and config["deadline_seconds"] == 3.0
    assert state.status()["capabilities"] == ["completion"]

    _set(monkeypatch, ai_director_model="director-big:latest")
    assert state.effective_config()["model_source"] == "AI_DIRECTOR_MODEL"


# -- L04 stale and invalid proposals ---------------------------------------------


@pytest.mark.parametrize(
    "reply, said",
    [
        ("the pastor is speaking, cut to him", "invalid decision"),
        (
            '{"decision": "transition", "confidence": 0.9, "reason": "x", "actions": [{"type": "PTZ_SEL',
            "invalid decision",
        ),
        ('{"decision": "transition", "confidence": 7, "reason": "x", "actions": []}', "confidence"),
        (
            '{"decision": "deviate", "confidence": 0.9, "reason": "x", "actions": [{"type": "FIRE_LASERS"}]}',
            "FIRE_LASERS",
        ),
        ("", "invalid decision"),
    ],
)
async def test_l04_an_invalid_reply_moves_nothing_even_in_ai_directed_mode(
    rig, ollama, reply, said
):
    runtime, director, moved = rig
    runtime.set_mode("ai_directed")
    ollama.reply = reply

    decision = await runtime.tick()

    assert decision.decision == "continue" and decision.confidence == 0.0 and decision.actions == []
    assert said in decision.reason
    assert moved == [] and runtime.pending_actions == []
    assert llm_module.director_backoff.consecutive_failures == 0, "a bad answer is not an outage"


async def test_l04_a_reply_cut_off_at_the_output_limit_is_rejected_even_if_it_parses(rig, ollama):
    runtime, director, moved = rig
    runtime.set_mode("ai_directed")
    ollama.done_reason = "length"

    decision = await runtime.tick()

    assert "cut off at the output limit" in decision.reason and decision.actions == []
    assert moved == [] and runtime.pending_actions == []


async def test_l04_a_decision_is_dropped_when_the_program_changed_while_it_was_made(
    rig, ollama, monkeypatch
):
    runtime, director, moved = rig
    runtime.set_mode("ai_directed")
    published = []
    monkeypatch.setattr("app.director.ai_director_runtime.event_bus.publish", published.append)
    ollama.delay = 0.1

    cycle = asyncio.create_task(runtime.tick())
    await asyncio.sleep(0.03)
    runtime.observe_event("PROGRAM_CHANGED", {"commanded": False})  # the operator cut on the panel
    decision = await cycle

    assert decision.actions, "the model did propose the cut"
    assert moved == [] and runtime.pending_actions == []
    stale = next(e["payload"] for e in published if e["event"] == "AI_DECISION_STALE")
    assert stale["reason"] == "program_changed"
    assert runtime.status()["last_cycle"]["stale_reason"] == "program_changed"

    ollama.delay = 0.0
    await runtime.tick()  # nothing changed during this one
    assert runtime.status()["last_cycle"]["stale"] is False


def _held_cut(rig):
    """ai_directed, and the model's cut is waiting out the minimum hold."""
    runtime, director, moved = rig
    clock = Clock()
    policy = PolicyEngine(
        min_camera_hold_seconds=8, action_confidence_thresholds={"camera_change": 0.85}
    )
    engine = ActionEngine(policy, clock=clock)
    runtime._action_engine = engine
    runtime.set_mode("ai_directed")
    engine.note_program_change(commanded=True, at=clock.now - 1)  # a cut one second ago
    return runtime, clock, moved


async def test_l04_a_cut_waiting_out_its_hold_is_dropped_when_the_operator_cuts(rig, ollama):
    runtime, clock, moved = _held_cut(rig)
    await runtime.tick()
    assert moved == [] and "min hold" in runtime.pending_proposals()[0]["held_reason"]

    runtime.observe_event("PROGRAM_CHANGED", {"commanded": False})  # the operator cuts on the panel
    ollama.reply = CONTINUE
    clock.now += 60  # every hold has long expired
    await runtime.tick()
    await runtime.tick()

    assert moved == [], "the cut was right for the picture before the operator changed it"
    assert runtime.pending_actions == []


async def test_l04_without_a_program_change_the_held_cut_still_runs(rig, ollama):
    runtime, clock, moved = _held_cut(rig)
    await runtime.tick()
    ollama.reply = CONTINUE
    clock.now += 10

    await runtime.tick()

    assert moved == ["pastor"]


@pytest.mark.parametrize("take_control", ["pause", "manual", "assisted"])
async def test_l04_a_held_cut_does_not_fire_after_the_operator_takes_control(
    rig, ollama, take_control
):
    runtime, clock, moved = _held_cut(rig)
    await runtime.tick()
    ollama.reply = CONTINUE

    if take_control == "pause":
        runtime.pause()
        runtime.resume()
    else:
        runtime.set_mode(take_control)
        runtime.set_mode("ai_directed")
    clock.now += 10
    await runtime.tick()

    assert moved == [] and runtime.pending_actions == []


async def test_l04_a_program_change_on_the_bus_reaches_the_runtime(rig, ollama):
    from app.events.bus import event_bus

    runtime, clock, moved = _held_cut(rig)
    await runtime.tick()
    runtime._running = True
    listener = asyncio.create_task(runtime._event_listener())
    await asyncio.sleep(0.01)

    event_bus.publish({"event": "PROGRAM_CHANGED", "payload": {"commanded": False}})
    await asyncio.sleep(0.05)
    runtime._running = False
    listener.cancel()

    assert runtime._program_changes == 1 and runtime.pending_actions == []


async def test_l04_one_proposal_is_never_executed_twice(rig, ollama, monkeypatch):
    runtime, director, moved = rig
    runtime.set_mode("assisted")
    await runtime.tick()
    proposal = runtime.queue.pending()[0]
    started, release = asyncio.Event(), asyncio.Event()

    async def slow_move(role):
        moved.append(role)
        started.set()
        await release.wait()
        return True

    from app.cameras.service import camera_service

    monkeypatch.setattr(camera_service, "move_to_role", slow_move)
    runtime.set_mode("ai_directed")

    first = asyncio.create_task(runtime._execute_proposal(proposal))
    await started.wait()
    second = await runtime._execute_proposal(proposal)  # an overlapping tick
    approval = await runtime.approve_pending(proposal.id)  # and the operator, at the same moment
    release.set()
    result = await first

    assert second is None
    assert approval["executed"] is False and "already being executed" in approval["detail"]
    assert result.executed and moved == ["pastor"]


def test_l04_a_proposal_is_as_old_as_the_context_it_was_computed_from(monkeypatch):
    _set(monkeypatch, ai_director_pending_ttl_seconds=90.0)
    clock = Clock()
    queue = ProposalQueue(now=clock)
    action = DirectorAction(
        type=DirectorActionType.PTZ_SELECT_ROLE, target="pastor", confidence=0.9
    )

    proposal = queue.submit(action, "ai_director", age_seconds=12.0).proposal

    assert proposal.to_dict(clock.now)["age_seconds"] == 12.0
    assert proposal.to_dict(clock.now)["expires_in_seconds"] == 78.0
    clock.now += 79
    assert [p.id for p in queue.expire()] == [proposal.id]


# -- L05 circuit breaker ----------------------------------------------------------


async def test_l05_failures_open_the_breaker_and_one_success_closes_it(ollama, monkeypatch, events):
    clock = Clock()
    backoff = llm_module.InferenceBackoff(prefix="AI_DIRECTOR", clock=clock, rng=lambda: 0.0)
    monkeypatch.setattr(llm_module, "director_backoff", backoff)
    director = AIServiceDirector()
    context = ServiceContext()
    ollama.down = True

    assert (await director.decide(context)).reason.startswith("inference failed")
    requests = len(ollama.paths)
    for _ in range(50):  # a long outage: the hot loop keeps ticking
        assert "backing off" in (await director.decide(context)).reason
    assert len(ollama.paths) == requests, "nothing is sent while the breaker is open"

    waits = []
    for _ in range(6):  # each retry fails; the wait doubles up to the cap
        waits.append(backoff.seconds_until_retry())
        clock.now += waits[-1]
        await director.decide(context)
    assert waits == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0]

    ollama.down = False
    clock.now += backoff.seconds_until_retry()
    recovered = await director.decide(context)

    assert recovered.reason == "ok" and not backoff.degraded
    assert _names(events).count("AI_DIRECTOR_DEGRADED") == 1
    assert _names(events).count("AI_DIRECTOR_RESTORED") == 1
    assert (await director.decide(context)).reason == "ok"


def test_l05_retry_waits_are_jittered_and_bounded():
    backoff = llm_module.InferenceBackoff(prefix="TEST", clock=Clock(), rng=lambda: 1.0)

    waits = [backoff.next_delay(failures) for failures in range(1, 12)]

    assert waits[0] == 1.25 and max(waits) == 30.0


# -- L06 policy and approval gate --------------------------------------------------


async def test_l06_the_models_action_still_passes_the_policy_floor(rig, ollama):
    runtime, director, moved = rig
    runtime.set_mode("ai_directed")
    ollama.reply = CUT_TO_PASTOR.replace("0.95", "0.60")  # below the camera threshold of 0.85

    await runtime.tick()

    assert moved == []


async def test_l06_assisted_mode_queues_and_manual_mode_only_watches(rig):
    runtime, director, moved = rig

    runtime.set_mode("manual")
    await runtime.tick()
    assert moved == [] and runtime.pending_actions == []

    runtime.set_mode("assisted")
    await runtime.tick()
    assert moved == [] and len(runtime.pending_actions) == 1


async def test_l06_a_slow_decision_waits_for_approval_even_in_ai_directed_mode(
    rig, ollama, monkeypatch
):
    runtime, director, moved = rig
    runtime.set_mode("ai_directed")
    _set(monkeypatch, ai_director_autonomous_max_latency_seconds=0.05)
    published = []
    monkeypatch.setattr("app.director.ai_director_runtime.event_bus.publish", published.append)
    ollama.delay = 0.15

    await runtime.tick()

    assert moved == [], "a cut decided on a picture that old is not taken unseen"
    pending = runtime.pending_proposals()
    assert len(pending) == 1 and pending[0]["age_seconds"] >= 0.1
    waiting = next(e["payload"] for e in published if e["event"] == "AI_ACTIONS_PENDING_APPROVAL")
    assert "over the 0.05s limit" in waiting[0]["advisory"]

    result = await runtime.approve_pending(pending[0]["id"])
    assert result["executed"] is True and moved == ["pastor"], "the operator can still take it"


async def test_l06_a_decision_made_in_time_replaces_the_one_left_waiting_by_a_slow_one(
    rig, ollama, monkeypatch
):
    runtime, director, moved = rig
    runtime.set_mode("ai_directed")
    _set(monkeypatch, ai_director_autonomous_max_latency_seconds=0.1)
    published = []
    monkeypatch.setattr("app.director.ai_director_runtime.event_bus.publish", published.append)

    ollama.delay = 0.2
    await runtime.tick()
    assert moved == [] and len(runtime.pending_actions) == 1

    ollama.delay = 0.0
    await runtime.tick()

    assert moved == ["pastor"], "not turned away as a duplicate of the stale proposal"
    assert runtime.pending_actions == []
    dropped = [
        e["payload"][0]["drop_reason"]
        for e in published
        if e["event"] == "AI_ACTIONS_PENDING_DROPPED"
    ]
    assert dropped == ["replaced by a decision made in time"]


async def test_l06_a_model_that_has_been_slow_is_approval_only_until_it_is_fast_again(
    rig, monkeypatch
):
    runtime, director, moved = rig
    runtime.set_mode("ai_directed")
    _set(monkeypatch, ai_director_autonomous_max_latency_seconds=5.0)
    published = []
    monkeypatch.setattr("app.director.ai_director_runtime.event_bus.publish", published.append)
    for _ in range(20):
        director.latency.add(9000)  # a rehearsal with a 10-15 s deadline looks like this

    await runtime.tick()
    await runtime.tick()

    assert moved == [] and len(runtime.pending_actions) == 1
    assert runtime.advisory_only and "p95 9.0s" in runtime.status()["autonomy"]["reason"]
    switched = [e["payload"] for e in published if e["event"] == "AI_DIRECTOR_ADVISORY_ONLY"]
    assert [p["active"] for p in switched] == [True], "announced once, not every cycle"

    # Recovery is the window filling with fast cycles, not a reset: with 20
    # slow ones in it, the 95th percentile clears once they are under 5%.
    for _ in range(99):
        director.latency.add(900)
    await runtime.tick()
    assert runtime.advisory_only, "20 slow of 120 is still more than one in twenty"
    for _ in range(120):
        director.latency.add(900)
    runtime.queue.clear()
    await runtime.tick()

    assert moved == ["pastor"] and not runtime.advisory_only
    switched = [
        e["payload"]["active"] for e in published if e["event"] == "AI_DIRECTOR_ADVISORY_ONLY"
    ]
    assert switched == [True, False]


async def test_l06_the_limit_can_be_switched_off_and_does_not_touch_assisted_mode(rig, monkeypatch):
    runtime, director, moved = rig
    for _ in range(20):
        director.latency.add(9000)

    runtime.set_mode("assisted")
    await runtime.tick()
    assert runtime.advisory_only is False and len(runtime.pending_actions) == 1

    runtime.queue.clear()
    runtime.set_mode("ai_directed")
    _set(monkeypatch, ai_director_autonomous_max_latency_seconds=0.0)
    await runtime.tick()
    assert moved == ["pastor"]


async def test_l06_only_the_models_actions_are_held_back_not_the_service_end_recognizer(
    rig, monkeypatch
):
    runtime, director, moved = rig
    runtime.set_mode("ai_directed")
    for _ in range(20):
        director.latency.add(9000)
    end = DirectorAction(
        type=DirectorActionType.SERVICE_STATE_CHANGE, target="post_service", confidence=0.99
    )
    monkeypatch.setattr(
        "app.director.ai_director_runtime.service_end_recognizer.evaluate",
        lambda: Mock(actions=[end]),
    )
    routed = []

    async def route(actions, source=None, *, advisory=None, age_seconds=0.0):
        routed.append(([a.type for a in actions], advisory is not None))
        return {}

    monkeypatch.setattr(runtime, "_route", route)

    await runtime.tick()

    assert routed == [
        ([DirectorActionType.PTZ_SELECT_ROLE], True),
        ([DirectorActionType.SERVICE_STATE_CHANGE], False),
    ]


# -- what a cycle reports -----------------------------------------------------------


async def test_every_stage_of_a_cycle_is_timed(rig, ollama):
    runtime, director, moved = rig
    runtime.set_mode("assisted")
    ollama.load_ms, ollama.prompt_tokens, ollama.output_tokens = 2500, 3200, 40
    runtime.nudge()

    await runtime.tick()

    timings = director.status()["last_timings"]
    for stage in ("context_ms", "retrieval_ms", "prompt_ms", "inference_ms", "validation_ms"):
        assert timings[stage] >= 0
    assert (
        timings["load_ms"] == 2500.0
        and timings["prompt_eval_ms"] == 400.0
        and timings["eval_ms"] == 800.0
    )
    assert timings["prompt_tokens"] == 3200 and timings["tokens_per_second"] == 50.0
    cycle = runtime.status()["last_cycle"]
    assert cycle["queue_ms"] is not None and cycle["action_age_ms"] >= 0
    assert runtime.status()["inference"]["latency"]["samples"] == 1


def test_latency_percentiles_use_the_nearest_rank():
    window = LatencyWindow(size=5)
    assert window.percentile(0.95) is None and window.settled_p95() is None

    for value in (100, 200, 300, 400, 500, 600):  # the oldest falls out
        window.add(value)

    assert window.status() == {"samples": 5, "p50_ms": 400, "p95_ms": 600}
    assert window.settled_p95() is None, "too few cycles to decide anything"


def test_reply_metadata_ignores_what_is_missing_or_malformed():
    assert response_metadata(object()) == {}
    reply = Mock(
        response_metadata={
            "load_duration": "soon",
            "eval_count": True,
            "prompt_eval_count": 0,
            "eval_duration": 2_000_000_000,
            "done_reason": "stop",
        }
    )

    assert response_metadata(reply) == {"eval_ms": 2000.0, "done_reason": "stop"}


def test_the_readiness_row_names_no_model_address_or_error(monkeypatch):
    from app.health import registry

    state = DirectorModel()
    monkeypatch.setattr(director_model_module, "director_model_state", state)
    monkeypatch.setattr(
        llm_module, "director_backoff", llm_module.InferenceBackoff(prefix="AI_DIRECTOR")
    )
    runtime = Mock(advisory_only=False)
    assert registry._director_problem(runtime) == ""

    state.state, state.detail = "missing", f"{MODEL} at {BASE_URL}"
    assert (
        registry._director_problem(runtime)
        == "configured model is not installed on the Ollama server"
    )

    state.state = "warm"
    llm_module.director_backoff.record_failure("inference failed: ConnectError")
    assert registry._director_problem(runtime) == "inference failing; retrying with backoff"

    llm_module.director_backoff.record_success()
    runtime.advisory_only = True
    assert registry._director_problem(runtime).startswith("approval-only")
    assert prompt_builder.output_reserve_tokens() >= 512


# -- the benchmark ------------------------------------------------------------------


async def test_benchmark_measures_decide_only_and_reports_percentiles(ollama, monkeypatch):
    from scripts import benchmark_director as bench

    state = _model_state(monkeypatch, ollama)
    monkeypatch.setattr(bench, "director_model_state", state)
    real_model_memory = bench.model_memory
    monkeypatch.setattr(bench, "model_memory", lambda: real_model_memory(ollama.transport))
    ollama.reply, ollama.load_ms, ollama.prompt_tokens = CUT_TO_PASTOR, 1800, 3100
    # The run changes these two for itself; put them back afterwards.
    _set(
        monkeypatch,
        ai_director_deadline_seconds=settings.ai_director_deadline_seconds,
        ai_director_use_memory_rag=settings.ai_director_use_memory_rag,
    )

    report = await bench.benchmark(
        bench.parse_args(["--trials", "6", "--pause", "0", "--deadline", "12"])
    )

    summary = report["summary"]
    assert (
        report["warm_up"]["state"] == "warm"
        and summary["answered"] == 6
        and summary["failures"] == {}
    )
    assert summary["latency_ms"]["p50"] <= summary["latency_ms"]["p95"]
    assert summary["stages"]["tokens_per_second"]["p50"] == 50.0
    assert (
        report["configuration"]["deadline_seconds"] == 12
        and "server" not in report["configuration"]
    )
    assert report["model_memory"] == {
        "measured": True,
        "size_bytes": 6_000_000_000,
        "size_vram_bytes": 5_500_000_000,
    }
    assert all(trial["actions"] == 1 for trial in report["trials"]), "proposed, and that is all"
    source = Path(bench.__file__).read_text(encoding="utf-8")
    for package in (
        "app.director",
        "app.policy",
        "app.cameras",
        "app.atem",
        "app.easyworship",
        "app.mixer",
    ):
        assert package not in source, "the benchmark has no way to act on a decision"


async def test_benchmark_measures_nothing_when_the_model_is_not_ready(ollama, monkeypatch):
    from scripts import benchmark_director as bench

    state = _model_state(monkeypatch, ollama)
    monkeypatch.setattr(bench, "director_model_state", state)
    _set(monkeypatch, ai_director_use_memory_rag=settings.ai_director_use_memory_rag)
    ollama.tags = []

    report = await bench.benchmark(bench.parse_args(["--trials", "3", "--pause", "0"]))

    assert report["warm_up"]["state"] == "missing" and "error" in report and "summary" not in report
    assert ollama.chats == 0


def test_benchmark_summary_counts_failures_apart_from_the_percentiles():
    from scripts import benchmark_director as bench

    trials = [
        {"latency_ms": ms, "error": None, "timings": {"inference_ms": ms - 10}}
        for ms in (100, 200, 300)
    ]
    trials.append(
        {"latency_ms": 3000, "error": "inference failed: deadline of 3s exceeded", "timings": {}}
    )

    summary = bench.summarize(trials)

    assert summary["answered"] == 3 and summary["failures"] == {
        "inference failed: deadline of 3s exceeded": 1
    }
    assert summary["latency_ms"] == {"p50": 200.0, "p95": 300.0, "mean": 200.0}
    assert summary["stages"]["inference_ms"] == {"p50": 190.0, "p95": 290.0}
