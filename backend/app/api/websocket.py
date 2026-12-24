"""WebSocket endpoints for real-time updates."""

import asyncio

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.cameras.service import camera_service
from app.config import settings
from app.events.bus import event_bus
from app.logging_config import get_logger

logger = get_logger(__name__)

router = APIRouter(tags=["WebSocket"])


@router.websocket("/ws/vision")
async def websocket_vision(websocket: WebSocket):
    """WebSocket endpoint for vision event updates."""
    await websocket.accept()
    queue = await event_bus.subscribe()
    try:
        while True:
            message = await queue.get()
            await websocket.send_json(message)
    except WebSocketDisconnect:
        pass
    finally:
        await event_bus.unsubscribe(queue)


@router.websocket("/ws/director")
async def websocket_director(websocket: WebSocket):
    """Stream service-director cue changes and action events."""
    from app.director.engine import service_director

    await websocket.accept()
    # Send the current state immediately so late subscribers are in sync.
    await websocket.send_json({"type": "director", "data": service_director.status().model_dump()})
    queue = await event_bus.subscribe()
    try:
        while True:
            message = await queue.get()
            if isinstance(message, dict) and message.get("type", "").startswith("director"):
                await websocket.send_json(message)
    except WebSocketDisconnect:
        pass
    finally:
        await event_bus.unsubscribe(queue)


def _clamp_dir(value) -> int:
    """Coerce a direction to -1, 0, or 1."""
    try:
        value = int(value)
    except (TypeError, ValueError):
        return 0
    return max(-1, min(1, value))


# After the dead-man stop fails, it is tried again this many times (one hold
# window apart) before the socket stops insisting.
_DEADMAN_STOP_RETRIES = 3
# Pause between stop attempts once the socket has closed.
_CLOSE_STOP_PAUSE_SECONDS = 0.5


class _JoystickSession:
    """One joystick socket: its messages and its dead-man switch.

    ``armed`` is true whenever the camera might be moving: after a drive, and
    after any drive or stop that was not confirmed (the command may have
    reached the camera although its acknowledgement was lost). A stop is safe
    to repeat, so that doubt is settled by stopping.
    """

    def __init__(self, websocket: WebSocket, camera_id: int):
        self.websocket = websocket
        self.camera_id = camera_id
        self.armed = False
        self._stop_retries = 0

    async def handle(self, message: dict) -> None:
        action = message.get("action")
        handler = self._HANDLERS.get(action)
        if handler is None:
            await self.websocket.send_json({"ok": False, "error": f"unknown action: {action}"})
            return
        await handler(self, message)

    async def deadman_stop(self) -> None:
        """No keepalive within the window while moving: stop the camera."""
        stopped = await camera_service.stop_camera(self.camera_id)
        self._stop_retries = 0 if stopped else self._stop_retries + 1
        self.armed = not stopped and self._stop_retries <= _DEADMAN_STOP_RETRIES
        await self.websocket.send_json({"type": "timeout_stop", "ok": stopped})

    async def close(self) -> None:
        """The socket is gone, so nothing more will arrive to stop the camera:
        keep asking until a stop is confirmed or the retries run out."""
        if not self.armed:
            return
        for attempt in range(_DEADMAN_STOP_RETRIES + 1):
            if attempt:
                await asyncio.sleep(_CLOSE_STOP_PAUSE_SECONDS)
            if await self._stop_quietly():
                self.armed = False
                return
        logger.warning(
            "Joystick closed and the camera did not confirm a stop; check the camera",
            camera_id=self.camera_id,
        )

    async def _stop_quietly(self) -> bool:
        try:
            return bool(await camera_service.stop_camera(self.camera_id))
        except Exception as e:
            logger.debug("Stop on joystick close failed", camera_id=self.camera_id, error=type(e).__name__)
            return False

    async def _drive(self, message: dict) -> None:
        pan = _clamp_dir(message.get("pan", 0))
        tilt = _clamp_dir(message.get("tilt", 0))
        zoom = _clamp_dir(message.get("zoom", 0))
        ok = await camera_service.drive_camera(
            self.camera_id,
            pan_dir=pan,
            tilt_dir=tilt,
            zoom_dir=zoom,
            pan_speed=int(message.get("pan_speed", 12)),
            tilt_speed=int(message.get("tilt_speed", 12)),
            zoom_speed=int(message.get("zoom_speed", 4)),
        )
        wanted = pan != 0 or tilt != 0 or zoom != 0
        self.armed = wanted or not ok
        self._stop_retries = 0
        await self.websocket.send_json({"ok": ok, "action": "drive", "moving": ok and wanted})

    async def _keepalive(self, message: dict) -> None:
        await self.websocket.send_json({"ok": True, "action": "keepalive", "moving": self.armed})

    async def _stop(self, message: dict) -> None:
        ok = await camera_service.stop_camera(self.camera_id)
        self.armed = not ok
        self._stop_retries = 0
        await self.websocket.send_json({"ok": ok, "action": "stop"})

    async def _preset(self, message: dict) -> None:
        ok = await camera_service.move_to_preset(self.camera_id, int(message.get("preset_id", 0)))
        await self.websocket.send_json({"ok": ok, "action": "preset"})

    async def _move(self, message: dict) -> None:
        ok = await camera_service.move_camera(
            self.camera_id,
            pan=message.get("pan"),
            tilt=message.get("tilt"),
            zoom=message.get("zoom"),
        )
        await self.websocket.send_json({"ok": ok, "action": "move"})

    _HANDLERS = {
        "drive": _drive,
        "keepalive": _keepalive,
        "ping": _keepalive,
        "stop": _stop,
        "preset": _preset,
        "move": _move,
    }


@router.websocket("/ws/cameras/{camera_id}/joystick")
async def websocket_joystick(websocket: WebSocket, camera_id: int):
    """Press-and-hold PTZ joystick control.

    Continuous VISCA/CGI moves persist until an explicit stop, so this endpoint
    enforces a dead-man switch: while the camera is moving, a new message (a
    ``drive`` or ``keepalive``) must arrive within ``camera_joystick_hold_timeout``
    seconds or the camera is stopped automatically. The camera is also stopped
    when the socket closes. The switch stays armed after a drive or stop that
    the camera did not confirm.

    Client -> server messages (JSON):
        {"action": "drive", "pan": -1|0|1, "tilt": -1|0|1, "zoom": -1|0|1,
         "pan_speed": 1-24, "tilt_speed": 1-20, "zoom_speed": 0-7}
        {"action": "keepalive"}
        {"action": "stop"}
        {"action": "preset", "preset_id": 1}
        {"action": "move", "pan": <deg>, "tilt": <deg>, "zoom": <pct>}
    """
    await websocket.accept()
    hold_timeout = settings.camera_joystick_hold_timeout
    session = _JoystickSession(websocket, camera_id)

    try:
        while True:
            try:
                message = await asyncio.wait_for(
                    websocket.receive_json(), timeout=hold_timeout if session.armed else None
                )
            except asyncio.TimeoutError:
                await session.deadman_stop()
                continue
            await session.handle(message)
    except WebSocketDisconnect:
        pass
    except Exception as e:
        logger.error("Joystick websocket error", camera_id=camera_id, error=type(e).__name__)
    finally:
        await session.close()
