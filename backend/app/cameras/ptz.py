"""PTZ camera driver abstraction."""

import asyncio
import time
from abc import ABC, abstractmethod
from typing import Optional

from app.cameras.http_auth import DEFAULT_AUTH_SCHEME, build_http_auth
from app.cameras.visca import ViscaOutcome, ViscaOverIPClient
from app.logging_config import get_logger

logger = get_logger(__name__)


class PTZDriver(ABC):
    """Abstract base class for PTZ camera drivers."""
    
    @abstractmethod
    async def connect(self, host: str, port: int = 80, username: str | None = None, password: str | None = None) -> bool:
        """Connect to camera.

        Args:
            host: camera host or IP
            port: camera port (typically 80)
            username: optional auth username
            password: optional auth password
        """
        pass
    
    @abstractmethod
    async def disconnect(self) -> bool:
        """Disconnect from camera."""
        pass
    
    @abstractmethod
    async def is_connected(self) -> bool:
        """Check if camera is connected."""
        pass
    
    @abstractmethod
    async def get_status(self) -> dict:
        """Get camera status."""
        pass
    
    @abstractmethod
    async def pan(self, angle: float) -> bool:
        """Pan camera."""
        pass
    
    @abstractmethod
    async def tilt(self, angle: float) -> bool:
        """Tilt camera."""
        pass
    
    @abstractmethod
    async def zoom(self, level: float) -> bool:
        """Zoom camera."""
        pass
    
    @abstractmethod
    async def move_to_preset(self, preset_id: int) -> bool:
        """Move to preset position."""
        pass
    
    @abstractmethod
    async def save_preset(self, preset_id: int) -> bool:
        """Save current position as preset."""
        pass


class ONVIFDriver(PTZDriver):
    """ONVIF-based PTZ driver."""
    
    def __init__(self):
        self._camera = None
        self._ptz_service = None
        self._media_service = None
        self._profile_token = None

    async def connect(self, host: str, port: int = 80, username: str | None = None, password: str | None = None) -> bool:
        """Connect to ONVIF camera using `onvif`/`onvif_zeep`.

        This method tries to create the ONVIF client and obtain a PTZ profile.
        If the `onvif` package is not installed, it raises a RuntimeError with
        an actionable message.
        """
        try:
            from onvif import ONVIFCamera
        except Exception as e:
            raise RuntimeError("ONVIF support not installed. Install `onvif_zeep` package.") from e

        try:
            user = username or ""
            pwd = password or ""
            cam = ONVIFCamera(host, port, user, pwd)
            # create services
            self._ptz_service = cam.create_ptz_service()
            self._media_service = cam.create_media_service()
            profiles = self._media_service.GetProfiles()
            if not profiles:
                return False
            self._profile_token = profiles[0].token
            self._camera = cam
            return True
        except Exception:
            return False

    async def disconnect(self) -> bool:
        """Disconnect from ONVIF camera.

        ONVIFCamera objects do not require an explicit close in most libs,
        but we clear local references to help GC.
        """
        try:
            self._camera = None
            self._ptz_service = None
            self._media_service = None
            self._profile_token = None
            return True
        except Exception:
            return False

    async def is_connected(self) -> bool:
        """Check ONVIF connection."""
        return self._camera is not None

    async def get_status(self) -> dict:
        """Get ONVIF camera status."""
        try:
            if not self._ptz_service or not self._profile_token:
                return {"connected": False}
            req = self._ptz_service.create_type('GetStatus')
            req.ProfileToken = self._profile_token
            status = self._ptz_service.GetStatus(req)
            return {"connected": True, "position": status.Position}
        except Exception:
            return {"connected": False}

    async def pan(self, angle: float) -> bool:
        """Pan ONVIF camera."""
        try:
            # ONVIF typically uses relative or continuous moves; we'll try RelativeMove
            req = self._ptz_service.create_type('RelativeMove')
            req.ProfileToken = self._profile_token
            req.Translation = {"PanTilt": {"x": angle, "y": 0.0}, "Zoom": {"x": 0.0}}
            self._ptz_service.RelativeMove(req)
            return True
        except Exception:
            return False

    async def tilt(self, angle: float) -> bool:
        """Tilt ONVIF camera."""
        try:
            req = self._ptz_service.create_type('RelativeMove')
            req.ProfileToken = self._profile_token
            req.Translation = {"PanTilt": {"x": 0.0, "y": angle}, "Zoom": {"x": 0.0}}
            self._ptz_service.RelativeMove(req)
            return True
        except Exception:
            return False

    async def zoom(self, level: float) -> bool:
        """Zoom ONVIF camera."""
        try:
            req = self._ptz_service.create_type('RelativeMove')
            req.ProfileToken = self._profile_token
            req.Translation = {"PanTilt": {"x": 0.0, "y": 0.0}, "Zoom": {"x": level}}
            self._ptz_service.RelativeMove(req)
            return True
        except Exception:
            return False

    async def move_to_preset(self, preset_id: int) -> bool:
        """Move ONVIF camera to preset."""
        try:
            req = self._ptz_service.create_type('GotoPreset')
            req.ProfileToken = self._profile_token
            req.PresetToken = str(preset_id)
            self._ptz_service.GotoPreset(req)
            return True
        except Exception:
            return False

    async def save_preset(self, preset_id: int) -> bool:
        """Save ONVIF preset."""
        try:
            req = self._ptz_service.create_type('SetPreset')
            req.ProfileToken = self._profile_token
            req.PresetName = f"preset_{preset_id}"
            req.PresetToken = str(preset_id)
            self._ptz_service.SetPreset(req)
            return True
        except Exception:
            return False


