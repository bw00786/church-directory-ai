"""EasyWorship slide-control service."""

import asyncio
import time
from typing import Awaitable, Callable, Optional

from app.config import settings
from app.events.bus import event_bus
from app.logging_config import get_logger

from .driver import EasyWorshipDriver, build_driver
from .slide_verification import SLIDE_CHANGE_ACTIONS, slide_verifier

logger = get_logger(__name__)

# Actions supported by the service and the underlying driver.
ACTIONS = ("next_slide", "prev_slide", "next_item", "prev_item", "clear", "logo", "black", "live")


# What became of a command. Only the first two count as done.
OUTCOME_CONFIRMED = "confirmed"  # EasyWorship reported the expected position
OUTCOME_SENT = "sent"  # sent; this driver or setting does not read it back
OUTCOME_NOT_SENT = "not_sent"  # nothing left this app: safe to send again
OUTCOME_UNCERTAIN = "uncertain"  # sent, in whole or part, and not confirmed
OUTCOME_SUPPRESSED = "suppressed"  # refused: a repeat of an unresolved move
OUTCOME_FAILED = "failed"  # the driver failed and cannot say what was sent
_DONE = frozenset({OUTCOME_CONFIRMED, OUTCOME_SENT})

# Moves relative to where EasyWorship is now. Repeating one that did take
# effect overshoots; the absolute jumps (an item, a slide number) cannot.
RELATIVE_ACTIONS = frozenset({"next_slide", "prev_slide", "next_item", "prev_item"})

_NOT_CONNECTED = "EasyWorship is not connected; nothing was sent"
# How long to wait, right after pairing, for EasyWorship's first position report.
_SETTLE_SECONDS = 0.25
_SEND_DETAIL = {
    "not_sent": (OUTCOME_NOT_SENT, _NOT_CONNECTED),
    "uncertain": (OUTCOME_UNCERTAIN, "the link failed while sending; EasyWorship may have acted"),
}


def _identity(state) -> tuple:
    """What is on the live output; changes whenever EasyWorship moves, even if pres_no/slide_no stay 0."""
    return (state.pres_rowid, state.slide_rowid, state.imagehash)


