"""Load the text embedder before a service needs it.

The local embedding model takes tens of seconds to load. Left to the first
call, that wait landed inside the AI director's first cycle. Here it runs
once at startup, in a worker thread, with its own time limit; the director
runs without retrieved memory until it is done (see
``MemoryManager.retrieve_similar_moments``).
"""

from __future__ import annotations

import asyncio
import contextlib
import time

from app.config import settings
from app.logging_config import get_logger

from .embeddings import text_embedder

logger = get_logger(__name__)


class MemoryWarmup:
    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        self.state = "not_started"
        self.seconds: float | None = None

    async def start(self) -> None:
        if self._task is not None or not settings.embedding_warmup_on_startup:
            return
        self._task = asyncio.create_task(self.run())

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def run(self) -> str:
        """One bounded attempt. A load that outlasts the limit is left to
        finish in its thread; it is not started again."""
        started = time.monotonic()
        self.state = "warming"
        try:
            space = await asyncio.wait_for(
                asyncio.to_thread(text_embedder.warm),
                timeout=settings.embedding_warmup_timeout_seconds,
            )
        except asyncio.TimeoutError:
            self.state = "slow"
            logger.warning(
                "Embedding warm-up is taking longer than its limit; it continues in the background "
                "and the AI director runs without retrieved memory until it finishes",
                limit_seconds=settings.embedding_warmup_timeout_seconds,
            )
        except Exception as error:  # noqa: BLE001 - memory is optional; startup goes on
            self.state = "failed"
            logger.warning("Embedding warm-up failed", error=type(error).__name__)
        else:
            self.state = "warm"
            self.seconds = round(time.monotonic() - started, 2)
            logger.info("Embedding warm-up done", space=space, seconds=self.seconds)
        return self.state

    def status(self) -> dict:
        return {"state": self.state, "seconds": self.seconds}


memory_warmup = MemoryWarmup()
