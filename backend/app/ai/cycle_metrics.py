"""Where a director cycle's time went, and what the model server said about
its own part of it.

``StageTimer`` splits the wall time of one cycle into named stages.
``response_metadata`` reads the counters Ollama returns with a reply (model
load, prompt evaluation, generation). ``LatencyWindow`` keeps the last cycles
that reached the model and reports their median and 95th percentile, which
is what decides whether the model is fast enough to act without approval.
"""

from __future__ import annotations

import math
import time
from collections import deque
from typing import Any, Callable, Optional, Sequence

_NS_PER_MS = 1_000_000
_DURATIONS = (
    ("load_duration", "load_ms"),
    ("prompt_eval_duration", "prompt_eval_ms"),
    ("eval_duration", "eval_ms"),
)
_COUNTS = (("prompt_eval_count", "prompt_tokens"), ("eval_count", "output_tokens"))

WINDOW_SIZE = 120
# Fewer cycles than this say too little for a percentile to decide anything.
MIN_SAMPLES = 10


def _positive_int(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def response_metadata(response: Any) -> dict[str, Any]:
    """Ollama's timing and token counters from a reply, in milliseconds.
    Empty for a reply that carries none (another server, a test double)."""
    raw = getattr(response, "response_metadata", None)
    if not isinstance(raw, dict):
        return {}
    found: dict[str, Any] = {}
    for key, name in _DURATIONS:
        nanoseconds = _positive_int(raw.get(key))
        if nanoseconds is not None:
            found[name] = round(nanoseconds / _NS_PER_MS, 1)
    for key, name in _COUNTS:
        count = _positive_int(raw.get(key))
        if count is not None:
            found[name] = count
    if found.get("eval_ms") and found.get("output_tokens"):
        found["tokens_per_second"] = round(found["output_tokens"] / (found["eval_ms"] / 1000.0), 1)
    if raw.get("done_reason"):
        found["done_reason"] = str(raw["done_reason"])
    return found


def nearest_rank(values: Sequence[float], fraction: float) -> Optional[float]:
    """The nearest-rank percentile of ``values``; None when there are none."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(len(ordered) * fraction - 1e-9))
    return ordered[min(len(ordered), rank) - 1]


class StageTimer:
    """Wall time of one cycle, split at each ``lap``."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self.started = clock()
        self._mark = self.started
        self.stages: dict[str, int] = {}

    def lap(self, name: str) -> None:
        now = self._clock()
        self.stages[f"{name}_ms"] = int((now - self._mark) * 1000)
        self._mark = now

    def total_ms(self) -> int:
        return int((self._clock() - self.started) * 1000)


class LatencyWindow:
    """The latest cycle latencies (milliseconds) and their percentiles."""

    def __init__(self, size: int = WINDOW_SIZE) -> None:
        self._values: deque[int] = deque(maxlen=size)

    def add(self, milliseconds: float) -> None:
        self._values.append(int(milliseconds))

    def clear(self) -> None:
        self._values.clear()

    def __len__(self) -> int:
        return len(self._values)

    def percentile(self, fraction: float) -> Optional[int]:
        """Nearest-rank percentile; None with no samples."""
        return nearest_rank(self._values, fraction)

    def settled_p95(self) -> Optional[int]:
        """The 95th percentile once there are enough cycles to trust it."""
        return self.percentile(0.95) if len(self._values) >= MIN_SAMPLES else None

    def status(self) -> dict[str, Any]:
        return {
            "samples": len(self._values),
            "p50_ms": self.percentile(0.50),
            "p95_ms": self.percentile(0.95),
        }
