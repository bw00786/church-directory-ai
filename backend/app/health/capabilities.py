"""What the room can do right now, worked out from the component rows.

A component row says how one integration is doing. An operator needs the
other view: can I still cut, is the AI still advising, are slides under
control. Each capability names the components it cannot work without
(``needs``) and the ones that make it better (``uses``).

Also here: which components the rig says a service cannot start without, and
the readiness verdict that follows from that.

Everything in this module is a pure function of the rows. Wording is fixed
(component names and states only), so the result is safe to serve on the
public ``/health/ready``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

# Every component the health registry reports, in display order.
COMPONENTS: Tuple[str, ...] = (
    "database",
    "memory",
    "atem",
    "livestream",
    "cameras",
    "easyworship",
    "mixer",
    "audio",
    "ollama",
    "ai_director",
    "slide_verification",
    "vision",
    "voice",
)

AVAILABLE = "available"
DEGRADED = "degraded"
UNAVAILABLE = "unavailable"
DISABLED = "disabled"
MOCK = "mock"

READY = "ready"
NOT_READY = "not_ready"

_FAILING = ("degraded", "down")


@dataclass(frozen=True)
class Capability:
    id: str
    label: str
    needs: Tuple[str, ...]
    uses: Tuple[str, ...] = ()


CAPABILITIES: Tuple[Capability, ...] = (
    Capability("manual_control", "Manual control from the app", needs=("atem",), uses=("cameras",)),
    Capability("vision_framing", "Vision-based framing", needs=("vision", "cameras")),
    Capability("audio_cues", "Audio-driven cues", needs=("mixer",), uses=("audio",)),
    Capability(
        "presentation",
        "Presentation (slides)",
        needs=("easyworship",),
        uses=("slide_verification",),
    ),
    Capability("stream_telemetry", "Stream telemetry", needs=("atem", "livestream")),
    Capability("memory", "Production memory", needs=("database",), uses=("memory",)),
    Capability("advisory_ai", "Advisory AI", needs=("ollama", "ai_director")),
)


def _status(components: Dict[str, dict], name: str) -> str:
    """The row's status; a missing or malformed row is ``unknown``, which
    counts as a problem and never as working."""
    status = (components.get(name) or {}).get("status")
    return status if isinstance(status, str) else "unknown"


def _state(needs: Dict[str, str], uses: Dict[str, str]) -> str:
    needed = set(needs.values())
    if "off" in needed:
        return DISABLED
    if "down" in needed:
        return UNAVAILABLE
    every = needed | set(uses.values())
    if every & {"degraded", "down", "unknown"}:
        return DEGRADED
    return MOCK if "mock" in every else AVAILABLE


def _because(statuses: Dict[str, str]) -> str:
    """The components that are not plainly working, e.g. ``atem down, cameras degraded``."""
    return ", ".join(f"{name} {status}" for name, status in statuses.items() if status != "ok")


def capability_report(components: Dict[str, dict]) -> Dict[str, dict]:
    """State of each capability: ``available``, ``degraded``, ``unavailable``,
    ``disabled`` (switched off by configuration) or ``mock`` (works, but
    against a mock: not the real equipment)."""
    report = {}
    for capability in CAPABILITIES:
        needs = {name: _status(components, name) for name in capability.needs}
        uses = {name: _status(components, name) for name in capability.uses}
        report[capability.id] = {
            "label": capability.label,
            "state": _state(needs, uses),
            "detail": _because({**needs, **uses}),
            "needs": list(capability.needs),
            "uses": list(capability.uses),
        }
    return report


# -- required and optional ------------------------------------------------------

_REQUIRED_PROBLEM = {
    "down": "down",
    "off": "required, but switched off",
    "mock": "required, but running as a mock",
    "unknown": "required, but not reporting",
}


def mocked(components: Dict[str, dict]) -> List[str]:
    """Components answering from a mock. Listed on their own so a mock is
    never read as the real equipment working."""
    return [name for name in components if _status(components, name) == "mock"]


def blocking(components: Dict[str, dict], required: Optional[Sequence[str]]) -> List[dict]:
    """What stands between this system and ``ready``.

    With no list from the rig, every component counts and only ``down``
    blocks (the behaviour before the rig could say). With a list, the named
    components must be really working: down, switched off or mocked all
    block; the others are optional and never do."""
    if required is None:
        return [
            {"component": name, "reason": "down"}
            for name in components
            if _status(components, name) == "down"
        ]
    found = []
    for name in required:
        reason = _REQUIRED_PROBLEM.get(_status(components, name))
        if reason:
            found.append({"component": name, "reason": reason})
    return found


def verdict(components: Dict[str, dict], required: Optional[Sequence[str]] = None) -> str:
    """``not_ready`` when something blocks, ``degraded`` when anything at all
    is degraded or down, else ``ready``."""
    if blocking(components, required):
        return NOT_READY
    statuses = {_status(components, name) for name in components}
    return DEGRADED if statuses & {"degraded", "down", "unknown"} else READY


def is_required(name: str, required: Optional[Sequence[str]]) -> bool:
    return required is None or name in required


def is_failing(status: Optional[str]) -> bool:
    return status in _FAILING or status == "unknown"


def unknown_components(names: Iterable[str]) -> List[str]:
    return sorted(set(names) - set(COMPONENTS))