class PTZOpticsDriver(PTZDriver):
    """Driver for PTZOptics PT-series (G3) cameras.

    Uses VISCA-over-IP as the primary control path (movement, zoom, presets,
    and position inquiries) and the PTZOptics HTTP-CGI interface
    (``/cgi-bin/ptzctrl.cgi``) as a fallback when VISCA is unavailable.

    Pan/tilt values are treated as absolute degrees and zoom as an absolute
    percentage (0-100). Continuous "joystick" control is available via
    :meth:`drive`, :meth:`zoom_drive`, and :meth:`stop`.

    Rules this driver keeps:

    * Nothing that can move the camera is ever sent as a probe. Readiness
      comes from a read-only VISCA inquiry and a plain HTTP GET.
    * VISCA carries commands only once the camera has answered on it.
    * A command the camera acknowledged over VISCA is never sent again over
      HTTP-CGI. If the link drops after the ACK the result is reported as
      uncertain and left for the operator to check.
    * The HTTP login uses the configured scheme and nothing else. A rejected
      Digest login is not retried as Basic, which would put the password on
      the network in clear text.
    * An HTTP 200 from the CGI is not a position: it is recorded as sent, not
      as confirmed.
    """

    def __init__(
        self,
        *,
        visca_port: int = 1240,
        use_udp: bool = False,
        udp_framing: str = "sony",
        auth_scheme: str = DEFAULT_AUTH_SCHEME,
        cgi_timeout: float = 5.0,
    ):
        self._host: str | None = None
        self._http_port = 80
        self._visca_port = visca_port
        self._use_udp = use_udp
        self._udp_framing = udp_framing
        self._auth_scheme = auth_scheme
        self._cgi_timeout = cgi_timeout
        self._username: str | None = None
        self._password: str | None = None
        self._client = None
        self._visca: ViscaOverIPClient | None = None
        self._connected = False
        self._http_ok: bool | None = None
        self._cgi_fallbacks = 0
        self._auth_rejected = 0
        self._uncertain = 0
        self._last_command: dict | None = None

    # -- connection lifecycle -------------------------------------------------
    async def connect(
        self,
        host: str,
        port: int = 80,
        username: str | None = None,
        password: str | None = None,
        visca_port: int | None = None,
        use_udp: bool | None = None,
    ) -> bool:
        """Connect to the camera over VISCA and prepare the HTTP-CGI client.

        Both paths are checked without moving anything: a pan/tilt position
        inquiry over VISCA and a GET of the camera's web root over HTTP.
        """
        import httpx

        self._host = host
        self._http_port = port
        self._username = username
        self._password = password
        if visca_port is not None:
            self._visca_port = visca_port
        if use_udp is not None:
            self._use_udp = use_udp

        self._client = httpx.AsyncClient(
            timeout=self._cgi_timeout,
            auth=build_http_auth(username, password, self._auth_scheme),
        )
        self._visca = ViscaOverIPClient(
            host, self._visca_port, use_udp=self._use_udp, udp_framing=self._udp_framing
        )
        visca_ok = await self._verify_visca()
        if not visca_ok:
            # Keep trying in the background (bounded backoff); CGI carries the load meanwhile.
            self._visca.schedule_reconnect()

        http_ok = bool((await self._probe_http())["connected"])

        self._connected = bool(visca_ok or http_ok)
        if self._connected:
            logger.info(
                "PTZOptics connected",
                host=host,
                visca=visca_ok,
                http_cgi=http_ok,
                visca_port=self._visca_port,
            )
        else:
            logger.warning("PTZOptics connect failed", host=host)
        return self._connected

    async def _verify_visca(self) -> bool:
        """Open VISCA and ask for the position, twice at most."""
        if not await self._visca.connect():
            return False
        if await self._visca.verify():
            return True
        return self._visca.connected and await self._visca.verify()

    async def disconnect(self) -> bool:
        try:
            if self._visca is not None:
                await self._visca.close()
            if self._client is not None:
                await self._client.aclose()
        except Exception:
            pass
        finally:
            self._visca = None
            self._client = None
            self._connected = False
        return True

    async def is_connected(self) -> bool:
        return bool((await self.probe_connection())["connected"])

    async def probe_connection(self) -> dict:
        """Check the camera using a read-only VISCA inquiry or HTTP request."""
        if self._visca is not None:
            position = await self._visca.get_pan_tilt()
            if position is not None:
                self._connected = True
                return {
                    "connected": True,
                    "reachable": True,
                    "method": "visca",
                    "detail": "VISCA position inquiry succeeded",
                    "position": position,
                }
        probe = await self._probe_http()
        self._connected = bool(probe["connected"])
        return probe

    async def _probe_http(self) -> dict:
        """GET the camera's web root. Read-only; a 2xx means the CGI is there."""
        import httpx

        if self._client is None or self._host is None:
            return {
                "connected": False,
                "reachable": False,
                "method": None,
                "detail": "camera transport is not initialized",
            }
        try:
            response = await asyncio.wait_for(
                self._client.get(f"http://{self._host}:{self._http_port}/"),
                timeout=1.5,
            )
        except (httpx.HTTPError, httpx.InvalidURL, asyncio.TimeoutError) as exc:
            self._http_ok = False
            return {
                "connected": False,
                "reachable": False,
                "method": None,
                "detail": f"camera probe failed ({type(exc).__name__})",
            }

        status_code = response.status_code
        verified = 200 <= status_code < 300
        self._http_ok = verified
        if status_code == 401:
            self._note_auth_rejected()
        if verified:
            detail = f"HTTP camera endpoint responded ({status_code})"
        else:
            detail = f"HTTP endpoint reachable but not verified ({status_code})"
        return {
            "connected": verified,
            "reachable": True,
            "method": "http",
            "detail": detail,
            "http_status": status_code,
        }

    # -- HTTP-CGI helper ------------------------------------------------------
    async def _cgi(self, *parts) -> bool:
        """Issue a PTZOptics HTTP-CGI command; returns True on 2xx.

        True means the camera's web server took the request, not that the
        camera is where it was sent. A 401 is final: the login is never sent
        again under a weaker scheme.
        """
        if self._client is None or not self._host:
            return False
        query = "&".join(str(p) for p in parts)
        url = f"http://{self._host}:{self._http_port}/cgi-bin/ptzctrl.cgi?{query}"
        try:
            resp = await self._client.get(url)
        except Exception as e:
            logger.debug("PTZOptics CGI request failed", command=query, error=type(e).__name__)
            return False
        if resp.status_code == 401:
            self._note_auth_rejected()
        return resp.status_code in (200, 204)

    def _note_auth_rejected(self) -> None:
        """Count a rejected login; say so once, without the challenge or the login."""
        self._auth_rejected += 1
        if self._auth_rejected == 1:
            logger.warning(
                "PTZOptics HTTP login rejected; check the camera username, password and "
                "snapshot_auth. The scheme is not downgraded automatically.",
                host=self._host,
                scheme=self._auth_scheme,
            )

    def _visca_ready(self) -> bool:
        """True when VISCA is live; otherwise ensure the reconnect loop is running.

        Live means the camera has answered on the current transport, not just
        that a socket is open. The reconnect runs in the background with
        bounded exponential backoff, so a dropped VISCA socket never blocks or
        kills the joystick: commands fall back to HTTP-CGI until it is back.
        """
        if self._visca is None:
            return False
        if self._visca.ready:
            return True
        self._visca.schedule_reconnect()
        self._cgi_fallbacks += 1
        return False

    def _note_command(self, action: str, path: str, result: str) -> None:
        self._last_command = {
            "action": action,
            "path": path,
            "result": result,
            # Only a VISCA completion says the camera finished the move.
            "confirmed": result == ViscaOutcome.COMPLETED.value,
            "at": time.monotonic(),
        }

    def last_result(self) -> str | None:
        """Result of the most recent preset command (see :meth:`health`)."""
        return self._last_command["result"] if self._last_command else None

    # -- absolute positioning -------------------------------------------------
    async def move_absolute(
        self,
        pan_deg: Optional[float] = None,
        tilt_deg: Optional[float] = None,
        zoom_pct: Optional[float] = None,
    ) -> bool:
        """Move to an absolute pan/tilt (degrees) and/or zoom (percent).

        VISCA only: the HTTP-CGI has no absolute move. Nothing is sent unless
        every value needed is known.
        """
        ok = True
        if pan_deg is not None or tilt_deg is not None:
            ok = self._visca_ready() and await self._pan_tilt_absolute(pan_deg, tilt_deg)
        if zoom_pct is not None:
            ok = ok and self._visca_ready() and await self._visca.zoom_absolute(
                ViscaOverIPClient.zoom_pct_to_pos(zoom_pct)
            )
        return ok

    async def _pan_tilt_absolute(self, pan_deg: Optional[float], tilt_deg: Optional[float]) -> bool:
        pan_units = None if pan_deg is None else ViscaOverIPClient.pan_deg_to_units(pan_deg)
        tilt_units = None if tilt_deg is None else ViscaOverIPClient.tilt_deg_to_units(tilt_deg)
        if pan_units is None or tilt_units is None:
            # A one-axis move keeps the other axis where it is, so it has to be read first.
            current = await self._visca.get_pan_tilt()
            if current is None:
                logger.warning(
                    "Camera position could not be read; one-axis move not sent", host=self._host
                )
                return False
            pan_units = current[0] if pan_units is None else pan_units
            tilt_units = current[1] if tilt_units is None else tilt_units
        return await self._visca.pan_tilt_absolute(pan_units, tilt_units)

    async def pan(self, angle: float) -> bool:
        return await self.move_absolute(pan_deg=angle)

    async def tilt(self, angle: float) -> bool:
        return await self.move_absolute(tilt_deg=angle)

    async def zoom(self, level: float) -> bool:
        return await self.move_absolute(zoom_pct=level)

    # -- continuous ("joystick") control -------------------------------------
    async def drive(
        self, pan_dir: int, tilt_dir: int, pan_speed: int = 12, tilt_speed: int = 12
    ) -> bool:
        """Start continuous pan/tilt. Directions are -1/0/1."""
        if self._visca_ready():
            return await self._visca.pan_tilt_drive(pan_dir, tilt_dir, pan_speed, tilt_speed)
        cmd = {
            (0, 1): "up",
            (0, -1): "down",
            (-1, 0): "left",
            (1, 0): "right",
            (-1, 1): "leftup",
            (1, 1): "rightup",
            (-1, -1): "leftdown",
            (1, -1): "rightdown",
            (0, 0): "ptzstop",
        }.get((pan_dir, tilt_dir), "ptzstop")
        return await self._cgi("ptzcmd", cmd, pan_speed, tilt_speed)

    async def zoom_drive(self, direction: int, speed: int = 4) -> bool:
        """Start continuous zoom. direction: -1 wide, 0 stop, 1 tele."""
        if self._visca_ready():
            return await self._visca.zoom_drive(direction, speed)
        cmd = {1: "zoomin", -1: "zoomout", 0: "zoomstop"}.get(direction, "zoomstop")
        return await self._cgi("ptzcmd", cmd, speed)

    async def stop(self) -> bool:
        """Stop all pan/tilt and zoom motion.

        A stop is safe to repeat, so it is the one command sent on both paths:
        if VISCA does not confirm it, it goes out over HTTP-CGI as well.
        """
        if self._visca_ready():
            ok = await self._visca.pan_tilt_stop()
            ok = await self._visca.zoom_drive(0) and ok
            if ok:
                return True
            logger.warning("VISCA stop not confirmed; sending it over HTTP-CGI too", host=self._host)
        stopped = await self._cgi("ptzcmd", "ptzstop", 1, 1)
        return await self._cgi("ptzcmd", "zoomstop", 0) and stopped

    # -- presets --------------------------------------------------------------
    async def move_to_preset(self, preset_id: int) -> bool:
        """Recall a preset over VISCA, falling back to CGI ``poscall``.

        The CGI recall is only issued when VISCA was unavailable, never
        answered, or refused the command -- never after the camera
        acknowledged it, so a move in progress is not sent a second time.
        """
        return await self._preset("recall", "poscall", preset_id)

    async def save_preset(self, preset_id: int) -> bool:
        """Store the current position as a preset (same fallback rule)."""
        return await self._preset("store", "posset", preset_id)

    async def _preset(self, action: str, cgi_command: str, preset_id: int) -> bool:
        if self._visca_ready():
            send = self._visca.recall_preset if action == "recall" else self._visca.store_preset
            outcome = await send(preset_id)
            self._note_command(action, "visca", outcome.value)
            if outcome.accepted:
                return True
            if not outcome.replayable:
                self._uncertain += 1
                logger.warning(
                    "Camera accepted a preset command and then stopped answering; it is not "
                    "sent again. Check the camera position.",
                    host=self._host,
                    action=action,
                    preset=preset_id,
                )
                return False
            logger.info(
                "VISCA preset command not accepted; falling back to CGI",
                action=action,
                preset=preset_id,
                outcome=outcome.value,
            )
        sent = await self._cgi("ptzcmd", cgi_command, preset_id)
        self._note_command(action, "cgi", "sent" if sent else "failed")
        return sent

    # -- status ---------------------------------------------------------------
    async def get_status(self) -> dict:
        probe = await self.probe_connection()
        status: dict = {
            "connected": probe["connected"],
            "pan": 0.0,
            "tilt": 0.0,
            "zoom": 0.0,
            "reachability": {key: value for key, value in probe.items() if key != "position"},
        }
        position = probe.get("position")
        # 0.0 below is a placeholder, not a reading, unless this is true.
        status["position_known"] = position is not None
        if position is not None:
            status["pan"] = ViscaOverIPClient.units_to_pan_deg(position[0])
            status["tilt"] = ViscaOverIPClient.units_to_tilt_deg(position[1])
        if probe.get("method") == "visca" and self._visca_ready():
            zoom_pos = await self._visca.get_zoom()
            if zoom_pos is not None:
                status["zoom"] = ViscaOverIPClient.pos_to_zoom_pct(zoom_pos)
        status["control_path"] = probe.get("method") or "none"
        status["health"] = self.health()
        return status

    def control_mode(self) -> str:
        """Which path a command would take now: ``visca``, ``cgi`` or ``none``."""
        if self._visca is not None and self._visca.ready:
            return "visca"
        return "cgi" if self._http_ok else "none"

    def health(self) -> dict:
        """Transport health: VISCA liveness/reconnects plus the CGI fallback state."""
        last = self._last_command
        return {
            "host": self._host,
            "connected": self._connected,
            "control_mode": self.control_mode(),
            "visca": self._visca.health() if self._visca is not None else None,
            "http_cgi": {
                "port": self._http_port,
                "probe_ok": self._http_ok,
                "auth_scheme": self._auth_scheme,
                "auth_rejected": self._auth_rejected,
                # Kept for older clients: true only when Basic was configured.
                "basic_auth": self._auth_scheme == "basic",
                "fallbacks": self._cgi_fallbacks,
            },
            "uncertain_commands": self._uncertain,
            "last_command": (
                None
                if last is None
                else {
                    "action": last["action"],
                    "path": last["path"],
                    "result": last["result"],
                    "confirmed": last["confirmed"],
                    "age": round(time.monotonic() - last["at"], 1),
                }
            ),
        }


# Backwards-compatible alias for earlier imports.
PZOpticDriver = PTZOpticsDriver
