"""EasyWorship 7.3+ native Remote Control protocol driver.

EasyWorship exposes the same TCP control channel used by its own Stream Deck
plug-in, the EasyWorship Remote mobile app and the Bitfocus Companion module.
It is enabled in EasyWorship under Edit > Options > Advanced > "Enable Remote
Control" and advertised over mDNS as ``_ezwremote._tcp``.

Wire format (reverse-engineered, see companion-module-softouch-easyworship):

* TCP, one JSON object per line, ``\\r\\n`` delimited, latin-1 encoded.
* Pairing: ``{"action":"connect","uid":<uuid>,"device_name":..,"device_type":8,
  "requestrev":"0"}`` -> EasyWorship answers ``paired`` or ``notPaired`` (the
  operator approves the first pairing via the Remote toolbar button; the same
  ``uid`` auto-pairs afterwards).
* Every inbound message carries ``requestrev``; the latest value is echoed in
  each outbound command. A ``heartbeat`` is sent periodically because
  EasyWorship is silent while idle.
* Navigation commands: ``nextSlide``, ``prevSlide``, ``gotoSlide N``,
  ``nextSchedule``, ``prevSchedule``, ``gotoSchedule N``,
  ``gotoStartPresentation``, ``gotoStartSlide``, ``nextBuild``, ``prevBuild``,
  ``Play``, ``Pause``, ``Toggle``.
* Overlays (logo/black/clear) are set by sending a full ``status`` payload.
* EasyWorship pushes ``status`` messages with the live position (``pres_no``,
  ``slide_no``, row ids, revisions) -- the read-back that keystroke injection
  never had, and what lets the service confirm each commanded change.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import socket
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Optional, Union

from app.config import settings
from app.logging_config import get_logger
from app.services.timing import age, jittered, remaining

from .driver import EasyWorshipDriver

logger = get_logger(__name__)

MDNS_SERVICE_TYPE = "_ezwremote._tcp.local."
DEVICE_TYPE = 8  # what the Companion module identifies itself as
MAX_LINE_BYTES = 1024 * 1024

# Reconnect cadence: fast for the first few minutes (someone is probably
# watching), then slow down but never stop.
_FAST_BACKOFF = (1.0, 1.5, 2.3, 3.4, 5.0)
_FAST_PHASE_SECONDS = 180.0
_SLOW_RETRY_SECONDS = 30.0
# Each wait is stretched by up to this fraction so retries do not fall into step.
_RETRY_JITTER = 0.2
# A pairing request can raise a prompt on the EasyWorship machine, so the wait
# between requests doubles up to this ceiling.
_PAIR_RETRY_MAX_SECONDS = 120.0
# Once one server has answered, how long to keep listening for others.
_DISCOVERY_SETTLE_SECONDS = 0.75

# What became of the last command handed to the socket.
SEND_OK = "sent"
SEND_NOT_SENT = "not_sent"  # nothing left this app
SEND_UNCERTAIN = "uncertain"  # some or all of it may have reached EasyWorship

# Where the address in use came from.
SOURCE_PINNED = "pinned"  # EASYWORSHIP_REMOTE_HOST and _PORT, as written
SOURCE_PINNED_HOST = "pinned_host"  # the pinned host; the port from its own advertisement
SOURCE_MDNS = "mdns"  # found by discovery

# What the last mDNS lookup came to.
DISCOVERY_NOT_RUN = "not_run"
DISCOVERY_OFF = "off"
DISCOVERY_FOUND = "found"
DISCOVERY_NONE = "none"  # nothing advertised
DISCOVERY_NO_MATCH = "no_match"  # servers advertised, none of them the one configured
DISCOVERY_AMBIGUOUS = "ambiguous"  # several fit: none chosen

PAIRED = "paired"
PAIR_NOT_CONNECTED = "not_connected"
PAIR_REQUESTED = "awaiting_answer"  # request sent; EasyWorship has not answered
PAIR_NOT_PAIRED = "not_paired"  # EasyWorship answered: not approved (yet, or denied)

_DISCOVERY_ERRORS = {
    DISCOVERY_OFF: "no address configured and discovery is off",
    DISCOVERY_NONE: "no EasyWorship remote server is advertised on the network",
    DISCOVERY_NO_MATCH: "the configured EasyWorship server is not among those advertised",
    DISCOVERY_AMBIGUOUS: "several EasyWorship servers are advertised; none chosen",
}

# Service action name -> protocol action(s).
_SIMPLE_ACTIONS = {
    "next_slide": ("nextSlide",),
    "prev_slide": ("prevSlide",),
    # Selecting a schedule item does not send it live on its own; chain the
    # presentation-start jump exactly like the official Stream Deck presets do.
    "next_item": ("nextSchedule", "gotoStartPresentation"),
    "prev_item": ("prevSchedule", "gotoStartPresentation"),
    "live": ("gotoStartPresentation",),
    "next_build": ("nextBuild",),
    "prev_build": ("prevBuild",),
    "play": ("Play",),
    "pause": ("Pause",),
    "toggle_play": ("Toggle",),
}
_OVERLAY_ACTIONS = ("logo", "black", "clear")


@dataclass
class EWState:
    """Last known EasyWorship state as reported over the protocol."""

    connected: bool = False
    paired: bool = False
    logo: bool = False
    black: bool = False
    clear: bool = False
    pres_no: Optional[int] = None
    slide_no: Optional[int] = None
    pres_rowid: Optional[int] = None
    slide_rowid: Optional[int] = None
    rectype: Optional[int] = None
    schedulerev: Optional[str] = None
    liverev: Optional[str] = None
    imagehash: Optional[str] = None
    permissions: Optional[int] = None
    requestrev: str = "0"
    updated_at: Optional[float] = None
    status_count: int = 0  # increments on every inbound status message

    def as_dict(self) -> dict:
        return asdict(self)

    def forget_position(self) -> None:
        """What is live is not known while the link is down."""
        self.pres_no = self.slide_no = self.pres_rowid = self.slide_rowid = None
        self.imagehash = self.liverev = None
        self.updated_at = None


@dataclass(frozen=True)
class EWServer:
    """An EasyWorship remote server as advertised over mDNS."""

    host: str
    port: int
    name: str
    hostname: str = ""
    addresses: tuple[str, ...] = ()  # every address advertised; ``host`` is the first


def _fold(text: Optional[str]) -> str:
    return (text or "").strip().lower()


def _short_hostname(text: Optional[str]) -> str:
    """``WORSHIP-PC.local.`` -> ``worship-pc``."""
    name = _fold(text).rstrip(".")
    return name[: -len(".local")] if name.endswith(".local") else name


def _same_host(wanted: str, server: EWServer) -> bool:
    """Is ``server`` the machine the operator pinned (by address or by host
    name)? The advertised service name does not count: any device can
    advertise any name."""
    if _fold(wanted) in {_fold(address) for address in (server.host, *server.addresses)}:
        return True
    return bool(server.hostname) and _short_hostname(wanted) == _short_hostname(server.hostname)


def _load_or_create_uid() -> str:
    """Stable pairing identity: configured value, else a UUID persisted to disk
    so EasyWorship keeps recognising us across restarts."""
    if settings.easyworship_remote_uid:
        return settings.easyworship_remote_uid
    path = Path(settings.easyworship_remote_uid_file)
    try:
        if path.exists():
            existing = path.read_text(encoding="utf-8").strip()
            if existing:
                return existing
        new_uid = str(uuid.uuid4())
        path.write_text(new_uid, encoding="utf-8")
        return new_uid
    except OSError as e:
        logger.warning("Could not persist EasyWorship pairing uid", path=str(path), error=str(e))
        return str(uuid.uuid4())


class _Advertised:
    """The servers an mDNS browse turns up, resolved to addresses."""

    def __init__(self, zeroconf, service_info, added) -> None:  # noqa: ANN001
        self._zeroconf = zeroconf
        self._service_info = service_info  # AsyncServiceInfo, or a stand-in
        self._added = added  # ServiceStateChange.Added
        self.found: dict[str, EWServer] = {}
        self.first = asyncio.Event()
        self._lookups: set[asyncio.Task] = set()

    def on_change(self, zeroconf, service_type, name, state_change) -> None:  # noqa: ANN001
        if state_change is self._added:
            task = asyncio.ensure_future(self._resolve(name))
            self._lookups.add(task)
            task.add_done_callback(self._lookups.discard)

    async def _resolve(self, name: str) -> None:
        info = self._service_info(MDNS_SERVICE_TYPE, name)
        if not await info.async_request(self._zeroconf, 3000):
            return
        addresses = info.parsed_addresses()
        if not addresses or not info.port:
            return
        display = name.replace("." + MDNS_SERVICE_TYPE, "")
        self.found[name] = EWServer(
            addresses[0], int(info.port), display, info.server or "", tuple(addresses)
        )
        self.first.set()

    def servers(self) -> list[EWServer]:
        return sorted(self.found.values(), key=lambda server: (server.name, server.host))

    def cancel(self) -> None:
        for task in list(self._lookups):
            task.cancel()


async def discover_servers(
    timeout: float, settle: float = _DISCOVERY_SETTLE_SECONDS
) -> list[EWServer]:
    """Every EasyWorship remote server advertised over mDNS, by name.

    Waits up to ``timeout`` for the first, then ``settle`` longer for any
    others, so that two servers on one network are seen as two. Read-only.
    Requires the optional ``zeroconf`` package; without it the list is empty.
    """
    try:
        from zeroconf import IPVersion, ServiceStateChange
        from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo, AsyncZeroconf
    except ImportError:
        logger.debug("zeroconf not installed; EasyWorship mDNS discovery unavailable")
        return []

    aiozc = AsyncZeroconf(ip_version=IPVersion.V4Only)
    seen = _Advertised(aiozc.zeroconf, AsyncServiceInfo, ServiceStateChange.Added)
    browser = AsyncServiceBrowser(aiozc.zeroconf, MDNS_SERVICE_TYPE, handlers=[seen.on_change])
    try:
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(seen.first.wait(), timeout)
        if seen.found:
            await asyncio.sleep(min(settle, timeout))
        return seen.servers()
    finally:
        seen.cancel()
        await browser.async_cancel()
        await aiozc.async_close()


async def discover_easyworship(
    timeout: float, server_name: Optional[str] = None
) -> Optional[tuple[str, int, str]]:
    """Find an EasyWorship remote server via mDNS. Returns (host, port, name)
    or None. With ``server_name`` only that server counts; without it, the
    first by name. For the setup wizard: the driver itself uses
    :func:`discover_servers` and refuses to choose among several."""
    servers = await discover_servers(timeout)
    if server_name:
        servers = [server for server in servers if _fold(server.name) == _fold(server_name)]
    if not servers:
        return None
    return servers[0].host, servers[0].port, servers[0].name


class RemoteProtocolDriver(EasyWorshipDriver):
    """Controls EasyWorship over its native remote-control TCP protocol.

    Beyond the ``EasyWorshipDriver`` contract it exposes the live ``state``,
    absolute jumps (``goto_schedule`` / ``goto_slide``) and ``wait_for`` so the
    service can confirm that a command actually took effect.
    """

    def __init__(
        self,
        host: Optional[str] = None,
        port: Optional[int] = None,
        *,
        device_name: Optional[str] = None,
        uid: Optional[str] = None,
        server_name: Optional[str] = None,
        heartbeat_seconds: float = 30.0,
        connect_timeout: float = 5.0,
        pair_timeout: float = 5.0,
        pair_retry_seconds: float = 10.0,
        pair_retry_max_seconds: float = _PAIR_RETRY_MAX_SECONDS,
        discovery_seconds: Optional[float] = None,
        backoff: tuple[float, ...] = _FAST_BACKOFF,
        slow_retry_seconds: float = _SLOW_RETRY_SECONDS,
    ):
        # What the operator pinned. Discovery never replaces it with a
        # different machine; see _resolve_address.
        self._pinned_host: Optional[str] = host or settings.easyworship_remote_host or None
        self._pinned_port: Optional[int] = port or settings.easyworship_remote_port or None
        # The address in use: the pinned one, or what discovery supplied.
        self.host: Optional[str] = self._pinned_host
        self.port: Optional[int] = self._pinned_port
        self.endpoint_source: Optional[str] = (
            SOURCE_PINNED if self._pinned_host and self._pinned_port else None
        )
        self.server_name = server_name or settings.easyworship_remote_server_name
        self.device_name = (device_name or settings.easyworship_remote_device_name)[:64]
        self._uid = uid
        self._heartbeat_seconds = heartbeat_seconds
        self._connect_timeout = connect_timeout
        self._pair_timeout = pair_timeout
        self._pair_retry_seconds = pair_retry_seconds
        self._pair_retry_max_seconds = max(pair_retry_max_seconds, pair_retry_seconds)
        # Pacing of pairing requests. It outlives a connection: a server that
        # hangs up on an unpaired client must not be asked afresh each time.
        self._pair_wait = pair_retry_seconds
        self._pair_asked_at: Optional[float] = None
        self._discovery_seconds = (
            settings.easyworship_remote_discovery_seconds
            if discovery_seconds is None
            else discovery_seconds
        )
        self._backoff = backoff
        self._slow_retry_seconds = slow_retry_seconds

        self.state = EWState()
        self.on_state: Optional[Callable[[EWState], None]] = None

        self._reader: Optional[asyncio.StreamReader] = None
        self._writer: Optional[asyncio.StreamWriter] = None
        self._reader_task: Optional[asyncio.Task] = None
        self._heartbeat_task: Optional[asyncio.Task] = None
        self._supervisor_task: Optional[asyncio.Task] = None
        self._state_event: asyncio.Event = asyncio.Event()
        self._paired_event: asyncio.Event = asyncio.Event()
        self._closing = False
        self._retry_started_at: Optional[float] = None
        self._retry_attempts = 0
        self.reconnect_count = 0
        self._next_retry_at: Optional[float] = None
        # Sanitized: a category and an exception type, never an address.
        self.last_error: Optional[str] = None
        self.last_send: str = SEND_NOT_SENT
        self.pair_requests = 0
        self._pair_refused = False
        self._pinned_failed = False
        self._discovery = DISCOVERY_NOT_RUN
        self._discovered_at: Optional[float] = None
        self._servers_seen: list[EWServer] = []
        # mDNS name of the server in use, and of the one last paired with.
        self._server_in_use: Optional[str] = None
        self._paired_server: Optional[str] = None
        # Things already warned about in this outage; cleared on pairing.
        self._warned: set[str] = set()

    # -- identity / addressing -----------------------------------------------
    @property
    def uid(self) -> str:
        if self._uid is None:
            self._uid = _load_or_create_uid()
        return self._uid

    async def _resolve_address(self) -> bool:
        """Settle ``host``/``port`` for the next attempt.

        A pinned host is never replaced. Discovery supplies only what was
        left unpinned, and, once a pinned port has stopped answering, the port
        that the pinned machine itself now advertises.
        """
        if self._pinned_host and self._pinned_port:
            return await self._resolve_pinned()
        if self.endpoint_source and self.host and self.port:
            return True  # found earlier and not yet contradicted
        server = await self._discover()
        if server is None:
            return False
        self._use(server, SOURCE_PINNED_HOST if self._pinned_host else SOURCE_MDNS)
        return True

    async def _resolve_pinned(self) -> bool:
        self.host, self.port = self._pinned_host, self._pinned_port
        self.endpoint_source, self._server_in_use = SOURCE_PINNED, None
        if not self._pinned_failed:
            return True
        # EasyWorship announces its port, and the port can change when it
        # restarts. Only the pinned machine's own advertisement is believed.
        here = await self._discover()
        if here is not None and here.port != self._pinned_port:
            self._warn_once(
                "port",
                "The pinned EasyWorship port is not answering; using the port the pinned "
                "host advertises now. Update EASYWORSHIP_REMOTE_PORT.",
                server=here.name,
            )
            self._use(here, SOURCE_PINNED_HOST)
        elif here is None and self._named_elsewhere():
            self._warn_once(
                "elsewhere",
                "A server with the configured name is advertised at another address. The "
                "pinned address is kept; update EASYWORSHIP_REMOTE_HOST if EasyWorship moved.",
            )
        return True

    def _named_elsewhere(self) -> bool:
        """Is a server with the configured name advertised somewhere other
        than the pinned host? Reported, never followed: a name proves nothing."""
        if not (self.server_name and self._pinned_host):
            return False
        return any(
            _fold(server.name) == _fold(self.server_name)
            and not _same_host(self._pinned_host, server)
            for server in self._servers_seen
        )

    def _use(self, server: EWServer, source: str) -> None:
        if source != SOURCE_PINNED_HOST:
            self.host = server.host
        self.port = server.port
        self.endpoint_source = source
        self._server_in_use = server.name
        logger.info(
            "EasyWorship server chosen",
            server=server.name,
            host=self.host,
            port=self.port,
            source=source,
        )

    async def _discover(self) -> Optional[EWServer]:
        if self._discovery_seconds <= 0:
            self._discovery = DISCOVERY_OFF
            return None
        self._servers_seen = await discover_servers(self._discovery_seconds)
        self._discovered_at = time.monotonic()
        chosen, self._discovery = self._select(self._servers_seen)
        if chosen is None:
            self._warn_once(
                f"discovery:{self._discovery}",
                "EasyWorship remote server not resolved via mDNS",
                result=self._discovery,
                advertised=len(self._servers_seen),
            )
        return chosen

    def _select(self, servers: list[EWServer]) -> tuple[Optional[EWServer], str]:
        if not servers:
            return None, DISCOVERY_NONE
        wanted = [server for server in servers if self._is_wanted(server)]
        if not wanted:
            return None, DISCOVERY_NO_MATCH
        if len(wanted) > 1:
            # Several fit. The one paired with last time is the same service;
            # failing that, commands are not sent to a guess.
            wanted = [server for server in wanted if server.name == self._paired_server]
            if len(wanted) != 1:
                return None, DISCOVERY_AMBIGUOUS
        return wanted[0], DISCOVERY_FOUND

    def _is_wanted(self, server: EWServer) -> bool:
        if self.server_name and _fold(server.name) != _fold(self.server_name):
            return False
        return not self._pinned_host or _same_host(self._pinned_host, server)

    def _warn_once(self, key: str, message: str, **fields) -> None:
        """One warning per outage for each kind of trouble; debug after that."""
        log = logger.debug if key in self._warned else logger.warning
        self._warned.add(key)
        log(message, **fields)

    # -- lifecycle -----------------------------------------------------------
    async def connect(self) -> bool:
        """Connect and pair once; on failure a background supervisor keeps
        retrying forever. Idempotent while the supervisor is running."""
        self._closing = False
        if self._supervisor_task is None or self._supervisor_task.done():
            self._supervisor_task = asyncio.create_task(self._supervise())
        try:
            await asyncio.wait_for(self._paired_event.wait(), self._connect_timeout + self._pair_timeout)
        except asyncio.TimeoutError:
            pass
        return self.state.paired

    async def disconnect(self) -> None:
        self._closing = True
        for task in (self._supervisor_task, self._heartbeat_task, self._reader_task):
            if task is not None and task is not asyncio.current_task():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        self._supervisor_task = self._heartbeat_task = self._reader_task = None
        await self._close_socket()

    async def is_connected(self) -> bool:
        return self.state.paired

    async def _close_socket(self) -> None:
        writer, self._writer, self._reader = self._writer, None, None
        if writer is not None:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
        was_paired = self.state.paired
        self.state.connected = False
        self.state.paired = False
        self.state.forget_position()
        self._pair_refused = False
        self._paired_event.clear()
        if was_paired:
            self.reconnect_count += 1
        self._notify()

    async def _supervise(self) -> None:
        """Connect, pair, and stay connected; reconnect with backoff on loss."""
        while not self._closing:
            if await self._open_once():
                await self._run_session()
                if self._closing:
                    return
                self._warn_once("lost", "EasyWorship remote connection lost; reconnecting")
            delay = self._next_delay()
            self._next_retry_at = time.monotonic() + delay
            await asyncio.sleep(delay)

    async def _run_session(self) -> None:
        """Stay with the open socket until its reader ends, then tidy up."""
        if self._reader_task is not None:
            with contextlib.suppress(Exception):
                await self._reader_task
        if self._heartbeat_task is not None:
            self._heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._heartbeat_task
            self._heartbeat_task = None
        await self._close_socket()

    def _next_delay(self) -> float:
        """The wait before the next attempt. It grows until a session has
        *paired*: a socket that opens and is dropped unpaired must not be
        retried at full speed, each try raising a prompt in EasyWorship."""
        now = time.monotonic()
        if self._retry_started_at is None:
            self._retry_started_at = now
        idx = min(self._retry_attempts, len(self._backoff) - 1)
        self._retry_attempts += 1
        slow = now - self._retry_started_at > _FAST_PHASE_SECONDS
        delay = self._slow_retry_seconds if slow else self._backoff[idx]
        return jittered(delay, _RETRY_JITTER)

    async def _open_once(self) -> bool:
        try:
            if not await self._resolve_address():
                self.last_error = _DISCOVERY_ERRORS.get(self._discovery, "no address to connect to")
                return False
            self._reader, self._writer = await asyncio.wait_for(
                # EasyWorship status lines carry full schedules; the default 64 KiB
                # StreamReader limit would raise LimitOverrunError and drop the link.
                asyncio.open_connection(self.host, self.port, limit=MAX_LINE_BYTES),
                self._connect_timeout,
            )
        except Exception as e:
            self._connect_failed(e)
            return False

        self._pinned_failed = self._pinned_failed and self.endpoint_source != SOURCE_PINNED
        self.last_error = None
        _enable_keepalive(self._writer)
        self.state.connected = True
        self._notify()
        self._reader_task = asyncio.create_task(self._read_loop())
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())
        await self._request_pairing_if_due()
        try:
            await asyncio.wait_for(self._paired_event.wait(), self._pair_timeout)
        except asyncio.TimeoutError:
            # Still TCP-connected: leave the reader running so a later
            # approval on the EasyWorship machine can pair us.
            self.last_error = "not paired: approve this device with the Remote button in EasyWorship"
            self._warn_once(
                "unpaired",
                "EasyWorship remote connected but not paired yet -- approve the pairing "
                "request via the Remote button in EasyWorship",
                device_name=self.device_name,
            )
        return True

    def _connect_failed(self, error: Exception) -> None:
        # The exception text can carry the address; its type is enough.
        self.last_error = f"connect failed: {type(error).__name__}"
        self._warn_once(
            "connect",
            "EasyWorship remote connect failed",
            host=self.host,
            port=self.port,
            source=self.endpoint_source,
            error=type(error).__name__,
        )
        self._reader = self._writer = None
        if self._pinned_host and self._pinned_port:
            # Pinned in full: it stays, whichever port was just tried.
            self._pinned_failed = True
            self.host, self.port = self._pinned_host, self._pinned_port
            self.endpoint_source, self._server_in_use = SOURCE_PINNED, None
            return
        # A DHCP lease change moves the PC (and the announced port): what
        # discovery supplied is dropped and looked up again next time. What
        # the operator pinned stays.
        self.host, self.port = self._pinned_host, self._pinned_port
        self.endpoint_source = self._server_in_use = None

    # -- transport -------------------------------------------------------------
    async def _write(self, payload: dict) -> str:
        """Hand one message to the socket; say what became of it."""
        if self._writer is None:
            return SEND_NOT_SENT
        try:
            self._writer.write((json.dumps(payload) + "\r\n").encode("latin-1", errors="replace"))
            await self._writer.drain()
        except Exception as e:
            # Some of it may be on the wire: this is not "nothing happened".
            logger.warning("EasyWorship remote send failed", error=type(e).__name__)
            return SEND_UNCERTAIN
        return SEND_OK

    async def _send(self, payload: dict) -> bool:
        return await self._write(payload) == SEND_OK

    async def _send_command(self, action: str) -> bool:
        return await self._send({"action": action, "requestrev": self.state.requestrev})

    async def _deliver(self, *messages: Union[str, dict]) -> bool:
        """Send a command's messages in order and record what became of the
        command in ``last_send``. Nothing is sent, and nothing is queued for
        later, unless the session is paired now."""
        if not self.state.paired:
            self.last_send = SEND_NOT_SENT
            return False
        for index, message in enumerate(messages):
            if isinstance(message, str):
                message = {"action": message, "requestrev": self.state.requestrev}
            outcome = await self._write(message)
            if outcome != SEND_OK:
                # Once any part has gone, EasyWorship may have acted on it.
                self.last_send = SEND_UNCERTAIN if index else outcome
                return False
        self.last_send = SEND_OK
        return True

    async def _request_pairing_if_due(self) -> bool:
        """Ask to pair, unless it was asked too recently. Each request can
        raise a prompt on the EasyWorship machine, so the wait between them
        doubles, across reconnects, until a request is granted."""
        now = time.monotonic()
        if self._pair_asked_at is not None:
            if now - self._pair_asked_at < self._pair_wait:
                return False
            self._pair_wait = min(self._pair_wait * 2, self._pair_retry_max_seconds)
        self._pair_asked_at = now
        return await self._send_pair_request()

    async def _send_pair_request(self) -> bool:
        self.pair_requests += 1
        return await self._send(
            {
                "action": "connect",
                "uid": self.uid,
                "device_name": self.device_name,
                "device_type": DEVICE_TYPE,
                "requestrev": "0",
            }
        )

    async def _heartbeat_loop(self) -> None:
        last_heartbeat = time.monotonic()
        tick = min(1.0, self._pair_retry_seconds, self._heartbeat_seconds)
        while True:
            await asyncio.sleep(tick)
            if self._writer is None:
                return
            now = time.monotonic()
            if not self.state.paired:
                await self._request_pairing_if_due()
            elif now - last_heartbeat >= self._heartbeat_seconds:
                last_heartbeat = now
                await self._send_command("heartbeat")

    async def _read_loop(self) -> None:
        assert self._reader is not None
        reader = self._reader
        try:
            while True:
                try:
                    raw = await reader.readuntil(b"\r\n")
                except asyncio.LimitOverrunError:
                    logger.error("EasyWorship remote sent an oversized line; dropping connection")
                    return
                except asyncio.IncompleteReadError:
                    return
                message = _decode_line(raw)
                if message is not None:
                    await self._handle_message(message)
        except (ConnectionError, OSError) as e:
            logger.warning("EasyWorship remote read error", error=type(e).__name__)

    async def _handle_message(self, message: dict) -> None:
        action = message.get("action")
        if not isinstance(action, str):
            return
        rev = message.get("requestrev")
        if isinstance(rev, (str, int)):
            self.state.requestrev = str(rev)

        if action == "notPaired":
            self._on_not_paired()
            return  # never heartbeat an unpaired session (EW rejects it)
        if action == "paired":
            self._on_paired()
        elif action == "status":
            self._apply_status(message)
            self._notify()
        elif action != "heartbeat":
            logger.debug("Unknown EasyWorship remote action", action=action)

        await self._send_command("heartbeat")

    def _on_not_paired(self) -> None:
        if self.state.paired:
            logger.warning("EasyWorship revoked pairing")
        self.state.paired = False
        self._pair_refused = True
        self.last_error = "not paired: approve this device with the Remote button in EasyWorship"
        self._paired_event.clear()
        self._notify()

    def _on_paired(self) -> None:
        if not self.state.paired:
            logger.info("Paired with EasyWorship", host=self.host, port=self.port)
        self.state.paired = True
        self._pair_refused = False
        self._pair_wait = self._pair_retry_seconds
        self._pair_asked_at = None
        self._paired_server = self._server_in_use
        self.last_error = None
        # The outage is over: retry pacing and its warnings start afresh.
        self._retry_attempts = 0
        self._retry_started_at = None
        self._next_retry_at = None
        self._warned.clear()
        self._paired_event.set()
        self._notify()

    def _apply_status(self, m: dict) -> None:
        s = self.state
        s.logo = m.get("logo") is True
        s.black = m.get("black") is True
        s.clear = m.get("clear") is True
        for key in ("pres_no", "slide_no", "pres_rowid", "slide_rowid", "rectype", "permissions"):
            number = _whole_number(m.get(key))
            if number is not None:
                setattr(s, key, number)
        for key in ("schedulerev", "liverev", "imagehash"):
            value = m.get(key)
            if isinstance(value, (str, int)):
                setattr(s, key, str(value))
        s.updated_at = time.time()
        s.status_count += 1

    def _notify(self) -> None:
        event, self._state_event = self._state_event, asyncio.Event()
        event.set()
        if self.on_state is not None:
            try:
                self.on_state(self.state)
            except Exception:
                logger.exception("EasyWorship on_state callback failed")

    # -- state confirmation ----------------------------------------------------
    async def wait_for(self, predicate: Callable[[EWState], bool], timeout: float) -> bool:
        """Wait until ``predicate(state)`` holds or ``timeout`` elapses."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            if predicate(self.state):
                return True
            remaining = deadline - loop.time()
            if remaining <= 0:
                return False
            event = self._state_event
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(event.wait(), remaining)

    @property
    def supports_confirmation(self) -> bool:
        return True

    # -- diagnostics -----------------------------------------------------------
    def pairing_state(self) -> str:
        if self.state.paired:
            return PAIRED
        if not self.state.connected:
            return PAIR_NOT_CONNECTED
        return PAIR_NOT_PAIRED if self._pair_refused else PAIR_REQUESTED

    def stage(self) -> str:
        """How far the connection got: ``paired``, ``not_paired`` (the service
        answers; this device is not approved), ``service_unreachable`` (an
        address is known; nothing accepts the connection), ``ambiguous``,
        ``not_found``, or ``connecting``."""
        if self.state.paired:
            return PAIRED
        if self.state.connected:
            return PAIR_NOT_PAIRED
        if self.host and self.port:
            return "service_unreachable" if self.last_error else "connecting"
        if self._discovery == DISCOVERY_AMBIGUOUS:
            return DISCOVERY_AMBIGUOUS
        return "connecting" if self._discovery == DISCOVERY_NOT_RUN else "not_found"

    def connection_info(self) -> dict:
        """Address, discovery, service and pairing, each on its own.

        Holds LAN addresses and host names: for the authenticated API only,
        never for the public readiness rows.
        """
        now = time.monotonic()
        return {
            "stage": self.stage(),
            "host": self.host,
            "port": self.port,
            "endpoint_source": self.endpoint_source,
            "pinned_host": self._pinned_host,
            "pinned_port": self._pinned_port,
            # A server with the configured name is advertised at another
            # address than the pinned one. It is not followed.
            "named_server_elsewhere": not self.state.connected and self._named_elsewhere(),
            "wanted_server_name": self.server_name,
            "server_name": self._server_in_use,
            "discovery": {
                "enabled": self._discovery_seconds > 0,
                "result": self._discovery,
                "age_seconds": age(now, self._discovered_at),
                "servers": [asdict(server) for server in self._servers_seen],
            },
            "service_answering": self.state.connected,
            "pairing": self.pairing_state(),
            "pair_requests": self.pair_requests,
            "last_error": self.last_error,
            "reconnect_count": self.reconnect_count,
            "retry_attempts": self._retry_attempts,
            "next_retry_in": None if self.state.connected else remaining(now, self._next_retry_at),
        }

    def ensure_supervised(self) -> None:
        """Make sure the reconnect loop is running, without waiting for it."""
        self._closing = False
        if self._supervisor_task is None or self._supervisor_task.done():
            self._supervisor_task = asyncio.create_task(self._supervise())

    # -- commands --------------------------------------------------------------
    async def send_action(self, action: str) -> bool:
        if action in _OVERLAY_ACTIONS:
            return await self._toggle_overlay(action)
        steps = _SIMPLE_ACTIONS.get(action)
        if not steps:
            logger.warning("No EasyWorship remote mapping for action", action=action)
            self.last_send = SEND_NOT_SENT
            return False
        if not self.state.paired:
            # No pairing request from here: a command is not a reason to
            # prompt the operator at the EasyWorship machine again.
            logger.warning("EasyWorship remote not paired; action dropped", action=action)
        return await self._deliver(*steps)

    async def goto_schedule(self, number: int) -> bool:
        """Select schedule item ``number`` (1-based) and send its first slide live."""
        if number < 1:
            self.last_send = SEND_NOT_SENT
            return False
        return await self._deliver(f"gotoSchedule {number}", "gotoStartPresentation")

    async def goto_slide(self, number: int) -> bool:
        if number < 1:
            self.last_send = SEND_NOT_SENT
            return False
        return await self._deliver(f"gotoSlide {number}")

    async def set_overlays(
        self,
        *,
        logo: Optional[bool] = None,
        black: Optional[bool] = None,
        clear: Optional[bool] = None,
    ) -> bool:
        """Set overlay flags explicitly. Logo and black are mutually exclusive in
        EasyWorship; the full current status must be echoed back."""
        s = self.state
        new_logo, new_black, new_clear = s.logo, s.black, s.clear
        if logo is not None:
            new_logo = logo
            if logo:
                new_black = False
        if black is not None:
            new_black = black
            if black:
                new_logo = False
        if clear is not None:
            new_clear = clear
        payload = {
            "action": "status",
            "logo": new_logo,
            "black": new_black,
            "clear": new_clear,
            "rectype": s.rectype,
            "pres_rowid": s.pres_rowid,
            "slide_rowid": s.slide_rowid,
            "pres_no": s.pres_no,
            "slide_no": s.slide_no,
            "schedulerev": s.schedulerev,
            "liverev": s.liverev,
            "imagehash": s.imagehash,
            "permissions": s.permissions,
            "requestrev": s.requestrev,
        }
        return await self._deliver(payload)

    async def _toggle_overlay(self, which: str) -> bool:
        current = getattr(self.state, which)
        return await self.set_overlays(**{which: not current})


