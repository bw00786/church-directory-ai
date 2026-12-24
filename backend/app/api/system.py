"""Whole-system status for the operator: the read-only pre-service check and
the record of which components failed and recovered, and when.

Every route here is a read. They sit behind the API key (unlike
``/health/``) because the pre-service check may name LAN addresses.
"""

from __future__ import annotations

from fastapi import APIRouter, Query, Request

from app.security.auth import ROLE_VIEWER

router = APIRouter(prefix="/system", tags=["System"])


@router.get("/preflight")
async def system_preflight(
    request: Request,
    deep: bool = Query(False, description="also run one short inference on the director's model"),
):
    """Check everything a service depends on. Moves, cuts, starts and changes nothing."""
    from app.diagnostics.system_preflight import run_shared

    # Where reads are allowed without a key, a caller with no key may read
    # the check but may not put the model to work.
    keyless = getattr(request.state, "role", None) == ROLE_VIEWER
    return await run_shared(deep=deep and not keyless)


@router.get("/health/events")
async def health_events(limit: int = Query(50, ge=1, le=200)):
    """Component failures and recoveries seen since the backend started,
    newest last, with what each component is doing now."""
    from app.health.transitions import health_watch

    return {**health_watch.status(), "events": health_watch.history(limit)}
