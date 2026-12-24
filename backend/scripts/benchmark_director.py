"""Measure the AI director's decision latency against the configured Ollama.

Decide-only: every trial is one ``AIServiceDirector.decide()`` on a context
built here. No runtime, no action engine, no policy engine and no hardware
client is created, so nothing the model answers can reach a camera, the
switcher, EasyWorship or the mixer. It does load the model on the Ollama
server and keep it busy: run it in rehearsal, not during a service.

Usage (from backend/):
    python scripts/benchmark_director.py                      # 30 trials, current settings
    python scripts/benchmark_director.py --deadline 12        # try a 12 s advisory deadline
    python scripts/benchmark_director.py --recording rec.json --out report.json

``--recording`` takes the same file as scripts/replay_service.py (a list of
AudioObservation-shaped dicts); without it a short synthetic sermon moment
is used. Memory retrieval is left out unless ``--with-memory`` is given
(read-only queries against the configured database).

The report gives p50/p95 of the whole cycle and of each stage, the model's
own counters (load, prompt evaluation, generation, tokens per second), the
model's memory as the server reports it (``/api/ps``) and, when ``psutil``
is installed, this machine's CPU and RAM during the run. Compare the p95
with AI_DIRECTOR_DEADLINE_SECONDS and AI_DIRECTOR_AUTONOMOUS_MAX_LATENCY_SECONDS
(docs/ai-director.md, "Choosing the deadline").
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
from pathlib import Path
from typing import Any, Optional

import httpx

from app.agents.director_model import WARM, director_model_state
from app.agents.llm import director_backoff, ollama_base_url
from app.ai.cycle_metrics import nearest_rank
from app.ai.service_director import AIServiceDirector
from app.config import settings
from app.domain.observations import AudioObservation
from app.domain.service_context import ServiceContext

DEFAULT_TRIALS = 30
SYNTHETIC = (
    {
        "channel": 1,
        "speaker_role": "liturgist",
        "speaking": True,
        "confidence": 0.94,
        "transcript": "Please stand as you are able for the reading of the gospel.",
    },
    {
        "channel": 1,
        "speaker_role": "liturgist",
        "speaking": False,
        "confidence": 0.9,
        "transcript": "",
    },
    {
        "channel": 2,
        "speaker_role": "pastor",
        "speaking": True,
        "confidence": 0.96,
        "transcript": "Grace and peace to you. This morning we turn to the parable of the sower.",
    },
)


def summarize(trials: list[dict[str, Any]]) -> dict[str, Any]:
    """p50/p95 for the cycle and each stage, over the trials that produced a decision."""
    answered = [trial for trial in trials if trial["error"] is None]
    names = sorted(
        {name for trial in answered for name in trial["timings"] if name != "done_reason"}
    )
    stages = {}
    for name in names:
        values = [float(trial["timings"][name]) for trial in answered if name in trial["timings"]]
        stages[name] = {"p50": nearest_rank(values, 0.5), "p95": nearest_rank(values, 0.95)}
    totals = [float(trial["latency_ms"]) for trial in answered]
    failures: dict[str, int] = {}
    for trial in trials:
        if trial["error"] is not None:
            failures[trial["error"]] = failures.get(trial["error"], 0) + 1
    return {
        "trials": len(trials),
        "answered": len(answered),
        "failures": failures,
        "latency_ms": {
            "p50": nearest_rank(totals, 0.5),
            "p95": nearest_rank(totals, 0.95),
            "mean": round(statistics.fmean(totals), 1) if totals else None,
        },
        "stages": stages,
    }


def build_context(recording: Optional[Path]) -> ServiceContext:
    entries = json.loads(recording.read_text(encoding="utf-8")) if recording else SYNTHETIC
    context = ServiceContext()
    for entry in entries:
        context.record_audio(AudioObservation(**entry))
    return context


class ResourceSampler:
    """This machine's CPU and RAM while the trials run (needs psutil; Ollama
    on another machine is not covered: see ``model_memory`` for its side)."""

    def __init__(self) -> None:
        try:
            import psutil
        except ImportError:
            psutil = None
        self._psutil = psutil
        self._cpu: list[float] = []
        self._ram: list[float] = []

    def sample(self) -> None:
        if self._psutil is None:
            return
        self._cpu.append(self._psutil.cpu_percent(interval=None))
        self._ram.append(self._psutil.virtual_memory().percent)

    def report(self) -> dict[str, Any]:
        if self._psutil is None:
            return {"measured": False, "note": "install psutil to record CPU and RAM"}
        cpu = self._cpu[1:] or self._cpu  # the first reading has no interval behind it
        return {
            "measured": True,
            "cpu_percent_mean": round(statistics.fmean(cpu), 1) if cpu else None,
            "cpu_percent_max": max(cpu, default=None),
            "ram_percent_max": max(self._ram, default=None),
        }


async def model_memory(transport: Optional[httpx.AsyncBaseTransport] = None) -> dict[str, Any]:
    """What the Ollama server says the loaded director model occupies."""
    try:
        async with httpx.AsyncClient(
            base_url=ollama_base_url(), timeout=5.0, trust_env=False, transport=transport
        ) as client:
            response = await client.get("/api/ps")
            response.raise_for_status()
            loaded = response.json().get("models") or []
    except Exception as error:  # noqa: BLE001 - the text can carry the address
        return {"measured": False, "note": f"/api/ps not available ({type(error).__name__})"}
    wanted = director_model_state.model()
    for entry in loaded:
        if wanted in (entry.get("name"), entry.get("model")):
            return {
                "measured": True,
                "size_bytes": entry.get("size"),
                "size_vram_bytes": entry.get("size_vram"),
            }
    return {"measured": False, "note": "the director model is not loaded on the server"}


async def run_trial(director: AIServiceDirector, context: ServiceContext) -> dict[str, Any]:
    director_backoff.record_success()  # each trial is measured on its own, not skipped by the breaker
    decision = await director.decide(context)
    return {
        "latency_ms": decision.latency_ms,
        "error": director.last_error,
        "decision": decision.decision,
        "actions": len(decision.actions),
        "prompt_tokens_estimated": director.last_prompt_tokens,
        "timings": director.status()["last_timings"],
    }


async def benchmark(args: argparse.Namespace) -> dict[str, Any]:
    if args.deadline is not None:
        settings.ai_director_deadline_seconds = args.deadline
    settings.ai_director_use_memory_rag = bool(args.with_memory)
    context = build_context(args.recording)

    warm_state = await director_model_state.prepare()
    configuration = director_model_state.effective_config()
    if not args.show_server:
        configuration.pop("server", None)  # reports get passed around; the address stays here
    report: dict[str, Any] = {
        "configuration": configuration,
        "warm_up": {
            "state": warm_state,
            "detail": director_model_state.detail,
            "seconds": director_model_state.warmup_seconds,
            "model_load_seconds": director_model_state.load_seconds,
        },
    }
    if warm_state != WARM:
        report["error"] = "the model is not ready; nothing was measured"
        return report

    director, sampler, trials = AIServiceDirector(), ResourceSampler(), []
    sampler.sample()
    for _ in range(args.trials):
        trials.append(await run_trial(director, context))
        sampler.sample()
        await asyncio.sleep(args.pause)
    report.update(
        summary=summarize(trials),
        resources=sampler.report(),
        model_memory=await model_memory(),
        trials=trials,
    )
    return report


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Benchmark the AI director's decision latency (decide-only)."
    )
    parser.add_argument("--trials", type=int, default=DEFAULT_TRIALS)
    parser.add_argument(
        "--deadline", type=float, help="AI_DIRECTOR_DEADLINE_SECONDS for this run only"
    )
    parser.add_argument("--pause", type=float, default=0.5, help="seconds between trials")
    parser.add_argument(
        "--recording", type=Path, help="AudioObservation list, as for replay_service.py"
    )
    parser.add_argument(
        "--with-memory", action="store_true", help="include read-only memory retrieval"
    )
    parser.add_argument(
        "--show-server", action="store_true", help="include the Ollama address in the report"
    )
    parser.add_argument("--out", type=Path, help="write the full JSON report here")
    args = parser.parse_args(argv)
    if (
        args.trials < 1
        or args.pause < 0
        or (args.deadline is not None and not 0 < args.deadline <= 60)
    ):
        parser.error(
            "trials must be at least 1, pause at least 0 and deadline between 0 and 60 seconds"
        )
    return args


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    report = asyncio.run(benchmark(args))
    if args.out:
        args.out.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    shown = {key: value for key, value in report.items() if key != "trials"}
    print(json.dumps(shown, indent=2, default=str))
    return 1 if "error" in report else 0


if __name__ == "__main__":
    sys.exit(main())
