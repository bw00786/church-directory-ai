"""Operator-approved ATEM fixes run by the assistant's pending actions.

Every function here runs only after the operator confirms a ``request_*``
assistant tool (see ``app.agents.assistant_tools.execute_pending``). Only
fixes the SDK can actually perform are offered. Power-cycling the ATEM,
changing its network settings and entering a stream key remain manual.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from app.logging_config import get_logger

logger = get_logger(__name__)


async def reconnect_atem(atem: Any, rescan_address: bool = False) -> dict:
    """Drop and re-open the bridge's SDK session; optionally rediscover the ATEM IP.

    Program/preview and any stream in progress are unaffected: only the
    control connection is re-established.
    """
    from app.atem.resolver import atem_resolver

    target = None
    if rescan_address:
        target = await atem_resolver.resolve(force=True)
    await atem.disconnect()
    connected = await atem.connect(target)
    result = {
        "ok": bool(connected),
        "connected": bool(connected),
        "atem_ip": getattr(atem, "_last_ip", None) or target,
        "rescanned": rescan_address,
    }
    if not connected:
        result["error"] = getattr(atem, "last_connect_error", None) or "reconnect failed"
    logger.info("ATEM reconnect", **{k: v for k, v in result.items() if k != "error"})
    return result


async def restart_stream(
    atem: Any, idle_timeout: float = 15.0, poll_seconds: float = 0.5, settle_seconds: float = 2.0
) -> dict:
    """Stop the stream, wait for the ATEM to report idle, then start it again.

    Clears a stuck RTMP session. Viewers see a short gap. Stops intentionally,
    so no STREAM_FAILURE is raised.
    """
    started_at = time.monotonic()
    if not await atem.stop_stream():
        return {"ok": False, "error": "The ATEM refused to stop the stream."}

    idle = False
    deadline = time.monotonic() + idle_timeout
    while time.monotonic() < deadline:
        try:
            telemetry = await atem.get_stream_telemetry()
            if telemetry.get("state") == "idle" and not telemetry.get("is_streaming"):
                idle = True
                break
        except Exception:  # noqa: BLE001 - old bridge: fall back to the status flag
            state = await atem.get_state()
            if not state.streaming:
                idle = True
                break
        await asyncio.sleep(poll_seconds)
    if not idle:
        return {"ok": False, "error": f"The stream did not stop within {idle_timeout:.0f}s; not restarting."}

    await asyncio.sleep(settle_seconds)
    started = await atem.start_stream()
    result = {
        "ok": bool(started),
        "restarted": bool(started),
        "seconds_off_air": round(time.monotonic() - started_at, 1),
    }
    if not started:
        result["error"] = "The stream stopped but did not start again. Start it from ATEM Software Control."
    logger.info("Stream restart", **result)
    return result
