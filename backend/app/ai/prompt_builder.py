"""Builds the AI Service Director's per-cycle user prompt.

The system prompt (prompts/service_director.txt) carries the role, shot
grammar, pacing rules and the output spec with worked examples; this module
renders the *live* part as clearly delimited sections a human director would
glance at: timing, who is speaking, where we are in the plan, what is on air,
vision, transcript, recent actions, house rules, retrieved memory.

Every section degrades gracefully when the ServiceContext snapshot lacks a
key (older snapshots, tests), so the prompt never depends on fields another
component has not published yet. The whole prompt is kept within the model's
context window (OLLAMA_NUM_CTX) by trimming the bulkiest sections first.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence

from app.config import settings
from app.logging_config import get_logger

logger = get_logger(__name__)

PROMPTS_DIR = Path(__file__).parent / "prompts"
DEFAULT_HOUSE_RULES_PATH = PROMPTS_DIR / "house_rules_default.md"
DEFAULT_HOUSE_RULES_FILE = "data/house-rules.md"

SECTION_ORDER = (
    "TIMING",
    "WHO IS SPEAKING",
    "PLAN CURSOR",
    "ON AIR",
    "VISION",
    "RECENT TRANSCRIPT",
    "RECENT ACTIONS + PREVIOUS DECISION",
    "HOUSE RULES",
    "MEMORY",
)

# Conservative chars-per-token for mixed prose/JSON on Qwen-class tokenizers.
# The starting assumption, and the most optimistic the estimate ever gets;
# what the model reports can only make it more careful (below).
_CHARS_PER_TOKEN = 3.5
_MIN_CHARS_PER_TOKEN = 2.0
_MAX_CHARS_PER_TOKEN = 4.5
# Shorter prompts say little about the tokenizer.
_CALIBRATION_MIN_CHARS = 400
# Tokens kept free for the model's reply and chat-template overhead.
_OUTPUT_RESERVE_TOKENS = 512

# No single item may crowd out the rest: one long transcript line, action
# entry or remembered moment is cut to these lengths (characters), and no
# more than this many remembered moments are rendered whatever was retrieved.
_MAX_TRANSCRIPT_LINE_CHARS = 400
_MAX_ACTION_CHARS = 200
_MAX_MEMORY_TEXT_CHARS = 300
_MAX_MEMORY_ITEMS = 8

SINGING_STATES = {"hymn", "congregational_song", "closing_hymn"}


class TokenCalibration:
    """Characters per token, corrected by the prompt token count the model
    reports for prompts it was actually sent.

    The estimate only ever becomes more careful than the starting
    assumption, never less: a count that says the tokenizer is sparser moves
    it back towards the assumption and no further. A denser tokenizer is
    believed when two replies in a row say so (the less extreme of the two);
    one odd reply changes nothing, so it cannot shrink the budget until a
    restart. A count too small to be the whole prompt (a server that reports
    only the uncached part) falls outside the plausible range and is ignored.
    """

    def __init__(self) -> None:
        self.chars_per_token = _CHARS_PER_TOKEN
        self.samples = 0
        self._denser: Optional[float] = None  # a denser reading awaiting a second

    def observe(self, chars: int, tokens: Optional[int]) -> None:
        if not tokens or tokens <= 0 or chars < _CALIBRATION_MIN_CHARS:
            return
        measured = chars / tokens
        if not _MIN_CHARS_PER_TOKEN <= measured <= _MAX_CHARS_PER_TOKEN:
            return
        self.samples += 1
        if measured >= self.chars_per_token:
            self._denser = None
            relaxed = self.chars_per_token + 0.1 * (measured - self.chars_per_token)
            self.chars_per_token = min(_CHARS_PER_TOKEN, relaxed)
            return
        previous, self._denser = self._denser, measured
        if previous is not None:
            self.chars_per_token = min(self.chars_per_token, max(previous, measured))

    def reset(self) -> None:
        self.__init__()

    def status(self) -> dict:
        return {"chars_per_token": round(self.chars_per_token, 3), "samples": self.samples}


token_calibration = TokenCalibration()


def _clip(value: Any, limit: int) -> str:
    text = str(value or "").strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def estimate_tokens(text: str) -> int:
    """Cheap, deterministic token estimate (no tokenizer dependency), using
    the measured characters per token once the model has reported some."""
    if not text:
        return 0
    return int(math.ceil(len(text) / token_calibration.chars_per_token))


def output_reserve_tokens() -> int:
    """Tokens kept free for the reply (AI_DIRECTOR_MAX_TOKENS) and the chat
    template around the two messages."""
    return max(_OUTPUT_RESERVE_TOKENS, int(getattr(settings, "ai_director_max_tokens", 320) or 320) + 128)


def prompt_token_budget(system_prompt_tokens: int = 0, context_tokens: Optional[int] = None) -> int:
    """Tokens available for the user prompt inside the model's context
    (``context_tokens``, else OLLAMA_NUM_CTX). Zero or less means nothing
    fits: the system prompt and the reply reserve already fill the context."""
    context = int(settings.ollama_num_ctx) if context_tokens is None else int(context_tokens)
    return context - system_prompt_tokens - output_reserve_tokens()


def transcript_confidence_floor() -> float:
    value = getattr(settings, "ai_director_transcript_min_confidence", 0.3)
    try:
        return max(0.0, min(1.0, float(value)))
    except (TypeError, ValueError):
        return 0.3


# ---------------------------------------------------------------------------
# House rules (operator-editable)


_house_rules_cache: dict[str, Any] = {"path": None, "mtime": None, "text": None}


def house_rules_path() -> Path:
    return Path(str(getattr(settings, "ai_director_house_rules_file", DEFAULT_HOUSE_RULES_FILE) or DEFAULT_HOUSE_RULES_FILE))


def load_house_rules() -> str:
    """Operator's house rules from AI_DIRECTOR_HOUSE_RULES_FILE when present,
    else the shipped defaults. Cached by path+mtime so edits apply live."""
    path = house_rules_path()
    try:
        mtime = path.stat().st_mtime if path.is_file() else None
    except OSError:
        mtime = None
    cache = _house_rules_cache
    if cache["path"] == str(path) and cache["mtime"] == mtime and cache["text"] is not None:
        return cache["text"]
    text = ""
    if mtime is not None:
        try:
            text = path.read_text(encoding="utf-8").strip()
        except OSError:
            logger.warning("House rules file unreadable; using defaults", path=str(path))
            text = ""
    if not text:
        text = DEFAULT_HOUSE_RULES_PATH.read_text(encoding="utf-8").strip()
    cache.update(path=str(path), mtime=mtime, text=text)
    return text


# ---------------------------------------------------------------------------
# Section renderers. Each takes the snapshot (plus helpers) and returns lines.


def _fmt_seconds(value: Any) -> str:
    if value is None:
        return "unknown"
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return str(value)
    if seconds < 0:
        return "unknown"
    if seconds >= 3600:
        return f"{seconds / 3600:.1f} h"
    if seconds >= 120:
        return f"{seconds / 60:.1f} min"
    return f"{seconds:.0f} s"


def _age_from(ts: Any, now: datetime) -> Optional[float]:
    if ts is None:
        return None
    if isinstance(ts, (int, float)):
        return max(0.0, now.timestamp() - float(ts))
    if isinstance(ts, str):
        try:
            ts = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            return None
    if isinstance(ts, datetime):
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return max(0.0, (now - ts).total_seconds())
    return None


def render_timing(snapshot: dict, now: datetime) -> list[str]:
    clock = snapshot.get("updated_at") or now.isoformat(timespec="seconds")
    lines = [
        f"Clock: {clock}",
        f"Service state: {snapshot.get('service_state', 'unknown')}",
        f"Time in this state: {_fmt_seconds(snapshot.get('seconds_in_state'))}",
        f"Since last cut: {_fmt_seconds(snapshot.get('seconds_since_last_cut'))}",
    ]
    song_phase = snapshot.get("song_phase")
    if song_phase is None and isinstance(snapshot.get("singing"), dict):
        song_phase = snapshot["singing"].get("phase")
    if song_phase:
        lines.append(f"Song phase: {song_phase}")
    return lines


def _recently_singing_roles(snapshot: dict) -> set:
    """Roles with a transcript line marked as singing in the last 20 seconds."""
    return {
        line.get("role")
        for line in snapshot.get("transcript_recent") or []
        if isinstance(line, dict) and line.get("is_singing") and (line.get("age_seconds") or 0) <= 20
    }


def _speaking_detail(info: dict, now: datetime) -> str:
    """What is known about one role: no audio, speaking, or measured silent."""
    if info.get("available") is False:
        return "UNKNOWN (no audio for this role; not evidence of silence)"
    if info.get("speaking"):
        speaking_for = info.get("speaking_for")
        if speaking_for is None:
            speaking_for = _age_from(info.get("since"), now)
        return f"SPEAKING for {_fmt_seconds(speaking_for)}"
    last = info.get("last_spoke_at")
    ago = None if last is None else _age_from(last, now)
    if ago is None:
        return "silent (has not spoken)"
    return f"silent (last spoke {_fmt_seconds(ago)} ago)"


def _role_lines(roles: dict, singing_roles: set, now: datetime) -> list[str]:
    lines = []
    for role, info in roles.items():
        info = info if isinstance(info, dict) else {}
        detail = _speaking_detail(info, now)
        if role in singing_roles or info.get("singing") or info.get("is_singing"):
            detail += " [singing]"
        lines.append(f"- {role}: {detail}")
    return lines


def render_speaking(snapshot: dict, now: datetime) -> list[str]:
    roles = snapshot.get("speaking_roles")
    singing_roles = _recently_singing_roles(snapshot)
    if isinstance(roles, dict) and roles:
        lines = _role_lines(roles, singing_roles, now)
        active = snapshot.get("active_speakers")
        if active:
            lines.append(f"Active now: {', '.join(str(a) for a in active)}")
        return lines
    speaker = snapshot.get("speaker")
    if speaker and snapshot.get("speaking"):
        tag = " [singing]" if speaker in singing_roles else ""
        return [f"- {speaker}: SPEAKING{tag}", "(per-role timing not available)"]
    if speaker:
        return [f"- {speaker}: last heard, now silent", "(per-role timing not available)"]
    return ["Nobody is speaking (no audio observation yet)."]


def _element_summary(element: Any) -> dict:
    if element is None:
        return {}
    if isinstance(element, dict):
        return element
    # app.domain.service_plan.ServiceElement
    state = getattr(element, "type", None)
    return {
        "label": getattr(element, "id", None),
        "state": getattr(state, "value", state),
        "speaker": getattr(element, "speaker", None),
        "camera_role": getattr(element, "camera_role", None),
        "easyworship_item": getattr(element, "easyworship_item", None),
    }


def _fmt_element(prefix: str, element: Optional[dict]) -> str:
    if not element:
        return f"{prefix}: (none)"
    parts = [str(element.get("label") or element.get("id") or "?")]
    if element.get("state"):
        parts.append(f"state={element['state']}")
    if element.get("speaker"):
        parts.append(f"speaker={element['speaker']}")
    if element.get("camera_role"):
        parts.append(f"camera={element['camera_role']}")
    item = element.get("easyworship_item") or element.get("easyworship")
    if item:
        parts.append(f"slides={item!s}")
    return f"{prefix}: " + "; ".join(parts)


def _element_at(elements: list[dict], index: Any, offset: int) -> Optional[dict]:
    if not isinstance(index, int) or not 0 <= index + offset < len(elements):
        return None
    return elements[index + offset]


def _explicit_cursor(cursor: dict, elements: list[dict]) -> tuple:
    """(index, previous, current, next, position line) from the snapshot's
    own cursor; neighbours it does not name are read from the plan."""
    index = cursor.get("index")
    total = cursor.get("total") or len(elements)
    around = []
    for key, offset in (("previous", -1), ("current", 0), ("next", 1)):
        named = cursor.get(key)
        around.append(named if named is not None else _element_at(elements, index, offset))
    pos = f"You are at element {index + 1} of {total}." if isinstance(index, int) else "Position in plan: unknown."
    return index, around[0], around[1], around[2], pos


def _inferred_cursor(snapshot: dict, elements: list[dict]) -> tuple:
    """The same, guessed from the service state when there is no cursor."""
    state = snapshot.get("service_state")
    index = next((i for i, e in enumerate(elements) if e.get("state") == state), None)
    total = len(elements)
    if index is None:
        first = elements[0] if elements else None
        return None, None, None, first, f"Position in plan: not yet matched ({total} planned elements)."
    previous = elements[index - 1] if index > 0 else None
    nxt = elements[index + 1] if index + 1 < total else None
    pos = f"You are at element {index + 1} of {total} (inferred from the service state)."
    return index, previous, elements[index], nxt, pos


def _plan_line(position: int, element: dict, current: bool) -> str:
    bits = [str(element.get("label") or element.get("id") or "?")]
    if element.get("state"):
        bits.append(str(element["state"]))
    if element.get("camera_role"):
        bits.append(f"cam={element['camera_role']}")
    item = element.get("easyworship_item") or element.get("easyworship")
    if item:
        bits.append(f"slides={item}")
    return f"{'>' if current else ' '} {position + 1}. " + " | ".join(bits)


def render_plan_cursor(snapshot: dict, plan_elements: Sequence[Any]) -> list[str]:
    cursor = snapshot.get("plan_cursor")
    elements = [_element_summary(e) for e in plan_elements]
    if isinstance(cursor, dict) and cursor:
        index, previous, current, nxt, pos = _explicit_cursor(cursor, elements)
    else:
        index, previous, current, nxt, pos = _inferred_cursor(snapshot, elements)
    lines = [
        pos,
        _fmt_element("Previous", _element_summary(previous)),
        _fmt_element("Current", _element_summary(current)),
        _fmt_element("Next", _element_summary(nxt)),
    ]
    if elements:
        lines.append("Full plan (> marks current):")
        lines.extend(
            _plan_line(i, element, index is not None and i == index) for i, element in enumerate(elements)
        )
    lines.append("The plan is a guide: deviate when the room is clearly doing something else.")
    return lines


def render_on_air(snapshot: dict) -> list[str]:
    program = snapshot.get("atem_program")
    preview = snapshot.get("atem_preview")
    # A dropped control link leaves the last values seen, which may be old.
    age = "" if snapshot.get("atem_state_current", True) else " (last known; ATEM link is down)"
    lines = [
        f"ATEM program input: {program if program is not None else 'unknown'}{age}",
        f"ATEM preview input: {preview if preview is not None else 'unknown'}{age}",
        f"Camera role on air: {snapshot.get('camera_role') or 'unknown'}",
        f"EasyWorship item: {snapshot.get('easyworship_item') or 'unknown'}",
    ]
    slide = snapshot.get("easyworship_slide")
    if slide is None and isinstance(snapshot.get("easyworship"), dict):
        slide = snapshot["easyworship"].get("slide_no")
    if slide is not None:
        lines.append(f"EasyWorship slide: {slide}")
    return lines


def _tri_state(value: Any, yes: str, no: str, unknown: str) -> str:
    if value:
        return yes
    return no if value is False else unknown


def _camera_vision_line(key: Any, observation: Any) -> str:
    obs = observation if isinstance(observation, dict) else {}
    present = _tri_state(obs.get("person_present"), "person present", "EMPTY (no person)", "person: unknown")
    roi = _tri_state(obs.get("person_in_roi"), "framed in ROI", "not in ROI", "ROI: unknown")
    return f"- {key}: {present}; {roi}; frame {obs.get('frame_health') or 'unknown'}"


def _camera_vision_lines(cameras: Any) -> list[str]:
    if not isinstance(cameras, dict) or not cameras:
        return ["No per-camera detections yet."]
    lines = [_camera_vision_line(key, obs) for key, obs in cameras.items()]
    blind = [str(key) for key, obs in cameras.items() if isinstance(obs, dict) and obs.get("person_present") is None]
    if blind:
        lines.append(
            f"No usable frame for: {', '.join(blind)}. That is not evidence the stage is empty; "
            "do not act on it."
        )
    return lines


def render_vision(snapshot: dict) -> list[str]:
    vision = snapshot.get("vision")
    if not isinstance(vision, dict) or not vision:
        return ["No vision data (vision disabled or no frames yet). Do not assume the stage is empty."]
    lines = []
    health = vision.get("program_health")
    if health is not None:
        lines.append(f"Program feed health: {health}")
    lines.extend(_camera_vision_lines(vision.get("cameras")))
    semantic = vision.get("semantic") or {}
    if isinstance(semantic, dict) and semantic:
        lines.append("Semantic cues: " + ", ".join(f"{k}={v}" for k, v in list(semantic.items())[:6]))
    return lines


def _entries_from_lines(context_lines: Iterable[Any], now: datetime) -> list[dict]:
    return [
        {
            "role": getattr(line, "speaker_role", None),
            "text": getattr(line, "text", ""),
            "age_seconds": _age_from(getattr(line, "timestamp", None), now),
            "confidence": None,
            "is_singing": None,
        }
        for line in context_lines or []
    ]


def _entries_from_text(raw: Any) -> list[dict]:
    if not isinstance(raw, str) or not raw.strip():
        return []
    entries = []
    for raw_line in raw.splitlines():
        role, _, text = raw_line.partition(": ")
        entries.append({"role": role if text else None, "text": text or raw_line,
                        "age_seconds": None, "confidence": None, "is_singing": None})
    return entries


def _transcript_entries(snapshot: dict, context_lines: Iterable[Any], now: datetime) -> list[dict]:
    structured = snapshot.get("transcript_recent")
    if isinstance(structured, list):
        return [e for e in structured if isinstance(e, dict)]
    return _entries_from_lines(context_lines, now) or _entries_from_text(snapshot.get("recent_transcript"))


def _below_floor(entry: dict, floor: float) -> bool:
    confidence = entry.get("confidence")
    if confidence is None:
        return False
    try:
        return float(confidence) < floor
    except (TypeError, ValueError):
        return False


def _transcript_line(entry: dict) -> str:
    age = entry.get("age_seconds")
    age_txt = f"[{float(age):.0f}s ago]" if isinstance(age, (int, float)) else "[age ?]"
    conf = entry.get("confidence")
    conf_txt = f" (conf {float(conf):.2f})" if isinstance(conf, (int, float)) else ""
    sing = " [singing]" if entry.get("is_singing") else ""
    text = _clip(entry.get("text"), _MAX_TRANSCRIPT_LINE_CHARS)
    return f"{age_txt} {entry.get('role') or 'unknown'}{conf_txt}{sing}: {text}"


def render_transcript(snapshot: dict, context_lines: Iterable[Any], now: datetime, *,
                      floor: float, limit: int = 12) -> tuple[list[str], int]:
    """Returns (lines, dropped_count)."""
    entries = _transcript_entries(snapshot, context_lines, now)
    kept = [entry for entry in entries if not _below_floor(entry, floor)]
    dropped = len(entries) - len(kept)
    kept = kept[-limit:]
    if not kept:
        note = f" ({dropped} low-confidence line(s) hidden)" if dropped else ""
        return [f"No recent transcript{note}."], dropped
    lines = [_transcript_line(entry) for entry in kept]
    if dropped:
        lines.append(f"({dropped} line(s) below confidence {floor:.2f} hidden)")
    return lines, dropped


def _previous_decision_line(previous: Any) -> str:
    if not isinstance(previous, dict) or not previous:
        return "Previous decision: none this service."
    acts = previous.get("actions") or []
    act_txt = ", ".join(
        f"{a.get('type')}{'->' + str(a.get('camera_role')) if a.get('camera_role') else ''}"
        for a in acts if isinstance(a, dict)
    ) or "none"
    try:
        conf = f"{float(previous.get('confidence', 0.0)):.2f}"
    except (TypeError, ValueError):
        conf = "?"
    return (
        f"Previous decision: {previous.get('decision', '?')} (confidence {conf}); "
        f"actions: {act_txt}; reason: {str(previous.get('reason') or '').strip()[:160]}"
    )


def render_recent_actions(snapshot: dict) -> list[str]:
    actions = snapshot.get("last_actions") or []
    lines = ["Recent actions (oldest first):"]
    if actions:
        lines.extend(f"- {_clip(a, _MAX_ACTION_CHARS)}" for a in list(actions)[-8:])
    else:
        lines.append("- none yet")
    lines.append(_previous_decision_line(snapshot.get("previous_decision") or snapshot.get("last_decision")))
    return lines


def render_house_rules(house_rules: str, house_style: Sequence[str]) -> list[str]:
    lines = [house_rules.strip() or "(no house rules configured)"]
    if house_style:
        lines.append("")
        lines.append("Learned from this operator's own past decisions (same service state):")
        lines.extend(f"- {rule}" for rule in house_style)
    return lines


_MEMORY_TAGS = (("service_state", "state"), ("speaker_role", "speaker"), ("outcome", "outcome"))


def _memory_line(item: dict) -> str:
    meta = item.get("metadata") or {}
    tags = [str(item.get("service_date") or ""), str(item.get("category") or "")]
    tags.extend(f"{label}={meta[key]}" for key, label in _MEMORY_TAGS if meta.get(key))
    sim = item.get("similarity")
    sim_txt = f" (similarity={float(sim):.2f})" if isinstance(sim, (int, float)) else ""
    return f"- [{', '.join(t for t in tags if t)}] {_clip(item.get('text'), _MAX_MEMORY_TEXT_CHARS)}{sim_txt}"


def render_memory(history: Sequence[dict] | str) -> list[str]:
    if isinstance(history, str):
        return [history]
    if not history:
        return ["None found for this moment."]
    lines = ["Advisory only: past moments can be stale or from a different service. Live signals win."]
    lines.extend(_memory_line(item) for item in list(history)[:_MAX_MEMORY_ITEMS])
    return lines


# ---------------------------------------------------------------------------


@dataclass
class PromptBuild:
    text: str
    sections: dict[str, str]
    token_estimate: int
    budget: int
    trimmed: list[str] = field(default_factory=list)
    dropped_transcript_lines: int = 0
    # False when the prompt is still over the budget after every trim. Such a
    # prompt must not be sent: the server would cut it to fit, from the top.
    fits: bool = True


def _assemble(sections: dict[str, str]) -> str:
    parts = []
    for name in SECTION_ORDER:
        body = sections.get(name, "").rstrip()
        parts.append(f"=== {name} ===\n{body}")
    parts.append("=== DECIDE ===\nReturn exactly one JSON object matching the OUTPUT SPEC. What should happen next?")
    return "\n\n".join(parts)


_TRIMMED_NOTE = "None (left out to fit the context window)."
_MIN_HOUSE_RULES_CHARS = 200


@dataclass
class _Draft:
    """The sections being fitted, and what each trimming step needs."""

    snapshot: dict
    context_lines: Any
    now: datetime
    floor: float
    rules: str
    history: Any
    house_style: Sequence[str]
    sections: dict[str, str]
    budget: int
    dropped: int = 0

    def tokens(self) -> int:
        return estimate_tokens(_assemble(self.sections))

    def set_transcript(self, limit: int) -> None:
        lines, self.dropped = render_transcript(self.snapshot, self.context_lines, self.now,
                                                floor=self.floor, limit=limit)
        self.sections["RECENT TRANSCRIPT"] = "\n".join(lines)


def _trim_memory(draft: _Draft) -> bool:
    if isinstance(draft.history, str) or len(draft.history) <= 2:
        return False
    draft.sections["MEMORY"] = "\n".join(render_memory(list(draft.history)[:2]))
    return True


def _trim_transcript(draft: _Draft) -> bool:
    draft.set_transcript(4)
    return True


def _drop_house_style(draft: _Draft) -> bool:
    if not draft.house_style:
        return False
    draft.sections["HOUSE RULES"] = "\n".join(render_house_rules(draft.rules, ()))
    return True


def _drop_memory(draft: _Draft) -> bool:
    if isinstance(draft.history, str) or not draft.history:
        return False
    draft.sections["MEMORY"] = _TRIMMED_NOTE
    return True


def _last_transcript_line(draft: _Draft) -> bool:
    draft.set_transcript(1)
    return True


_HOUSE_RULES_CUT_NOTE = "\n(house rules truncated to fit the context window)"


def _truncate_house_rules(draft: _Draft) -> bool:
    """Cut the tail of the operator's rules by what the prompt is over,
    counting the note that says so and one token of rounding."""
    excess_tokens = draft.tokens() - draft.budget + 1
    cut = math.ceil(excess_tokens * token_calibration.chars_per_token) + len(_HOUSE_RULES_CUT_NOTE)
    rules = draft.rules.strip()
    allowed = max(_MIN_HOUSE_RULES_CHARS, len(rules) - cut)
    if allowed >= len(rules):
        return False
    draft.sections["HOUSE RULES"] = rules[:allowed].rstrip() + _HOUSE_RULES_CUT_NOTE
    return True


# What is given up first when the prompt is too long: retrieved memory and
# transcript (advisory, and the transcript's newest lines are kept longest),
# then learned style, and the operator's house rules last. TIMING, WHO IS
# SPEAKING, PLAN CURSOR, ON AIR, VISION and RECENT ACTIONS are never trimmed.
_TRIM_STEPS = (
    ("memory", _trim_memory),
    ("transcript", _trim_transcript),
    ("house_style", _drop_house_style),
    ("memory_dropped", _drop_memory),
    ("transcript_last_line", _last_transcript_line),
    ("house_rules", _truncate_house_rules),
)


def build_director_prompt(
    snapshot: dict,
    plan_elements: Sequence[Any] = (),
    *,
    context_lines: Iterable[Any] = (),
    history: Sequence[dict] | str = (),
    house_rules: Optional[str] = None,
    house_style: Sequence[str] = (),
    now: Optional[datetime] = None,
    token_budget: Optional[int] = None,
    transcript_floor: Optional[float] = None,
) -> PromptBuild:
    now = now or datetime.now(timezone.utc)
    floor = transcript_confidence_floor() if transcript_floor is None else transcript_floor
    rules = load_house_rules() if house_rules is None else house_rules
    budget = prompt_token_budget() if token_budget is None else token_budget
    context_lines = list(context_lines)

    transcript_lines, dropped = render_transcript(snapshot, context_lines, now, floor=floor)
    sections = {
        "TIMING": "\n".join(render_timing(snapshot, now)),
        "WHO IS SPEAKING": "\n".join(render_speaking(snapshot, now)),
        "PLAN CURSOR": "\n".join(render_plan_cursor(snapshot, plan_elements)),
        "ON AIR": "\n".join(render_on_air(snapshot)),
        "VISION": "\n".join(render_vision(snapshot)),
        "RECENT TRANSCRIPT": "\n".join(transcript_lines),
        "RECENT ACTIONS + PREVIOUS DECISION": "\n".join(render_recent_actions(snapshot)),
        "HOUSE RULES": "\n".join(render_house_rules(rules, house_style)),
        "MEMORY": "\n".join(render_memory(history)),
    }
    draft = _Draft(snapshot, context_lines, now, floor, rules, history, house_style, sections, budget, dropped)
    trimmed: list[str] = []
    for name, step in _TRIM_STEPS:
        if draft.tokens() <= budget:
            break
        if step(draft):
            trimmed.append(name)

    text = _assemble(sections)
    estimate = estimate_tokens(text)
    fits = estimate <= budget
    return PromptBuild(text=text, sections=sections, token_estimate=estimate, budget=budget,
                       trimmed=trimmed, dropped_transcript_lines=draft.dropped, fits=fits)
