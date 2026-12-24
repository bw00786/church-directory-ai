"""The app's startup and shutdown steps (app.main).

The lifespan itself is not run here: it starts real services. These tests
cover the step runner and check that every listed step names something that
exists, so a typo in the table cannot become a silently skipped subsystem.
"""

import pytest

import app.main as main

STEP_GROUPS = {
    "start core": main._START_CORE,
    "start vision layer": (main._START_VISION_LAYER,),
    "start services": main._START_SERVICES,
    "stop streaming": main._STOP_STREAMING,
    "stop vision": (
        main._STOP_VISION_MANAGER,
        main._STOP_VISION_LAYER,
        main._STOP_SLIDE_VERIFICATION,
    ),
    "stop services": main._STOP_SERVICES,
}
ALL_STEPS = [step for group in STEP_GROUPS.values() for step in group]


@pytest.mark.parametrize("step", ALL_STEPS, ids=lambda step: step[1])
def test_every_step_names_a_callable_and_a_failure_message(step):
    target, failure = step
    assert failure.strip()
    resolved = main._resolve(target) if isinstance(target, str) else target
    assert callable(resolved)


def test_everything_started_is_also_stopped():
    def subject(target):
        name = target if isinstance(target, str) else target.__name__
        return name.rsplit(".", 1)[0].removeprefix("_start").removeprefix("_stop")

    started = {
        subject(t)
        for t, _ in (*main._START_CORE, *main._START_SERVICES)
        if not str(t).endswith("initial_sync")
    }
    stopped = {
        subject(t)
        for t, _ in (*main._STOP_STREAMING, main._STOP_VISION_MANAGER, *main._STOP_SERVICES)
    }
    assert started <= stopped


def test_core_services_start_in_dependency_order():
    order = [
        target if isinstance(target, str) else target.__name__ for target, _ in main._START_CORE
    ]
    assert order == [
        "_start_vision_manager",
        "app.mixer.service:mixer_service.start",
        "app.audio.audio_observer:audio_observer.start",
        "app.director.context_sync:context_sync.start",
        "app.agents.director_model:director_model_state.start",
        "app.director.ai_director_runtime:ai_director_runtime.start",
    ]
    late = [target for target, _ in main._START_SERVICES]
    # ATEM and EasyWorship are up before the context is seeded from them.
    assert late[-1] == "app.director.context_sync:context_sync.initial_sync"
    assert late.index("app.easyworship.service:easyworship_service.start") < len(late) - 1


async def test_a_failing_step_is_logged_and_the_rest_still_run(monkeypatch):
    ran, logged = [], []
    monkeypatch.setattr(main.logger, "exception", lambda message, **_: logged.append(message))

    async def works():
        ran.append("async")

    def works_sync():
        ran.append("sync")

    def breaks():
        raise RuntimeError("device missing")

    await main._attempt_all(
        (
            (breaks, "first failed"),
            (works, "unused"),
            ("no.such.module:thing.start", "import failed"),
            ("app.main:no_such_attribute", "lookup failed"),
            (works_sync, "unused"),
        )
    )
    assert ran == ["async", "sync"]
    assert logged == ["first failed", "import failed", "lookup failed"]


def test_resolve_walks_an_attribute_path():
    assert main._resolve("app.main:settings.model_dump") == main.settings.model_dump
    with pytest.raises(AttributeError):
        main._resolve("app.main:settings.no_such_setting")
