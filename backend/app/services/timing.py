"""Timing helpers shared by the device links (camera, switcher, mixer, slides)."""

from __future__ import annotations

import random
from typing import Optional


def jittered(delay: float, fraction: float) -> float:
    """``delay`` stretched by up to ``fraction`` of itself, so that several
    links retrying on the same schedule do not fall into step."""
    # Pacing only; nothing secret depends on it.
    return delay * (1.0 + random.random() * fraction)  # nosec B311


def age(now: float, then: Optional[float], digits: int = 1) -> Optional[float]:
    """Seconds from ``then`` to ``now``, or None when it never happened."""
    return None if then is None else round(now - then, digits)


def remaining(now: float, deadline: Optional[float]) -> Optional[float]:
    """Seconds from ``now`` to ``deadline`` (never negative), or None."""
    return None if deadline is None else round(max(0.0, deadline - now), 1)
