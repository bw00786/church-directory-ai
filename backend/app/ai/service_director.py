"""AI Service Director: turns a ServiceContext into a structured decision.

Uses local Ollama (app.agents.llm) on the *fast* model with a hard per-cycle
deadline (AI_DIRECTOR_DEADLINE_SECONDS). Unavailable inference, a missed
deadline, or invalid output all fall back to a no-action, zero-confidence
"continue" decision that still carries the cycle id, context version and
latency so the runtime can log every cycle.

A cycle that cannot produce a decision says why, and never calls the model
when it should not: one decision at a time, none while the model is still
loading or its tag is missing, none during a backoff, and none for a prompt
that does not fit the model's context after trimming. A reply cut off at the
output limit is rejected like any other invalid reply.

Retrieval-augmented: each cycle also pulls structured production memory
(app.memory.production_memory: similar past moments filtered by service state
/ speaker, plus a cheap house-style summary of the operator's own behaviour)
and renders it into the prompt as advisory context. None of this bypasses the
policy engine -- it only informs the DirectorDecision, which is gated like
any other.
"""

import asyncio
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional

from pydantic import ValidationError

from app.config import settings
from app.domain.service_context import ServiceContext
from app.logging_config import get_logger

from .cycle_metrics import LatencyWindow, StageTimer, response_metadata
from .decision import DirectorDecision
from .prompt_builder import (
    PromptBuild,
    build_director_prompt,
    estimate_tokens,
    prompt_token_budget,
    token_calibration,
)

logger = get_logger(__name__)

_PROMPT_PATH = Path(__file__).parent / "prompts" / "service_director.txt"


MEMORY_DISABLED = "None (memory retrieval disabled)."
MEMORY_SLOW = "None (memory retrieval took too long this cycle)."
MEMORY_BUSY = "None (an earlier memory retrieval is still running)."


@lru_cache(maxsize=1)
def system_prompt() -> str:
    return _PROMPT_PATH.read_text(encoding="utf-8")


def _llm_api():
    """app.agents.llm, looked up per call: tests and the benchmark replace
    its client factory and backoff."""
    from app.agents import llm

    return llm


def _model_state():
    from app.agents.director_model import director_model_state

    return director_model_state


def _search_blocker(manager: Any) -> Optional[str]:
    """Why memory could not be searched this cycle, if the manager says."""
    try:
        return manager.director_search_blocker()
    except Exception:  # noqa: BLE001 - never worth a cycle
        return None


def _line_text(line: Any) -> str:
    return str(getattr(line, "text", None) or (line.get("text") if isinstance(line, dict) else line))


def _memory_query(snapshot: dict) -> tuple:
    """(service state, speaker, search text) for this moment's retrieval."""
    state = snapshot.get("service_state")
    speaker = snapshot.get("speaker") if snapshot.get("speaking") else None
    active = snapshot.get("active_speakers") or []
    if not speaker and active:
        speaker = str(active[0])
    transcript = snapshot.get("recent_transcript") or ""
    if isinstance(transcript, list):
        transcript = " ".join(_line_text(line) for line in transcript)
    query = " ".join(filter(None, [state, speaker, str(transcript)[-400:]])).strip()
    return state, speaker, query


