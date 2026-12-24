"""The AI director's model on the Ollama server: is the configured tag
installed, how large is its context, and is it loaded.

Three things went wrong without this:

* the first cycle of a service paid for loading the model, inside a deadline
  of a few seconds, and was reported as an inference failure;
* a model tag that is not installed failed the same way on every cycle;
* the prompt budget assumed ``OLLAMA_NUM_CTX`` tokens of context whatever the
  model itself supports.

``prepare()`` runs once in the background when the director starts: it reads
``/api/tags`` and ``/api/show``, logs the effective configuration, and sends
one small request through the director's own client (same model, context
size and output format, so the server does not reload for the real ones)
with its own, longer, time limit. Until that finishes the director's cycles
return "continue" without calling the model.

Nothing here is sent anywhere but the configured Ollama server.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from typing import Any, Callable, Optional

import httpx

from app.config import settings
from app.logging_config import get_logger
from app.vision.endpoints import mask_url

logger = get_logger(__name__)

UNKNOWN = "unknown"
CHECKING = "checking"
WARMING = "warming"
WARM = "warm"
MISSING = "missing"
UNSUITABLE = "unsuitable"
UNREACHABLE = "unreachable"
FAILED = "failed"

INSPECT_TIMEOUT_SECONDS = 5.0
RECHECK_SECONDS = 60.0
RECHECK_UNREACHABLE_SECONDS = 15.0
WARMUP_MESSAGE = "Warm-up before the service. Nothing is happening yet: decide to continue."

# States in which a cycle must not call the model, and what it says instead.
_BLOCKING = {
    CHECKING: "model warming up: checking the Ollama server",
    WARMING: "model warming up: loading before the first cycle",
    MISSING: "the configured model tag is not installed on the Ollama server",
    UNSUITABLE: "the configured model does not generate text",
}


def normal_tag(name: str) -> str:
    """Ollama treats a name with no tag as ``:latest``."""
    name = str(name or "").strip()
    return name if ":" in name.rsplit("/", 1)[-1] else f"{name}:latest"


def _setting_source(field: str, fallback: str = "default") -> str:
    return field.upper() if field in settings.model_fields_set else fallback


class DirectorModel:
    def __init__(
        self,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._transport = transport
        self._clock = clock
        self._task: Optional[asyncio.Task] = None
        self.state = UNKNOWN
        self.detail = "not checked yet"
        self.installed: Optional[bool] = None
        self.installed_tags: list[str] = []
        self.model_context: Optional[int] = None
        self.capabilities: list[str] = []
        self.load_seconds: Optional[float] = None
        self.warmup_seconds: Optional[float] = None
        self._recheck_at: Optional[float] = None
        self._rechecks_asked = 0

    def reset(self) -> None:
        self.__init__(self._transport, self._clock)

    # -- what the rest of the app asks ----------------------------------------
    def effective_context(self) -> int:
        """Tokens of context a request really gets: OLLAMA_NUM_CTX, capped by
        what the model supports when the server has said."""
        configured = int(settings.ollama_num_ctx)
        return min(configured, self.model_context) if self.model_context else configured

    def blocks_inference(self) -> Optional[str]:
        """Why a cycle should not call the model now, or None to go ahead."""
        if self._recheck_due():
            self.start()
        return _BLOCKING.get(self.state)

    def note_inference_ok(self) -> None:
        """A real cycle got an answer: whatever the warm-up said, it is warm."""
        if self.state in (UNKNOWN, FAILED, UNREACHABLE):
            self.state, self.detail, self._recheck_at = WARM, "answering", None

    @staticmethod
    def model() -> str:
        from app.agents.llm import director_model

        return director_model()

    # -- lifecycle ------------------------------------------------------------
    def start(self) -> None:
        """Begin ``prepare()`` in the background unless one is running."""
        if not (settings.enable_ai_director and settings.ai_director_warmup_on_startup):
            return
        if self._task is not None and not self._task.done():
            return
        self._recheck_at = None
        # Set here, not when the task first runs: the cycle that starts the
        # check must already wait for it.
        self.state, self.detail = CHECKING, "reading the model list"
        self._task = asyncio.create_task(self.prepare())

    def recheck(self) -> None:
        """Check and load again at the next cycle (the server moved). Asked
        while a check is running, it is honoured when that check ends."""
        self._rechecks_asked += 1
        self._recheck_at = self._clock()

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    def _recheck_due(self) -> bool:
        return self._recheck_at is not None and self._clock() >= self._recheck_at

    async def prepare(self) -> str:
        """Check the server and the tag, then load the model. Never raises."""
        from app.ai.prompt_builder import token_calibration

        asked = self._rechecks_asked
        # What was learned about the tokenizer belongs to the model that was
        # loaded before; this one may be another.
        token_calibration.reset()
        try:
            return await self._prepare()
        finally:
            if self._rechecks_asked != asked:
                self._recheck_at = self._clock()

    async def _prepare(self) -> str:
        self.state, self.detail = CHECKING, "reading the model list"
        try:
            await self.inspect()
        except Exception as error:  # noqa: BLE001 - the text can carry the address
            return self._settle(
                UNREACHABLE,
                f"Ollama not answering: {type(error).__name__}",
                recheck=RECHECK_UNREACHABLE_SECONDS,
            )
        logger.info("AI Director effective configuration", **self.effective_config())
        if not self.installed:
            return self._settle(MISSING, _BLOCKING[MISSING], recheck=RECHECK_SECONDS)
        if self.capabilities and "completion" not in self.capabilities:
            return self._settle(UNSUITABLE, _BLOCKING[UNSUITABLE], recheck=RECHECK_SECONDS)
        return await self._warm()

    def _settle(self, state: str, detail: str, *, recheck: Optional[float] = None) -> str:
        self.state, self.detail = state, detail
        self._recheck_at = self._clock() + recheck if recheck else None
        log = logger.info if state == WARM else logger.warning
        log("AI Director model", state=state, detail=detail, model=self.model())
        return state

    # -- the server's answers -------------------------------------------------
    async def inspect(self) -> None:
        """``/api/tags`` (is the tag installed) and ``/api/show`` (its
        context length and capabilities). Read-only."""
        from app.agents.llm import ollama_base_url

        wanted = normal_tag(self.model())
        async with httpx.AsyncClient(
            base_url=ollama_base_url(),
            timeout=INSPECT_TIMEOUT_SECONDS,
            trust_env=False,
            transport=self._transport,
        ) as client:
            tags = await client.get("/api/tags")
            tags.raise_for_status()
            self.installed_tags = sorted(_tag_names(tags.json()))
            self.installed = wanted in {normal_tag(name) for name in self.installed_tags}
            if not self.installed:
                return
            shown = await client.post("/api/show", json={"model": self.model()})
            shown.raise_for_status()
            details = shown.json()
        self.model_context = _context_length(details)
        self.capabilities = _capabilities(details)

    async def _warm(self) -> str:
        from app.agents.llm import get_director_llm, invoke_llm
        from app.ai.cycle_metrics import response_metadata
        from app.ai.service_director import system_prompt

        self.state, self.detail = WARMING, "loading the model"
        started = self._clock()
        limit = float(settings.ai_director_warmup_timeout_seconds)
        try:
            response = await invoke_llm(
                get_director_llm(),
                [("system", system_prompt()), ("user", WARMUP_MESSAGE)],
                timeout=limit,
            )
        except asyncio.TimeoutError:
            return self._settle(
                FAILED, f"warm-up did not finish in {limit:g}s", recheck=RECHECK_SECONDS
            )
        except Exception as error:  # noqa: BLE001
            return self._settle(
                FAILED, f"warm-up failed: {type(error).__name__}", recheck=RECHECK_SECONDS
            )
        self.warmup_seconds = round(self._clock() - started, 2)
        self.load_seconds = response_metadata(response).get("load_ms")
        if self.load_seconds is not None:
            self.load_seconds = round(self.load_seconds / 1000.0, 2)
        return self._settle(WARM, f"loaded in {self.warmup_seconds:g}s")

    # -- reporting ------------------------------------------------------------
    def effective_config(self) -> dict[str, Any]:
        """What the director will actually use, and where each value came
        from. Sanitized: host and port of the server, never credentials."""
        from app.agents.llm import director_deadline_seconds, ollama_base_url, ollama_locator
        from app.ai.prompt_builder import output_reserve_tokens

        configured_model = str(getattr(settings, "ai_director_model", "") or "").strip()
        discovery = ollama_locator.status()
        return {
            "server": mask_url(ollama_base_url()),
            "server_source": (
                "OLLAMA_BASE_URL"
                if settings.ollama_base_url.strip()
                else (discovery.get("source") or "default")
            ),
            "model": self.model(),
            "model_source": "AI_DIRECTOR_MODEL" if configured_model else "OLLAMA_FAST_MODEL",
            "model_installed": self.installed,
            "model_context_tokens": self.model_context,
            "configured_context_tokens": int(settings.ollama_num_ctx),
            "effective_context_tokens": self.effective_context(),
            "context_source": _setting_source("ollama_num_ctx"),
            "max_output_tokens": int(settings.ai_director_max_tokens),
            "output_reserve_tokens": output_reserve_tokens(),
            "deadline_seconds": director_deadline_seconds(),
            "deadline_source": _setting_source("ai_director_deadline_seconds"),
            "keep_alive": settings.ollama_keep_alive,
            "structured_output": "json schema",
        }

    def status(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "detail": self.detail,
            "installed_tags": len(self.installed_tags),
            "capabilities": self.capabilities,
            "warmup_seconds": self.warmup_seconds,
            "model_load_seconds": self.load_seconds,
            **self.effective_config(),
        }


def _tag_names(payload: Any) -> set[str]:
    models = payload.get("models") if isinstance(payload, dict) else None
    names = set()
    for entry in models if isinstance(models, list) else []:
        if isinstance(entry, dict):
            names.update(str(entry[key]) for key in ("name", "model") if entry.get(key))
    return names


def _capabilities(details: Any) -> list[str]:
    """What the server says the model can do; a short list of short words,
    whatever a misbehaving server sends."""
    listed = details.get("capabilities") if isinstance(details, dict) else None
    return [str(item)[:40] for item in (listed if isinstance(listed, list) else [])[:16]]


def _context_length(details: Any) -> Optional[int]:
    """``<architecture>.context_length`` from ``/api/show``'s model_info."""
    info = details.get("model_info") if isinstance(details, dict) else None
    for key, value in (info or {}).items():
        if str(key).endswith(".context_length") and isinstance(value, int) and value > 0:
            return value
    return None


director_model_state = DirectorModel()