def _enable_keepalive(writer: Optional[asyncio.StreamWriter]) -> None:
    """Have the OS notice a dead peer. EasyWorship is silent while idle, so
    without this a link that died quietly looks open, and a command written
    to it could be delivered when the path comes back."""
    sock = writer.get_extra_info("socket") if writer is not None else None
    if sock is None:
        return
    with contextlib.suppress(OSError, AttributeError, ValueError):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        if hasattr(socket, "SIO_KEEPALIVE_VALS"):  # Windows: on, idle ms, interval ms
            sock.ioctl(socket.SIO_KEEPALIVE_VALS, (1, 10_000, 3_000))
            return
        idle = getattr(socket, "TCP_KEEPIDLE", None) or getattr(socket, "TCP_KEEPALIVE", None)
        if idle is not None:
            sock.setsockopt(socket.IPPROTO_TCP, idle, 10)
        if hasattr(socket, "TCP_KEEPINTVL"):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 3)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)


def _whole_number(value: object) -> Optional[int]:
    """A status field as an integer, or None when it is not a number. JSON
    allows ``Infinity`` and ``NaN``; a position is neither."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) else None
    if isinstance(value, str) and value.lstrip("-").isdigit():
        return int(value)
    return None


def _decode_line(raw: bytes) -> Optional[dict]:
    """One protocol line as a message, or None if it is not one."""
    line = raw.decode("latin-1").strip()
    if not line:
        return None
    try:
        message = json.loads(line)
    except json.JSONDecodeError:
        logger.warning("EasyWorship remote sent non-JSON line", line=line[:120])
        return None
    return message if isinstance(message, dict) else None