class EasyWorshipService:
    """Controls EasyWorship slide advancement for the director and operators.

    With the remote-protocol driver every navigation command is confirmed
    against the position EasyWorship reports back (``pres_no``/``slide_no``);
    with keystroke drivers the service falls back to best-effort counting.
    """

    def __init__(self, driver: Optional[EasyWorshipDriver] = None):
        self._driver = driver or build_driver()
        self._connected = False
        self._last_action: Optional[str] = None
        self._last_confirmed: Optional[bool] = None
        # The last command, whatever became of it: action, outcome, detail, at.
        self._last_result: Optional[dict] = None
        # A relative move that was sent and not confirmed: (action, monotonic
        # time, the status count then). While it stands, the same move is not
        # sent again; see _is_unresolved_repeat.
        self._unresolved: Optional[tuple[str, float, int]] = None
        self._unconfirmed_announced = False
        # Best-effort item tracking for drivers without read-back: only
        # reflects actions *this service* has issued (index into the service
        # plan's easyworship_item order). See select_item().
        self._current_item_index = 0
        self._current_item_label: Optional[str] = None
        self._last_command_at = float("-inf")
        # Fire-and-forget verification tasks: hold strong references so the
        # event loop cannot garbage-collect them mid-flight.
        self._tasks: set[asyncio.Task] = set()
        if self._driver.supports_confirmation:
            self._driver.on_state = self._on_remote_state  # type: ignore[attr-defined]

    async def start(self) -> None:
        self._connected = await self._driver.connect()
        logger.info(
            "EasyWorship service started",
            connected=self._connected,
            driver=type(self._driver).__name__,
        )

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def stop(self) -> None:
        disconnect = getattr(self._driver, "disconnect", None)
        if disconnect is not None:
            await disconnect()

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def confirms_actions(self) -> bool:
        return self._driver.supports_confirmation and settings.easyworship_confirm_actions

    @property
    def remote_host(self) -> Optional[str]:
        """The EasyWorship PC's address when the driver knows it (configured or mDNS-discovered)."""
        return getattr(self._driver, "host", None)

    # -- remote-protocol state ------------------------------------------------
    def _remote_state(self):
        return getattr(self._driver, "state", None)

    def live_slide_number(self) -> Optional[int]:
        """1-based slide number EasyWorship reports for the live item, if known."""
        state = self._remote_state()
        return state.slide_no if state is not None and state.slide_no else None

    @property
    def live_state(self):
        """EasyWorship's reported live state (remote-protocol driver only), else None."""
        return self._remote_state()

    def commanded_within(self, seconds: float) -> bool:
        """Did this app send EasyWorship a navigation command in the last ``seconds``?"""
        return time.monotonic() - self._last_command_at <= seconds

    def item_label_for(self, pres_no: Optional[int]) -> Optional[str]:
        """Service-plan label of the EasyWorship schedule item ``pres_no`` (1-based)."""
        if not pres_no:
            return None
        index = pres_no - 1 - settings.easyworship_schedule_offset
        labels = self._item_labels()
        return labels[index] if 0 <= index < len(labels) else None

    def _on_remote_state(self, state) -> None:
        self._connected = state.paired
        payload = state.as_dict()
        # Service-plan label of the live schedule item, so subscribers (the
        # context sync, the operator UI) need not repeat the pres_no lookup.
        try:
            payload["item_label"] = self.item_label_for(getattr(state, "pres_no", None))
        except Exception:
            payload["item_label"] = None
        event_bus.publish({"event": "EASYWORSHIP_STATE", "payload": payload})

    async def _confirm(self, predicate: Callable, description: str) -> bool:
        """Wait for EasyWorship to report the expected position.

        Ends early when the link drops: a position cannot arrive on a closed
        connection, and the cleared state must not be read as a change.
        """
        if not self.confirms_actions:
            return True
        await self._driver.wait_for(  # type: ignore[attr-defined]
            lambda s: not s.paired or predicate(s), settings.easyworship_confirm_timeout_seconds
        )
        state = self._remote_state()
        ok = bool(state is not None and state.paired and predicate(state))
        self._last_confirmed = ok
        self._unconfirmed_announced = not ok
        if not ok:
            logger.warning(
                "EasyWorship did not confirm action",
                expected=description,
                link_lost=not getattr(state, "paired", False),
                pres_no=getattr(state, "pres_no", None),
                slide_no=getattr(state, "slide_no", None),
            )
            event_bus.publish(
                {
                    "event": "EASYWORSHIP_UNCONFIRMED",
                    "payload": {"expected": description, "state": state.as_dict() if state else None},
                }
            )
        return ok

    # -- command outcomes -----------------------------------------------------
    async def _ready(self) -> bool:
        """Is there a link to send on now?

        A driver that reads state back keeps its own link up, so a command is
        never held while one is made: it would go out late, after the operator
        had moved on. The keystroke drivers have no such loop and connect here.
        """
        if self._connected:
            await self._settle()
            return self._connected
        if self._driver.supports_confirmation:
            ensure = getattr(self._driver, "ensure_supervised", None)
            if ensure is not None:
                ensure()
            return False
        self._connected = await self._driver.connect()
        return self._connected

    async def _settle(self) -> None:
        """Right after pairing EasyWorship reports where it is. Wait briefly
        for that report, so it is not taken for the answer to the command
        about to be sent."""
        state = self._remote_state()
        if state is not None and state.updated_at is None and self._driver.supports_confirmation:
            await self._driver.wait_for(  # type: ignore[attr-defined]
                lambda s: s.updated_at is not None or not s.paired, _SETTLE_SECONDS
            )

    async def _run(self, command: Awaitable[bool]) -> tuple[str, str]:
        """Send through the driver; say what became of it."""
        if await command:
            return OUTCOME_SENT, ""
        sent = getattr(self._driver, "last_send", None)
        return _SEND_DETAIL.get(sent, (OUTCOME_FAILED, "the EasyWorship driver reported a failure"))

    async def _confirmed(self, sent: tuple[str, str], predicate: Callable, description: str) -> tuple[str, str]:
        """Turn "sent" into "confirmed" or "uncertain" by reading back."""
        if sent[0] != OUTCOME_SENT or not self.confirms_actions:
            return sent
        if await self._confirm(predicate, description):
            return OUTCOME_CONFIRMED, ""
        state = self._remote_state()
        if state is None or not state.paired:
            return OUTCOME_UNCERTAIN, "the connection was lost before EasyWorship confirmed"
        return OUTCOME_UNCERTAIN, "EasyWorship did not confirm the change; check the screen"

    def _is_unresolved_repeat(self, name: str) -> bool:
        """Would sending ``name`` repeat a relative move whose fate is unknown?

        If the first one did take effect, a second overshoots. The hold ends
        when EasyWorship reports its position again or after
        ``easyworship_repeat_guard_seconds``; absolute jumps are never held.
        """
        if self._unresolved is None or name not in RELATIVE_ACTIONS:
            return False
        action, at, status_count = self._unresolved
        state = self._remote_state()
        heard_since = state is not None and state.paired and state.status_count > status_count
        expired = time.monotonic() - at >= settings.easyworship_repeat_guard_seconds
        if heard_since or expired:
            self._unresolved = None
            return False
        return action == name

    def _finish(self, action: str, outcome: str, detail: str = "") -> bool:
        """Record what became of a command; True when it is done."""
        self._last_result = {"action": action, "outcome": outcome, "detail": detail, "at": time.time()}
        done = outcome in _DONE
        if done:
            self._unresolved = None
        elif outcome in (OUTCOME_UNCERTAIN, OUTCOME_FAILED) and action in RELATIVE_ACTIONS:
            state = self._remote_state()
            self._unresolved = (action, time.monotonic(), getattr(state, "status_count", 0))
        announced, self._unconfirmed_announced = self._unconfirmed_announced, False
        if not done:
            logger.warning("EasyWorship command not done", action=action, outcome=outcome, detail=detail)
        if not done and not announced:
            # EASYWORSHIP_UNCONFIRMED has already told the operator otherwise.
            event_bus.publish(
                {
                    "event": "EASYWORSHIP_COMMAND_FAILED",
                    "payload": {"action": action, "outcome": outcome, "detail": detail},
                }
            )
        return done

    def last_result(self) -> Optional[dict]:
        """The last command and what became of it (``outcome`` is one of the
        ``OUTCOME_*`` values), or None before any."""
        return dict(self._last_result) if self._last_result else None

    # -- schedule navigation --------------------------------------------------
    def _item_labels(self) -> list[str]:
        from app.domain.service_context import service_context

        return [el.easyworship_item for el in service_context.plan.elements if el.easyworship_item]

    async def select_item(self, label: str) -> bool:
        """Go live on the schedule item matching ``label`` in the service plan's
        EasyWorship order.

        Remote protocol: absolute ``gotoSchedule N`` + presentation start,
        confirmed against the reported ``pres_no``. Keystroke drivers: walk
        next_item/prev_item from the tracked index (best-effort; only accurate
        if all navigation goes through this service).
        """
        labels = self._item_labels()
        if label not in labels:
            logger.warning("Unknown EasyWorship item label", label=label)
            return self._finish("select_item", OUTCOME_NOT_SENT, "unknown item label")
        target_index = labels.index(label)
        if not self._driver.supports_confirmation:
            return await self._walk_to_item(target_index, label)
        if not await self._ready():
            return self._finish("select_item", OUTCOME_NOT_SENT, _NOT_CONNECTED)

        self._last_command_at = time.monotonic()
        number = target_index + 1 + settings.easyworship_schedule_offset
        before = self._remote_state()
        before_id = _identity(before) if before else None
        sent = await self._run(self._driver.goto_schedule(number))  # type: ignore[attr-defined]
        # With unreported positions a changed live slide is the only evidence; it can't tell "already live" from "failed".
        result = await self._confirmed(
            sent,
            lambda s, n=number, b=before_id: s.pres_no == n or (not s.pres_no and _identity(s) != b),
            f"pres_no == {number} ({label})",
        )
        ok = self._finish("select_item", *result)
        if ok:
            self._last_action = "select_item"
            self._current_item_index = target_index
            self._current_item_label = label
            if settings.slide_verify_enabled:
                self._spawn(slide_verifier.verify_after_action("next_item"))
        return ok

    async def _walk_to_item(self, target_index: int, label: str) -> bool:
        """Keystroke drivers: step item by item from the tracked index."""
        self._last_command_at = time.monotonic()
        delta = target_index - self._current_item_index
        step_action = "next_item" if delta > 0 else "prev_item"
        ok = True
        for _ in range(abs(delta)):
            ok = await self.action(step_action) and ok
        self._current_item_index = target_index
        self._current_item_label = label
        return ok

    async def action(self, name: str) -> bool:
        """Perform a named action (see ``ACTIONS``).

        True only when the action is done. ``last_result()`` says what became
        of it otherwise: ``not_sent`` is safe to send again, ``uncertain`` is
        not, because EasyWorship may have acted on it.
        """
        if name not in ACTIONS:
            logger.warning("Unknown EasyWorship action", action=name)
            return self._finish(name, OUTCOME_NOT_SENT, "unknown action")
        if not await self._ready():
            return self._finish(name, OUTCOME_NOT_SENT, _NOT_CONNECTED)
        if self._is_unresolved_repeat(name):
            return self._finish(
                name,
                OUTCOME_SUPPRESSED,
                f"the last {name} was not confirmed; not sent again until EasyWorship "
                "reports its position. Check the screen.",
            )

        self._last_command_at = time.monotonic()
        before = self._remote_state()
        snapshot = (before.pres_no, before.slide_no, before.status_count, _identity(before)) if before else None

        result = await self._run(self._driver.send_action(name))
        if snapshot is not None and name in SLIDE_CHANGE_ACTIONS:
            result = await self._confirmed(
                result, self._navigation_predicate(name, snapshot), f"{name} from {snapshot[:2]}"
            )
        ok = self._finish(name, *result)
        if ok:
            self._note_done(name)
        return ok

    def _note_done(self, name: str) -> None:
        self._last_action = name
        if name == "next_item":
            self._current_item_index += 1
        elif name == "prev_item":
            self._current_item_index = max(0, self._current_item_index - 1)
        if name in SLIDE_CHANGE_ACTIONS and settings.slide_verify_enabled:
            self._spawn(slide_verifier.verify_after_action(name))

    @staticmethod
    def _navigation_predicate(name: str, snapshot: tuple) -> Callable:
        pres_no, slide_no, count, identity = snapshot
        if not pres_no and not slide_no:
            return lambda s: s.status_count > count and _identity(s) != identity
        step = -1 if name.startswith("prev") else 1
        if name in ("next_slide", "prev_slide") and slide_no is not None:
            # Past the last slide EasyWorship may roll into the next item.
            return lambda s: s.slide_no == slide_no + step or _moved_item(s.pres_no, pres_no, step)
        if name in ("next_item", "prev_item") and pres_no is not None:
            return lambda s: s.pres_no == pres_no + step
        # Position unknown before the command: accept any fresh status.
        return lambda s: s.status_count > count

    async def next_slide(self) -> bool:
        return await self.action("next_slide")

    async def next_slide_in_item(self) -> bool:
        """Advance one slide without leaving the live schedule item.

        Past the last slide EasyWorship rolls into the next item, which would
        make the cue engine's own next_item skip one. When the remote protocol
        reports that happened, step back and report failure. Keystroke drivers
        can't see the position, so this is a plain next_slide for them.
        """
        before = self._remote_state()
        pres_before = before.pres_no if before is not None else None
        ok = await self.action("next_slide")
        after = self._remote_state()
        if ok and pres_before and after is not None and after.pres_no and after.pres_no != pres_before:
            logger.warning(
                "next_slide rolled into the next schedule item; stepping back",
                pres_before=pres_before,
                pres_after=after.pres_no,
            )
            await self.action("prev_slide")
            event_bus.publish(
                {"event": "EASYWORSHIP_END_OF_ITEM", "payload": {"pres_no": pres_before}}
            )
            return False
        return ok

    async def previous_slide(self) -> bool:
        return await self.action("prev_slide")

    async def next_item(self) -> bool:
        return await self.action("next_item")

    async def previous_item(self) -> bool:
        return await self.action("prev_item")

    async def clear(self) -> bool:
        return await self.action("clear")

    async def go_live(self) -> bool:
        return await self.action("live")

    async def goto_slide(self, number: int) -> bool:
        """Jump to slide ``number`` (1-based) in the live item (remote protocol only)."""
        if not self._driver.supports_confirmation:
            return self._finish("goto_slide", OUTCOME_NOT_SENT, "this driver cannot jump to a slide")
        if not await self._ready():
            return self._finish("goto_slide", OUTCOME_NOT_SENT, _NOT_CONNECTED)
        before = self._remote_state()
        before_id = _identity(before) if before else None
        self._last_command_at = time.monotonic()
        sent = await self._run(self._driver.goto_slide(number))  # type: ignore[attr-defined]
        result = await self._confirmed(
            sent,
            lambda s, n=number, b=before_id: s.slide_no == n or (not s.slide_no and _identity(s) != b),
            f"slide_no == {number}",
        )
        ok = self._finish("goto_slide", *result)
        if ok:
            self._last_action = "goto_slide"
            if settings.slide_verify_enabled:
                self._spawn(slide_verifier.verify_after_action("next_slide"))
        return ok

    def status(self) -> dict:
        state = self._remote_state()
        current_index = self._current_item_index
        if state is not None and state.pres_no is not None:
            current_index = state.pres_no - 1 - settings.easyworship_schedule_offset
        return {
            "connected": self._connected,
            "driver": type(self._driver).__name__,
            "confirms_actions": self.confirms_actions,
            "last_action": self._last_action,
            "last_confirmed": self._last_confirmed,
            "last_result": self.last_result(),
            # Address, discovery, service and pairing, each on its own
            # (remote protocol only). Holds LAN addresses: not for /health.
            "connection": self._connection_info(),
            "current_item_index": current_index,
            "current_item_label": self._current_item_label,
            "remote_state": state.as_dict() if state is not None else None,
            "slide_verification": slide_verifier.snapshot(),
        }


    def _connection_info(self) -> Optional[dict]:
        info = getattr(self._driver, "connection_info", None)
        return info() if callable(info) else None


def outcome_word(ok: bool, service) -> str:
    """``ok``, or what became of the slide command that was not done:
    ``not sent`` (safe to repeat), ``uncertain`` / ``suppressed`` / ``failed``
    (look at the screen first). ``service`` is the EasyWorship service, or a
    stand-in without outcomes, for which every failure is ``failed``."""
    if ok:
        return "ok"
    last = getattr(service, "last_result", None)
    outcome = ((last() if callable(last) else None) or {}).get("outcome")
    if not isinstance(outcome, str) or outcome in _DONE:
        # e.g. the move was confirmed and then undone (rolled into the next item)
        return "failed"
    return outcome.replace("_", " ")


def _moved_item(now: Optional[int], before: Optional[int], step: int) -> bool:
    """Did the live item move in the direction of ``step``?"""
    if now is None or before is None:
        return False
    return now > before if step > 0 else now < before


# Module-level singleton
easyworship_service = EasyWorshipService()