class _NoDecision(Exception):
    """This cycle ends in the no-action fallback, for ``reason``."""

    def __init__(self, reason: str, *, error: str = "fallback", raw: Optional[str] = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.error = error
        self.raw = raw


class _Cycle:
    """One decide() call: its id, the context it read, and its timings."""

    def __init__(self, context: ServiceContext) -> None:
        from app.director import cycle_log

        self.timer = StageTimer()
        self.id = cycle_log.new_cycle_id()
        self.snapshot = context.snapshot()
        self.version = self.snapshot.get("version")
        self.inputs: dict[str, Any] = {"snapshot": self.snapshot}
        self.model: dict[str, Any] = {}
        self.raw: Optional[str] = None
        self.timer.lap("context")

    def timings(self) -> dict[str, Any]:
        return {**self.timer.stages, **self.model}


def _summarize_validation_error(error: ValidationError) -> str:
    parts = []
    for item in error.errors()[:3]:
        loc = ".".join(str(p) for p in item.get("loc", ())) or "decision"
        msg = str(item.get("msg", "")).replace("Value error, ", "")
        parts.append(f"{loc}: {msg}")
    return "; ".join(parts) or "schema violation"


def _extract_json(content: str) -> dict:
    text = str(content or "").strip()
    if not text:
        raise ValueError("empty response")
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if not match:
            raise ValueError("no JSON in response")
        data = json.loads(match.group(0))
    if not isinstance(data, dict):
        raise ValueError("response JSON is not an object")
    return data


class AIServiceDirector:
    """Reasoning-only AI Director. Produces DirectorDecision, never executes."""

    def __init__(self) -> None:
        self._last_cycle_id: Optional[str] = None
        self._last_error: Optional[str] = None
        self._last_prompt_tokens: Optional[int] = None
        self._last_latency_ms: Optional[int] = None
        self._last_timings: dict[str, Any] = {}
        self._last_prompt: dict[str, Any] = {}
        self._in_flight = False
        self._retrieval: Optional[asyncio.Future] = None
        self._over_budget = False
        # Cycles that reached the model, timeouts included.
        self.latency = LatencyWindow()
        self.skipped_in_flight = 0
        self.retrievals_timed_out = 0
        self.retrievals_skipped_busy = 0
        self.prompts_rejected = 0

    @property
    def last_cycle_id(self) -> Optional[str]:
        return self._last_cycle_id

    @property
    def last_error(self) -> Optional[str]:
        """Why the last cycle fell back to "continue" (None after a good cycle)."""
        return self._last_error

    @property
    def last_prompt_tokens(self) -> Optional[int]:
        return self._last_prompt_tokens

    @property
    def last_latency_ms(self) -> Optional[int]:
        return self._last_latency_ms

    def status(self) -> dict:
        return {
            "last_cycle_id": self._last_cycle_id,
            "last_error": self._last_error,
            "last_prompt_tokens": self._last_prompt_tokens,
            "last_latency_ms": self._last_latency_ms,
            "backoff": _llm_api().director_backoff.status(),
            "last_timings": dict(self._last_timings),
            "latency": self.latency.status(),
            "prompt": {**self._last_prompt, "rejected": self.prompts_rejected,
                       "calibration": token_calibration.status()},
            "retrieval": {
                "timeout_seconds": settings.ai_director_retrieval_timeout_seconds,
                "timed_out": self.retrievals_timed_out,
                "skipped_busy": self.retrievals_skipped_busy,
            },
            "in_flight": self._in_flight,
            "skipped_in_flight": self.skipped_in_flight,
            "model": _model_state().status(),
        }

    # ------------------------------------------------------------------

    async def decide(self, context: ServiceContext) -> DirectorDecision:
        cycle = _Cycle(context)
        self._last_cycle_id = cycle.id
        if self._in_flight:
            # Events that arrive during a decision are answered by the next
            # one, which reads the context as it then is.
            self.skipped_in_flight += 1
            return self._fallback(cycle, _NoDecision(
                "inference skipped: the previous decision is still in flight", error="in_flight"))
        self._in_flight = True
        try:
            decision = await self._decide(cycle, context)
        except _NoDecision as skipped:
            return self._fallback(cycle, skipped)
        finally:
            self._in_flight = False
        return self._finish(cycle, decision)

    async def _decide(self, cycle: _Cycle, context: ServiceContext) -> DirectorDecision:
        api = _llm_api()
        self._check_may_infer(api)
        client = self._client(api)
        history, house_style = await self._retrieve(context, cycle.snapshot)
        cycle.timer.lap("retrieval")
        prompt = self._prompt(cycle, context, history, house_style)
        cycle.timer.lap("prompt")
        response = await self._infer(api, client, prompt, cycle)
        cycle.timer.lap("inference")
        decision = self._validate(api, response, prompt, cycle)
        cycle.timer.lap("validation")
        return decision

    def _fallback(self, cycle: _Cycle, skipped: _NoDecision) -> DirectorDecision:
        """No-action decision that still carries cycle id / version / latency.
        Only the error *type* goes to the audit log and the reason string:
        exception messages can carry hostnames or key material."""
        from app.director import cycle_log

        latency = cycle.timer.total_ms()
        self._last_error = skipped.reason
        self._last_latency_ms = latency
        self._last_timings = cycle.timings()
        if "inference_ms" in cycle.timer.stages:  # the model was called: say where the time went
            logger.info("AI Director timing", cycle_id=cycle.id, total_ms=latency, outcome=skipped.error,
                        **cycle.timings())
        decision = DirectorDecision(decision="continue", confidence=0.0, reason=skipped.reason,
                                    context_version=cycle.version, latency_ms=latency, cycle_id=cycle.id)
        cycle_log.log_model_cycle(cycle.id, {**cycle.inputs, "latency_ms": latency, "timings": cycle.timings()},
                                  raw_response=skipped.raw, decision=None, error=skipped.error)
        return decision

    def _finish(self, cycle: _Cycle, decision: DirectorDecision) -> DirectorDecision:
        from app.director import cycle_log

        latency = cycle.timer.total_ms()
        decision.context_version = cycle.version
        decision.latency_ms = latency
        decision.cycle_id = cycle.id
        self._last_error = None
        self._last_latency_ms = latency
        self._last_timings = cycle.timings()
        self.latency.add(latency)
        logger.info("AI Director timing", cycle_id=cycle.id, total_ms=latency, **cycle.timings())
        cycle_log.log_model_cycle(cycle.id, {**cycle.inputs, "timings": cycle.timings()},
                                  raw_response=cycle.raw,
                                  decision=decision.model_dump(mode="json"))
        return decision

    # -- the stages of a cycle ------------------------------------------

    @staticmethod
    def _check_may_infer(api) -> None:
        backoff = api.director_backoff
        wait = backoff.seconds_until_retry()
        if wait > 0:
            raise _NoDecision(
                f"inference skipped: backing off {wait:.1f}s after "
                f"{backoff.consecutive_failures} consecutive failure(s) ({backoff.last_error})",
                error="backoff",
            )
        blocked = _model_state().blocks_inference()
        if blocked:
            raise _NoDecision(f"inference skipped: {blocked}", error="model_not_ready")

    @staticmethod
    def _client(api):
        try:
            return api.get_director_llm()
        except Exception as exc:
            reason = f"inference failed: {type(exc).__name__} building the Ollama client"
            api.director_backoff.record_failure(reason)
            raise _NoDecision(reason, error=type(exc).__name__) from None

    async def _retrieve(self, context: ServiceContext, snapshot: dict):
        """Memory for the prompt, within its own time limit. A retrieval that
        overruns is left to finish (its thread cannot be stopped) and the next
        cycles go without memory until it has, so slow ones never pile up."""
        if not settings.ai_director_use_memory_rag:
            return MEMORY_DISABLED, []
        if self._retrieval is not None and not self._retrieval.done():
            self.retrievals_skipped_busy += 1
            return MEMORY_BUSY, []
        task = asyncio.ensure_future(
            asyncio.gather(self._retrieve_history(context, snapshot), self._house_style(snapshot))
        )
        self._retrieval = task
        done, _ = await asyncio.wait({task}, timeout=settings.ai_director_retrieval_timeout_seconds)
        if not done:
            self.retrievals_timed_out += 1
            logger.warning("AI Director memory retrieval over its time limit; deciding without memory",
                           limit_seconds=settings.ai_director_retrieval_timeout_seconds)
            return MEMORY_SLOW, []
        history, house_style = task.result()
        return history, house_style

    def _prompt(self, cycle: _Cycle, context: ServiceContext, history, house_style) -> PromptBuild:
        prompt = self._build_prompt(context, cycle.snapshot, history, house_style)
        cycle.inputs.update(plan=prompt.sections.get("PLAN CURSOR"), history=history, house_style=house_style,
                            prompt_tokens=prompt.token_estimate, prompt_trimmed=prompt.trimmed,
                            prompt_budget=prompt.budget)
        self._last_prompt_tokens = prompt.token_estimate
        self._last_prompt = {"tokens": prompt.token_estimate, "budget": prompt.budget,
                             "trimmed": list(prompt.trimmed), "fits": prompt.fits}
        logger.debug("AI Director prompt built", cycle_id=cycle.id, tokens=prompt.token_estimate,
                     budget=prompt.budget, trimmed=prompt.trimmed)
        if prompt.fits:
            self._over_budget = False
            return prompt
        self.prompts_rejected += 1
        if not self._over_budget:  # once per run of rejected prompts, not per cycle
            self._over_budget = True
            logger.warning("AI Director prompt does not fit the model context after trimming; not sent",
                           tokens=prompt.token_estimate, budget=prompt.budget,
                           context_tokens=_model_state().effective_context())
        raise _NoDecision(
            f"prompt rejected: about {prompt.token_estimate} tokens after trimming, "
            f"budget {max(prompt.budget, 0)} (raise OLLAMA_NUM_CTX or shorten the house rules)",
            error="prompt_over_budget",
        )

    async def _infer(self, api, client, prompt: PromptBuild, cycle: _Cycle):
        deadline = api.director_deadline_seconds()
        try:
            # Hard per-cycle deadline around the bounded invoke (whose own
            # LLM_TIMEOUT_SECONDS stays long for the assistant path). Past it
            # the request is cancelled, so a late reply is never acted on.
            return await asyncio.wait_for(
                api.invoke_llm(client, [("system", system_prompt()), ("user", prompt.text)]),
                timeout=deadline,
            )
        except asyncio.TimeoutError:
            cycle.timer.lap("inference")
            self.latency.add(cycle.timer.total_ms())
            reason = f"inference failed: deadline of {deadline:g}s exceeded"
            api.director_backoff.record_failure(reason)
            raise _NoDecision(reason, error="TimeoutError") from None
        except Exception as exc:
            cycle.timer.lap("inference")
            reason = f"inference failed: {type(exc).__name__}"
            api.director_backoff.record_failure(reason)
            logger.warning("AI Director inference failed", cycle_id=cycle.id, error_type=type(exc).__name__)
            raise _NoDecision(reason, error=type(exc).__name__) from None

    def _validate(self, api, response, prompt: PromptBuild, cycle: _Cycle) -> DirectorDecision:
        # Ollama answered, so the service is healthy even if the output is bad.
        api.director_backoff.record_success()
        _model_state().note_inference_ok()
        cycle.model = response_metadata(response)
        token_calibration.observe(len(system_prompt()) + len(prompt.text), cycle.model.get("prompt_tokens"))
        content = api.response_text(response)
        try:
            if cycle.model.get("done_reason") == "length":
                raise ValueError("reply cut off at the output limit (AI_DIRECTOR_MAX_TOKENS)")
            decision = DirectorDecision.model_validate(_extract_json(content))
        except ValidationError as exc:
            reason = f"invalid decision: {_summarize_validation_error(exc)}"
            logger.warning("AI Director returned an invalid decision", cycle_id=cycle.id, detail=reason)
            raise _NoDecision(reason, raw=content, error="ValidationError") from None
        except ValueError as exc:
            logger.warning("AI Director returned unparseable output", cycle_id=cycle.id, detail=str(exc))
            raise _NoDecision(f"invalid decision: {exc}", raw=content, error=type(exc).__name__) from None
        cycle.raw = content
        return decision

    # ------------------------------------------------------------------

    def _build_prompt(self, context: ServiceContext, snapshot: dict, history, house_style) -> PromptBuild:
        system_tokens = estimate_tokens(system_prompt())
        return build_director_prompt(
            snapshot,
            list(getattr(getattr(context, "plan", None), "elements", []) or []),
            context_lines=list(getattr(context, "transcript", []) or []),
            history=history,
            house_style=house_style,
            token_budget=prompt_token_budget(system_tokens, _model_state().effective_context()),
        )

    async def _retrieve_history(self, context: ServiceContext, snapshot: dict):
        """Structured retrieval (state/speaker-filtered, similarity-ranked),
        advisory only. Never raises; runs off the loop since embedding may call
        a network/model."""
        if not settings.ai_director_use_memory_rag:
            return MEMORY_DISABLED
        state, speaker, query = _memory_query(snapshot)
        if not query:
            return "None (no context yet to search on)."
        try:
            from app.memory.production_memory import memory_manager

            results = await asyncio.to_thread(
                memory_manager.retrieve_similar_moments, state, speaker, None,
                settings.ai_director_memory_results, query=query,
            )
        except Exception:
            logger.warning("AI Director memory retrieval failed", exc_info=True)
            return "None (retrieval unavailable)."
        floor = settings.ai_director_memory_min_similarity
        relevant = [r for r in results if r.get("similarity", 0.0) >= floor]
        if relevant:
            return relevant
        # "Nothing like this before" and "could not look" are different facts.
        blocker = _search_blocker(memory_manager) if not results else None
        return f"None (memory not searched: {blocker})." if blocker else "None found for this moment."

    async def _house_style(self, snapshot: dict) -> list[str]:
        if not settings.ai_director_use_memory_rag:
            return []
        state = snapshot.get("service_state")
        if not state:
            return []
        try:
            from app.memory.production_memory import memory_manager

            rules = await asyncio.to_thread(
                memory_manager.summarize_house_style, state, snapshot.get("easyworship_item")
            )
            return [str(r) for r in (rules or [])][:6]
        except Exception:
            logger.warning("AI Director house-style summary failed", exc_info=True)
            return []


# Module-level singleton
ai_service_director = AIServiceDirector()
