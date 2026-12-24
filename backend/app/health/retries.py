"""How many times a component has retried and when it tries next.

Every transport already keeps these numbers for its own status endpoint
(the switcher session, the EasyWorship link, the camera streams, the PTZ
transports, the memory gate, the director's inference backoff). This reads
them, and only them: two numbers per component, never the address or the
error text that sits beside them in those statuses.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Iterable, Optional

from app.logging_config import get_logger

logger = get_logger(__name__)

RETRIES = "retries"
NEXT_RETRY = "next_retry_seconds"


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return round(float(value), 1)


def _count(value: Any) -> Optional[int]:
    number = _number(value)
    return None if number is None else int(number)


def _entry(retries: Any, next_retry: Any) -> dict:
    return {RETRIES: _count(retries), NEXT_RETRY: _number(next_retry)}


def _combined(entries: Iterable[dict]) -> dict:
    """Several transports behind one component: retries added up, and the
    soonest next attempt."""
    entries = list(entries)
    counts = [e[RETRIES] for e in entries if e[RETRIES] is not None]
    waits = [e[NEXT_RETRY] for e in entries if e[NEXT_RETRY] is not None]
    return {RETRIES: sum(counts) if counts else None, NEXT_RETRY: min(waits) if waits else None}


def _atem() -> dict:
    from app.dependencies import get_atem_service_instance

    status = get_atem_service_instance().status()
    return _entry(status.get("connect_attempts"), status.get("next_retry_in"))


def _easyworship() -> dict:
    from app.easyworship.service import easyworship_service

    link = easyworship_service.status().get("connection") or {}
    return _entry(link.get("retry_attempts"), link.get("next_retry_in"))


def _mixer() -> dict:
    from app.mixer.service import mixer_service

    status = mixer_service.status()
    return _entry(status.get("reconnect_attempts"), status.get("next_retry_in"))


def _memory() -> dict:
    from app.memory.capability import memory_capability

    status = memory_capability.status()
    return _entry(status.get("failures"), status.get("next_check_seconds"))


def _ai_director() -> dict:
    from app.agents.llm import director_backoff

    status = director_backoff.status()
    waiting = status.get("seconds_until_retry") if status.get("degraded") else None
    return _entry(status.get("consecutive_failures"), waiting)


def _vision() -> dict:
    from app.vision.frame_capture import frame_capture

    # The capture status carries the reconnect count; the wait is the
    # provider's own and is not repeated there.
    return _combined(_entry(i.get("reconnects"), None) for i in frame_capture.status().values())


def _cameras() -> dict:
    from app.cameras.service import camera_service

    drivers = list(getattr(camera_service, "_drivers", {}).values())
    links = [(driver.health() or {}).get("visca") or {} for driver in drivers]
    return _combined(_entry(v.get("reconnect_count"), v.get("next_retry_in")) for v in links)


READERS: Dict[str, Callable[[], dict]] = {
    "atem": _atem,
    "easyworship": _easyworship,
    "mixer": _mixer,
    "memory": _memory,
    "ai_director": _ai_director,
    "vision": _vision,
    "cameras": _cameras,
}


def retry_state() -> Dict[str, dict]:
    """``{component: {"retries": n, "next_retry_seconds": s}}`` for the
    components that keep such numbers. One that cannot be read is left out."""
    state: Dict[str, dict] = {}
    for name, read in READERS.items():
        try:
            state[name] = read()
        except Exception as exc:  # noqa: BLE001 - a status that cannot be read is not news here
            logger.debug("retry state not readable", component=name, error=type(exc).__name__)
    return state
