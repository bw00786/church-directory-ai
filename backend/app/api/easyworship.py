"""EasyWorship slide-control REST API."""

from fastapi import APIRouter, HTTPException

from app.easyworship.service import ACTIONS, easyworship_service
from app.logging_config import get_logger

logger = get_logger(__name__)

router = APIRouter(prefix="/easyworship", tags=["EasyWorship"])


def _not_done(what: str) -> HTTPException:
    """Why the command is not done, from the service's own record of it.

    503: nothing was sent (no connection), so it is safe to send again.
    409: held back as a repeat of a move EasyWorship has not confirmed.
    502: sent and not confirmed, or the driver failed. Look at the screen
    before repeating it.
    """
    result = easyworship_service.last_result() or {}
    outcome = result.get("outcome", "failed")
    detail = result.get("detail") or "EasyWorship command failed"
    if outcome == "suppressed":
        code = 409
    elif outcome == "not_sent" and not easyworship_service.connected:
        code = 503
    else:
        code = 502
    return HTTPException(status_code=code, detail=f"{what} {outcome.replace('_', ' ')}: {detail}")


@router.get("/status")
async def status():
    """Connection state and last action."""
    return easyworship_service.status()


@router.post("/action/{name}")
async def action(name: str):
    """Perform a named action (next_slide, prev_slide, next_item, prev_item, clear, logo, black, live)."""
    if name not in ACTIONS:
        raise HTTPException(status_code=400, detail=f"unknown action: {name}")
    ok = await easyworship_service.action(name)
    if not ok:
        raise _not_done(f"EasyWorship {name}")
    return {"ok": True, "action": name}


@router.post("/next")
async def next_slide():
    """Advance to the next slide."""
    ok = await easyworship_service.next_slide()
    if not ok:
        raise _not_done("EasyWorship next_slide")
    return {"ok": True}


@router.post("/previous")
async def previous_slide():
    """Go to the previous slide."""
    ok = await easyworship_service.previous_slide()
    if not ok:
        raise _not_done("EasyWorship prev_slide")
    return {"ok": True}


@router.post("/item/{label}")
async def select_item(label: str):
    """Go live on the service-plan item with this EasyWorship label."""
    ok = await easyworship_service.select_item(label)
    if not ok:
        raise _not_done("EasyWorship item selection")
    return {"ok": True, "item": label}


@router.post("/slide/{number}")
async def goto_slide(number: int):
    """Jump to slide `number` (1-based) in the live item. Remote protocol only."""
    if number < 1:
        raise HTTPException(status_code=400, detail="slide number must be >= 1")
    ok = await easyworship_service.goto_slide(number)
    if not ok:
        raise _not_done("EasyWorship slide jump")
    return {"ok": True, "slide": number}
