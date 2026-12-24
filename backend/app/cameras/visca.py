"""VISCA-over-IP client for PTZOptics cameras.

Implements the subset of the VISCA protocol used to drive PTZOptics PT-series
(G3) cameras over IP. Supports both a raw-VISCA TCP transport (PTZOptics
"VISCA over IP" TCP, port 1240) and the Sony-style UDP transport with an
8-byte header (sequence-numbered; port 52381 on Sony-compatible firmware).

Movement/zoom/preset commands and pan/tilt/zoom position inquiries are covered.
All access is serialized through an asyncio lock so responses stay matched to
their commands.

Hardening notes
---------------
* ``connected`` is a real liveness flag. EOF, socket errors and repeated
  ACK timeouts mark the transport disconnected; callers (``PTZOpticsDriver``)
  then fall back to HTTP-CGI immediately instead of hammering a dead socket.
* A bounded exponential-backoff reconnect task runs in the background after a
  drop; it never blocks joystick commands.
* UDP replies are matched to the request sequence number; stale or foreign
  datagrams are discarded instead of being mistaken for the current reply.
* ACK (command accepted) and completion (motion finished) have separate
  timeouts. PTZOptics sends the completion of preset / absolute moves only
  when the motion ends, so a long move must not be reported as a failure.
  A command is reported successful once it is ACKed even if completion is
  slow; the orphaned completion is discarded on the next transaction.
* An open transport is not a ready camera. A UDP socket "connects" to a
  camera that is switched off, so ``ready`` needs a valid reply on the current
  transport as well. The reconnect loop sends one read-only pan/tilt inquiry
  and only a valid answer counts as a reconnect.
* Every command reports a :class:`ViscaOutcome`. A command the camera ACKed
  is never replayed on another path: if the link drops after the ACK the
  outcome is ``uncertain`` and the caller must not send it again.
* A stop does not queue behind a long move: a command waiting for its
  completion gives the lock up as soon as a stop is waiting.
* A cancelled caller does not cut an exchange in half. The exchange runs to
  its end in its own task so that late replies cannot be taken for the answer
  to the next command.
"""

import asyncio
import time
from collections import deque
from dataclasses import dataclass
from enum import Enum
from typing import Awaitable, Callable, Deque, Optional, Tuple

from app.config import settings
from app.logging_config import get_logger
from app.services.timing import age

logger = get_logger(__name__)


class ViscaError(Exception):
    """Raised when the camera returns a VISCA error or does not respond."""


class ViscaTimeout(ViscaError):
    """Raised when the camera does not answer within the expected window."""


class ViscaNotSent(ViscaError):
    """Raised when the command never left this machine."""


class ViscaRefused(ViscaError):
    """Raised when the camera answered with a VISCA error reply."""


class ViscaAborted(ViscaError):
    """Raised when a command that was sent ended without a verdict: an error
    after the camera had accepted it, or the transport closed under it. The
    camera may have acted, so it is never sent again."""


class ViscaOutcome(str, Enum):
    """What is known about one command after its exchange ended."""

    COMPLETED = "completed"  # ACK and completion both seen
    ACCEPTED = "accepted"  # ACK seen; completion not waited for, or not seen in time
    UNCERTAIN = "uncertain"  # ACK seen, then the link dropped: may or may not have run
    REFUSED = "refused"  # the camera answered with an error
    NO_ACK = "no_ack"  # sent, never acknowledged
    NOT_SENT = "not_sent"  # never transmitted

    @property
    def accepted(self) -> bool:
        """The camera took the command and nothing says it then failed."""
        return self in (ViscaOutcome.COMPLETED, ViscaOutcome.ACCEPTED)

    @property
    def replayable(self) -> bool:
        """Safe to send again on another path: the camera never acknowledged it."""
        return self in (ViscaOutcome.REFUSED, ViscaOutcome.NO_ACK, ViscaOutcome.NOT_SENT)


# PTZOptics speed limits (VISCA).
PAN_SPEED_MAX = 0x18   # 24
TILT_SPEED_MAX = 0x14  # 20
ZOOM_SPEED_MAX = 0x07
PRESET_SPEED_MAX = 0x18  # preset recall speed, 1..24

# Zoom position range for direct zoom (wide .. tele).
ZOOM_POS_MIN = 0x0000
ZOOM_POS_MAX = 0x4000

# Approximate mechanical scaling for PT-20X-4K-G3 absolute positioning.
# VISCA position units per degree; adjust if your unit needs calibration.
PAN_UNITS_PER_DEG = 14.4
TILT_UNITS_PER_DEG = 14.4

# Defaults (settings override where present; see ``_setting``).
DEFAULT_ACK_TIMEOUT = 0.5
DEFAULT_COMPLETION_TIMEOUT = 8.0
DEFAULT_CONNECT_TIMEOUT = 2.0
DEFAULT_MAX_CONSECUTIVE_TIMEOUTS = 2
DEFAULT_RECONNECT_INITIAL = 1.0
DEFAULT_RECONNECT_MAX = 30.0

# Sony VISCA-over-IP header payload types.
_UDP_TYPE_COMMAND = b"\x01\x00"
_UDP_TYPE_INQUIRY = b"\x01\x10"
_UDP_TYPE_REPLY = b"\x01\x11"
_UDP_TYPE_CONTROL = b"\x02\x00"
_UDP_TYPE_CONTROL_REPLY = b"\x02\x01"
_UDP_HEADER_LEN = 8
_UDP_FRAMINGS = ("sony", "raw")

# A completion that never came is forgotten after this long; no move lasts longer.
_STALE_COMPLETION_TTL = 60.0
# How often a command waiting for its completion checks for a waiting stop.
_PREEMPT_POLL = 0.05
# Reply lengths (address + 0x50 + data nibbles + terminator).
_PAN_TILT_REPLY_LEN = 11
_ZOOM_REPLY_LEN = 7
# No VISCA packet is longer than this; a longer run without a terminator is noise.
_MAX_PACKET = 16
# Reading away late replies before the next command: how much, and how long to look.
_FLUSH_BYTES = 256
_FLUSH_WAIT = 0.01


def _setting(name: str, default):
    """Read an optional setting; the default mirrors ``app.config.Settings``."""
    return getattr(settings, name, default)


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


def _split_nibbles_16(value: int) -> bytes:
    """Split a 16-bit value into four low-nibble bytes (VISCA position encoding)."""
    value &= 0xFFFF
    return bytes(
        [
            (value >> 12) & 0x0F,
            (value >> 8) & 0x0F,
            (value >> 4) & 0x0F,
            value & 0x0F,
        ]
    )


def _join_nibbles(data: bytes) -> int:
    """Reassemble low-nibble bytes into an unsigned integer."""
    result = 0
    for b in data:
        result = (result << 4) | (b & 0x0F)
    return result


def _to_signed(value: int, bits: int = 16) -> int:
    if value >= (1 << (bits - 1)):
        value -= 1 << bits
    return value


def _is_completion(packet: bytes) -> bool:
    """``90 5y FF`` -- a bare command completion (no inquiry data)."""
    return len(packet) == 3 and (packet[1] & 0xF0) == 0x50


def _is_visca_reply(packet: bytes) -> bool:
    """A whole reply: address byte with the high bit set ... terminator."""
    return len(packet) >= 3 and bool(packet[0] & 0x80) and packet[-1] == 0xFF


_FAILED_AS = {
    ViscaNotSent: ViscaOutcome.NOT_SENT,
    ViscaRefused: ViscaOutcome.REFUSED,
    ViscaAborted: ViscaOutcome.UNCERTAIN,
}

# Error codes that can only concern a command the camera had already accepted
# ("cancelled", "no socket"). Seen before this exchange's ACK, they are about
# an earlier command.
_ERRORS_OF_ACCEPTED_COMMANDS = frozenset({0x04, 0x05})
# Datagrams kept while nothing is reading them; beyond this the oldest go.
_UDP_QUEUE_MAX = 64


@dataclass
class ViscaReply:
    """Outcome of one VISCA transaction."""

    acked: bool
    completed: bool
    packet: Optional[bytes] = None
    link_lost: bool = False

    @property
    def ok(self) -> bool:
        """The camera accepted the command (ACK), whether or not motion has ended."""
        return (self.acked or self.completed) and not self.link_lost

    @property
    def outcome(self) -> ViscaOutcome:
        if self.completed:
            return ViscaOutcome.COMPLETED
        if self.link_lost:
            return ViscaOutcome.UNCERTAIN
        return ViscaOutcome.ACCEPTED if self.acked else ViscaOutcome.NO_ACK


@dataclass
class _Exchange:
    """One request and what has been seen of its answer so far."""

    payload: bytes
    inquiry: bool = False
    wait_completion: bool = True
    reply_len: Optional[int] = None  # exact length of an inquiry's data reply
    urgent: bool = False
    seq: Optional[int] = None
    deadline: float = 0.0
    acked: bool = False
    ack_socket: Optional[int] = None
    abandoned: bool = False  # the caller was cancelled before anything was sent
    sent: bool = False  # the bytes were handed to the transport


def _first_set(*values):
    """The first value that is not None."""
    for value in values:
        if value is not None:
            return value
    return None


class _Preempted(asyncio.TimeoutError):
    """A wait for a completion was given up so that a stop could be sent."""


class ViscaOverIPClient:
    """Async VISCA-over-IP client for a single PTZOptics camera."""

    def __init__(
        self,
        host: str,
        port: int = 1240,
        *,
        use_udp: bool = False,
        udp_framing: str = "sony",
        camera_address: int = 1,
        timeout: Optional[float] = None,
        ack_timeout: Optional[float] = None,
        completion_timeout: Optional[float] = None,
        connect_timeout: Optional[float] = None,
        max_consecutive_timeouts: int = DEFAULT_MAX_CONSECUTIVE_TIMEOUTS,
        reconnect_initial: float = DEFAULT_RECONNECT_INITIAL,
        reconnect_max: float = DEFAULT_RECONNECT_MAX,
        preset_recall_speed: Optional[int] = None,
    ):
        if udp_framing not in _UDP_FRAMINGS:
            raise ValueError(f"udp_framing must be one of {', '.join(_UDP_FRAMINGS)}")
        self.host = host
        self.port = port
        self.use_udp = use_udp
        # "sony": 8-byte sequence-numbered header (the default, as before).
        # "raw": bare VISCA in each datagram, for cameras that expect that.
        self.udp_framing = udp_framing
        self._addr_byte = 0x80 | (camera_address & 0x0F)
        self._lock = asyncio.Lock()

        # ``timeout`` is kept for backwards compatibility: it sets the ACK timeout.
        self.ack_timeout = float(
            _first_set(ack_timeout, timeout, _setting("visca_ack_timeout_seconds", DEFAULT_ACK_TIMEOUT))
        )
        self.completion_timeout = float(
            _first_set(
                completion_timeout,
                _setting("visca_completion_timeout_seconds", DEFAULT_COMPLETION_TIMEOUT),
            )
        )
        self.connect_timeout = float(_first_set(connect_timeout, DEFAULT_CONNECT_TIMEOUT))
        self.max_consecutive_timeouts = max(1, int(max_consecutive_timeouts))
        self.reconnect_initial = max(0.001, float(reconnect_initial))
        self.reconnect_max = max(self.reconnect_initial, float(reconnect_max))
        # 0 disables the CAM_Memory recall-speed command (PTZOptics: 8x 01 06 01 pp FF).
        self.preset_recall_speed = int(
            _first_set(preset_recall_speed, _setting("visca_preset_recall_speed", 0))
        )

        # Injectable for tests.
        self._open_connection: Callable[..., Awaitable[Tuple[asyncio.StreamReader, asyncio.StreamWriter]]] = (
            asyncio.open_connection
        )

        self._reader: Optional[asyncio.StreamReader] = None
        self._writer: Optional[asyncio.StreamWriter] = None
        self._udp_transport: Optional[asyncio.DatagramTransport] = None
        self._udp_queue: Optional[asyncio.Queue] = None
        self._rx = bytearray()  # a TCP packet still arriving; survives a read timeout
        self._seq = 0
        self._connected = False  # the transport is open
        self._verified = False  # the camera has answered on this transport
        self._closed = False

        # Health / bookkeeping.
        self.last_error: Optional[str] = None
        self.last_error_at: Optional[float] = None
        self.last_ok_at: Optional[float] = None  # last valid reply of any kind
        self.last_reply_at: dict = {"inquiry": None, "ack": None, "completion": None}
        self.last_outcome: Optional[ViscaOutcome] = None
        self.reconnect_count = 0
        self.connect_attempts = 0
        self.commands_ok = 0
        self.commands_failed = 0
        self.uncertain_commands = 0
        self.unconfirmed_completions = 0
        self.preempted_waits = 0
        self.stale_discarded = 0
        self.malformed_discarded = 0
        self._consecutive_timeouts = 0
        self._stale_until: Deque[float] = deque()  # completions still owed by earlier moves
        self._flush_before_send = False
        self._sent_preset_speed: Optional[int] = None
        self._failure_logged = False
        self._reopened = False  # the reconnect loop opened this transport

        self._inflight: set = set()
        self._urgent_waiting = 0
        self._reconnect_task: Optional[asyncio.Task] = None
        self._backoff = self.reconnect_initial
        self._next_retry_at: Optional[float] = None

    # -- connection lifecycle -------------------------------------------------
    @property
    def connected(self) -> bool:
        """True while the transport is open. See :attr:`ready` for the camera."""
        return self._connected

    @property
    def ready(self) -> bool:
        """The transport is open and the camera has answered on it."""
        return self._connected and self._verified

    @property
    def reconnecting(self) -> bool:
        """The reconnect loop is running and the camera has not answered yet."""
        task = self._reconnect_task
        return task is not None and not task.done() and not self.ready

    @property
    def framing(self) -> str:
        return f"udp-{self.udp_framing}" if self.use_udp else "tcp"

    async def connect(self) -> bool:
        """Open the transport. Returns True once it is open.

        An open transport says nothing about the camera: a UDP socket opens to
        a camera that is switched off. Call :meth:`verify` for that. Does not
        start the background reconnect loop; call :meth:`schedule_reconnect`
        (or let a transaction failure do it) for that.
        """
        self._closed = False
        self.connect_attempts += 1
        await self._teardown_transport()
        try:
            if self.use_udp:
                await self._open_udp()
            else:
                self._reader, self._writer = await asyncio.wait_for(
                    self._open_connection(self.host, self.port), self.connect_timeout
                )
        except Exception as e:
            self._record_error(f"connect failed: {e}")
            self._log_attempt_failure(str(e))
            await self._teardown_transport()
            return False
        self._connected = True
        self._consecutive_timeouts = 0
        self._stale_until.clear()
        self._flush_before_send = False
        self._sent_preset_speed = None
        self._next_retry_at = None
        logger.debug("VISCA transport open", host=self.host, port=self.port, framing=self.framing)
        return True

    async def verify(self) -> bool:
        """Ask the camera for its pan/tilt position: True on a valid answer.

        Read-only. This is the only thing sent to find out whether the camera
        is there; nothing that could move it is ever used as a probe.
        """
        return await self.get_pan_tilt() is not None

    def _log_attempt_failure(self, error: str) -> None:
        """Warn once per outage; the retries after that are debug lines."""
        log = logger.debug if self._failure_logged else logger.warning
        self._failure_logged = True
        log(
            "VISCA connect failed",
            host=self.host,
            port=self.port,
            error=error,
            attempts=self.connect_attempts,
        )

    async def _open_udp(self) -> None:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue(maxsize=_UDP_QUEUE_MAX)
        client = self

        class _Proto(asyncio.DatagramProtocol):
            def datagram_received(self, data, addr):  # noqa: ANN001
                if queue.full():
                    # Nothing is reading (the link is idle): keep the newest.
                    queue.get_nowait()
                    client.stale_discarded += 1
                queue.put_nowait(data)

            def error_received(self, exc):  # noqa: ANN001
                client._record_error(f"udp error: {exc}")

            def connection_lost(self, exc):  # noqa: ANN001
                if exc is not None:
                    client._record_error(f"udp connection lost: {exc}")

        transport, _ = await loop.create_datagram_endpoint(_Proto, remote_addr=(self.host, self.port))
        self._udp_transport = transport
        self._udp_queue = queue

    async def close(self) -> None:
        """Close the transport and stop reconnecting."""
        self._closed = True
        tasks = [self._reconnect_task, *self._inflight]
        self._reconnect_task = None
        for task in tasks:
            await self._cancel(task)
        await self._teardown_transport()

    @staticmethod
    async def _cancel(task: Optional[asyncio.Task]) -> None:
        if task is None or task is asyncio.current_task():
            return
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass

    def _detach_transport(self) -> tuple:
        """Forget the transport and hand back what has to be closed."""
        writer, transport = self._writer, self._udp_transport
        self._reader = self._writer = None
        self._udp_transport = self._udp_queue = None
        self._rx.clear()
        self._connected = False
        self._verified = False
        return writer, transport

    async def _teardown_transport(self) -> None:
        writer, transport = self._detach_transport()
        try:
            if writer is not None:
                writer.close()
                try:
                    await asyncio.wait_for(writer.wait_closed(), 1.0)
                except Exception:
                    pass
            if transport is not None:
                transport.close()
        except Exception:
            pass

    def _record_error(self, message: str) -> None:
        self.last_error = message
        self.last_error_at = time.monotonic()

    def _mark_disconnected(self, reason: str) -> None:
        """Flag the transport dead and kick off background reconnection."""
        self._record_error(reason)
        if self._connected:
            logger.warning("VISCA transport lost", host=self.host, port=self.port, reason=reason)
        # Drop the transport without awaiting (we may be inside the lock).
        writer, transport = self._detach_transport()
        try:
            if writer is not None:
                writer.close()
            if transport is not None:
                transport.close()
        except Exception:
            pass
        self.schedule_reconnect()

    # -- reconnect with bounded exponential backoff --------------------------
    def schedule_reconnect(self) -> bool:
        """Start the background reconnect loop if it is not already running."""
        running = self._reconnect_task is not None and not self._reconnect_task.done()
        if self._closed or self.ready or running:
            return False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        self._reconnect_task = loop.create_task(self._reconnect_loop())
        return True

    async def _reconnect_loop(self) -> None:
        try:
            while not self._closed and not self.ready:
                delay = self._backoff
                self._next_retry_at = time.monotonic() + delay
                await asyncio.sleep(delay)
                if self._closed or await self._reconnect_once():
                    return
                self._backoff = min(self._backoff * 2, self.reconnect_max)
        finally:
            self._next_retry_at = None

    async def _reconnect_once(self) -> bool:
        """Reopen the transport and ask the camera a read-only question.

        Only a valid answer counts: a UDP socket reopens at once whether or
        not the camera is there, and counting that as a reconnect would reset
        the backoff every second for as long as the camera stayed silent.
        """
        async with self._lock:  # never swap the transport under a running exchange
            opened = await self.connect()
        if not opened:
            return False
        self._reopened = True
        if await self.verify():
            return True
        self._reopened = False
        self._record_error("no valid reply to the reconnect inquiry")
        self._log_attempt_failure("the camera did not answer a read-only inquiry")
        async with self._lock:
            await self._teardown_transport()
        return False

    # -- low-level transport --------------------------------------------------
    def _wrap_udp(self, payload: bytes, inquiry: bool) -> Tuple[bytes, Optional[int]]:
        if self.udp_framing == "raw":
            return payload, None
        payload_type = _UDP_TYPE_INQUIRY if inquiry else _UDP_TYPE_COMMAND
        length = len(payload).to_bytes(2, "big")
        seq = self._seq
        self._seq = (self._seq + 1) & 0xFFFFFFFF
        return payload_type + length + seq.to_bytes(4, "big") + payload, seq

    def _discard(self, kind: str, data: bytes) -> None:
        """Count and drop a packet that is not the answer being waited for."""
        if kind == "malformed":
            self.malformed_discarded += 1
        else:
            self.stale_discarded += 1
        logger.debug("VISCA packet discarded", kind=kind, data=bytes(data[:_MAX_PACKET]).hex())

    async def _read_tcp_packet(self, timeout: float) -> Optional[bytes]:
        reader = self._reader
        if reader is None:
            raise ConnectionError("transport closed")
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError()
            chunk = await asyncio.wait_for(reader.read(1), remaining)
            if not chunk:
                return None
            self._rx += chunk
            if chunk == b"\xff" or len(self._rx) > _MAX_PACKET:
                packet, self._rx = bytes(self._rx), bytearray()
                return packet

    async def _read_udp_packet(self, timeout: float, expected_seq: Optional[int]) -> Optional[bytes]:
        """Return the next VISCA payload whose header sequence matches ``expected_seq``.

        Headerless datagrams (PTZOptics raw-VISCA UDP mode) are accepted as-is.
        Replies carrying another sequence number are stale and discarded.
        """
        queue = self._udp_queue
        if queue is None:
            raise ConnectionError("transport closed")
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError()
            data = await asyncio.wait_for(queue.get(), remaining)
            payload = self._udp_payload(bytes(data), expected_seq)
            if payload is not None:
                return payload

    def _udp_payload(self, data: bytes, expected_seq: Optional[int]) -> Optional[bytes]:
        """The VISCA reply carried by one datagram, or None when it is not ours."""
        if not data:
            return None
        if data[0] & 0x80:
            return data  # raw VISCA reply (0x90 ...) without a Sony header
        if len(data) < _UDP_HEADER_LEN or int.from_bytes(data[2:4], "big") != len(data) - _UDP_HEADER_LEN:
            return self._discard("malformed", data)
        if data[0:2] != _UDP_TYPE_REPLY:
            return None  # control traffic
        if expected_seq is not None and int.from_bytes(data[4:8], "big") != expected_seq:
            return self._discard("stale", data)
        return data[_UDP_HEADER_LEN:]

    async def _read_packet(self, timeout: float, expected_seq: Optional[int]) -> Optional[bytes]:
        if self.use_udp:
            return await self._read_udp_packet(timeout, expected_seq)
        return await self._read_tcp_packet(timeout)

    async def _flush_input(self) -> None:
        """Drop replies that came in after their own command had timed out.

        Without a sequence number (TCP, raw UDP) a late ACK looks exactly like
        the ACK of the next command, so it must not still be waiting there.
        """
        self._flush_before_send = False
        self._rx.clear()
        if self._udp_queue is not None:
            while not self._udp_queue.empty():
                self._discard("stale", self._udp_queue.get_nowait())
            return
        if self._reader is None:
            return
        try:
            late = await asyncio.wait_for(self._reader.read(_FLUSH_BYTES), _FLUSH_WAIT)
        except asyncio.TimeoutError:
            return
        if late:
            self._discard("stale", late)

    async def _send(self, exchange: _Exchange) -> None:
        try:
            if self._flush_before_send:
                await self._flush_input()
            if self.use_udp:
                datagram, exchange.seq = self._wrap_udp(exchange.payload, exchange.inquiry)
                self._udp_transport.sendto(datagram)  # type: ignore[union-attr]
            else:
                self._writer.write(exchange.payload)  # type: ignore[union-attr]
                await self._writer.drain()  # type: ignore[union-attr]
        except Exception as e:
            self._mark_disconnected(f"send failed: {e}")
            raise ViscaNotSent(f"send failed: {e}") from e

    # -- one exchange ---------------------------------------------------------
    async def _transact(
        self,
        payload: bytes,
        *,
        inquiry: bool = False,
        wait_completion: bool = True,
        reply_len: Optional[int] = None,
        urgent: bool = False,
    ) -> ViscaReply:
        """Send a VISCA payload and wait for ACK / completion (or inquiry reply).

        Raises :class:`ViscaError` when the camera is unreachable, answers with
        a VISCA error, or never ACKs. A command that was ACKed but whose
        completion did not arrive is returned with ``acked=True,
        completed=False`` rather than raised; ``link_lost`` says whether the
        link dropped while waiting.

        The exchange runs in its own task. Cancelling the caller leaves it to
        finish, so the replies still on their way are read by the exchange
        they belong to and not by the next one.
        """
        if not self._connected:
            self.schedule_reconnect()
            raise ViscaNotSent("not connected")
        exchange = _Exchange(payload, inquiry, wait_completion, reply_len, urgent)
        task = asyncio.get_running_loop().create_task(self._run_exchange(exchange))
        self._inflight.add(task)
        task.add_done_callback(self._exchange_done)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.cancelled():
                if exchange.sent:
                    # The camera may already be acting on it.
                    self.uncertain_commands += 1
                    raise ViscaAborted("transport closed after the command was sent") from None
                raise ViscaNotSent("transport closed before the command was sent") from None
            exchange.abandoned = True
            raise

    def _exchange_done(self, task: asyncio.Task) -> None:
        self._inflight.discard(task)
        if not task.cancelled():
            task.exception()  # mark it retrieved when the caller has gone away

    async def _run_exchange(self, exchange: _Exchange) -> ViscaReply:
        if exchange.urgent:
            self._urgent_waiting += 1
        try:
            await self._lock.acquire()
        finally:
            if exchange.urgent:
                self._urgent_waiting -= 1
        try:
            if exchange.abandoned:
                raise ViscaNotSent("cancelled before it was sent")
            if not self._connected:
                raise ViscaNotSent("not connected")
            await self._send(exchange)
            exchange.sent = True
            exchange.deadline = time.monotonic() + self.ack_timeout
            while True:
                reply = await self._step(exchange)
                if reply is not None:
                    return reply
        finally:
            self._lock.release()

    async def _step(self, exchange: _Exchange) -> Optional[ViscaReply]:
        """Read one packet; return the reply once the exchange has ended."""
        try:
            packet = await self._read_for(exchange)
        except asyncio.TimeoutError as stop:
            return self._timed_out(exchange, preempted=isinstance(stop, _Preempted))
        except (ConnectionError, OSError) as e:
            return self._link_lost(exchange, f"read failed: {e}", f"read failed: {e}")
        if packet is None:
            return self._link_lost(exchange, "EOF from camera", "connection closed by camera")
        return self._handle_packet(exchange, packet)

    async def _read_for(self, exchange: _Exchange) -> Optional[bytes]:
        """Next packet before the exchange's deadline.

        While waiting for a completion the wait is cut into short slices, so
        that a stop waiting for the lock gets it at once.
        """
        while True:
            remaining = exchange.deadline - time.monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError()
            if not exchange.acked:
                return await self._read_packet(remaining, exchange.seq)
            if self._urgent_waiting:
                raise _Preempted()
            try:
                return await self._read_packet(min(remaining, _PREEMPT_POLL), exchange.seq)
            except asyncio.TimeoutError:
                continue

    def _timed_out(self, exchange: _Exchange, *, preempted: bool) -> ViscaReply:
        if exchange.acked:
            # The camera accepted the command; the motion is just long.
            self._owe_completion()
            if preempted:
                self.preempted_waits += 1
            else:
                self.unconfirmed_completions += 1
                self._record_error("completion timeout (command ACKed)")
            return ViscaReply(acked=True, completed=False)
        self._consecutive_timeouts += 1
        self._flush_before_send = True
        # The camera may have had the command all the same. If its completion
        # turns up later it is that command's, not the next one's.
        self._owe_completion()
        self._record_error("ACK timeout")
        if self._consecutive_timeouts >= self.max_consecutive_timeouts:
            self._mark_disconnected(f"{self._consecutive_timeouts} consecutive VISCA timeouts")
        raise ViscaTimeout("no ACK from camera")

    def _link_lost(self, exchange: _Exchange, reason: str, detail: str) -> ViscaReply:
        self._mark_disconnected(reason)
        if not exchange.acked:
            raise ViscaError(detail)
        # Accepted, and then nothing: it may be running, it may not.
        self.uncertain_commands += 1
        logger.warning(
            "VISCA link lost after the camera accepted a command; the outcome is unknown",
            host=self.host,
            payload=exchange.payload.hex(),
        )
        return ViscaReply(acked=True, completed=False, link_lost=True)

    def _handle_packet(self, exchange: _Exchange, packet: bytes) -> Optional[ViscaReply]:
        if not _is_visca_reply(packet):
            return self._discard("malformed", packet)
        category = packet[1] & 0xF0
        if category == 0x40:
            return self._on_ack(exchange, packet)
        if category == 0x50:
            return self._on_done(exchange, packet)
        if category == 0x60:
            return self._on_error(exchange, packet)
        # Unknown category (e.g. network change notification); ignore.
        logger.debug("VISCA unexpected packet ignored", packet=packet.hex())
        return None

    def _on_ack(self, exchange: _Exchange, packet: bytes) -> Optional[ViscaReply]:
        """``90 4y FF`` -- the camera accepted the command."""
        if exchange.inquiry or exchange.acked:
            # An inquiry is never ACKed, and a command only once: a late ACK.
            return self._discard("stale", packet)
        exchange.acked = True
        exchange.ack_socket = packet[1] & 0x0F
        self._note_reply("ack")
        if not exchange.wait_completion:
            self._owe_completion()
            return ViscaReply(acked=True, completed=False)
        exchange.deadline = time.monotonic() + self.completion_timeout
        return None

    def _on_done(self, exchange: _Exchange, packet: bytes) -> Optional[ViscaReply]:
        """``90 5y ... FF`` -- a completion, or the data of an inquiry."""
        if exchange.inquiry:
            return self._on_inquiry_reply(exchange, packet)
        if not _is_completion(packet):
            return self._discard("stale", packet)  # data for an earlier inquiry
        if self._stale_completions and self._not_ours(exchange, packet):
            # Orphaned completion of an earlier long move.
            self._stale_until.popleft()
            return self._discard("stale", packet)
        self._note_reply("completion")
        return ViscaReply(acked=True, completed=True, packet=packet)

    @staticmethod
    def _not_ours(exchange: _Exchange, packet: bytes) -> bool:
        return not exchange.acked or (packet[1] & 0x0F) != exchange.ack_socket

    def _on_inquiry_reply(self, exchange: _Exchange, packet: bytes) -> Optional[ViscaReply]:
        if _is_completion(packet):
            # A bare completion can never answer an inquiry; keep waiting.
            if self._stale_completions:
                self._stale_until.popleft()
            return self._discard("stale", packet)
        if exchange.reply_len is not None and len(packet) != exchange.reply_len:
            return self._discard("stale", packet)  # the answer to another inquiry
        self._note_reply("inquiry")
        return ViscaReply(acked=True, completed=True, packet=packet)

    def _on_error(self, exchange: _Exchange, packet: bytes) -> Optional[ViscaReply]:
        """``90 6y ee FF`` -- the camera is alive and is reporting an error.

        Whose error it is depends on its socket and on how far this exchange
        has got. Before the ACK only "syntax", "buffer full" and "not
        executable" can be about this command: it was refused and nothing
        happened. After the ACK an error on this command's socket means it was
        accepted and then stopped, which is not a refusal. Anything else is
        about an earlier command.
        """
        self._consecutive_timeouts = 0
        if exchange.acked:
            if (packet[1] & 0x0F) != exchange.ack_socket:
                return self._stale_error(packet)
            self.uncertain_commands += 1
            self._record_error(f"VISCA error after ACK {packet.hex()}")
            raise ViscaAborted(f"VISCA error after the command was accepted: {packet.hex()}")
        if len(packet) > 2 and packet[2] in _ERRORS_OF_ACCEPTED_COMMANDS:
            return self._stale_error(packet)
        self._record_error(f"VISCA error {packet.hex()}")
        raise ViscaRefused(f"VISCA error: {packet.hex()}")

    def _stale_error(self, packet: bytes) -> None:
        """An error about an earlier command: its completion will not come."""
        if self._stale_completions:
            self._stale_until.popleft()
        return self._discard("stale", packet)

    def _note_reply(self, kind: str) -> None:
        """A valid reply arrived: the camera is there and speaks VISCA."""
        now = time.monotonic()
        self._consecutive_timeouts = 0
        self.last_ok_at = now
        self.last_reply_at[kind] = now
        if not self._verified:
            self._verified = True
            self._backoff = self.reconnect_initial
            self._failure_logged = False
            self._count_reconnect()

    def _count_reconnect(self) -> None:
        """First valid reply on a transport: say so, and count it if it was a reopen."""
        if self._reopened:
            self._reopened = False
            self.reconnect_count += 1
            logger.info(
                "VISCA reconnected",
                host=self.host,
                port=self.port,
                attempts=self.connect_attempts,
            )
        else:
            logger.info("VISCA camera verified", host=self.host, port=self.port, framing=self.framing)

    # -- completions still owed by earlier moves ------------------------------
    @property
    def _stale_completions(self) -> int:
        now = time.monotonic()
        while self._stale_until and self._stale_until[0] <= now:
            self._stale_until.popleft()
        return len(self._stale_until)

    def _owe_completion(self) -> None:
        self._stale_until.append(time.monotonic() + _STALE_COMPLETION_TTL)

    # -- commands -------------------------------------------------------------
    async def _run(self, body: bytes, *, wait_completion: bool = True, urgent: bool = False) -> ViscaOutcome:
        """Send one command and report what is known about it afterwards."""
        try:
            reply = await self._transact(
                bytes([self._addr_byte]) + body + b"\xff",
                wait_completion=wait_completion,
                urgent=urgent,
            )
            outcome = reply.outcome
        except ViscaError as e:
            outcome = _FAILED_AS.get(type(e), ViscaOutcome.NO_ACK)
            logger.warning("VISCA command failed", error=str(e), body=body.hex(), outcome=outcome.value)
        except Exception as e:
            # Not a protocol answer at all: nothing is known, so nothing is replayed.
            outcome = ViscaOutcome.UNCERTAIN
            logger.warning("VISCA command failed", error=type(e).__name__, body=body.hex(), outcome=outcome.value)
        self.last_outcome = outcome
        if outcome.accepted:
            self.commands_ok += 1
        else:
            self.commands_failed += 1
        return outcome

    async def _command(self, body: bytes, *, wait_completion: bool = True, urgent: bool = False) -> bool:
        """Send a command; True once the camera ACKs it (completion may lag)."""
        return (await self._run(body, wait_completion=wait_completion, urgent=urgent)).accepted

    async def power_on(self) -> bool:
        return await self._command(b"\x01\x04\x00\x02")

    async def home(self) -> bool:
        return await self._command(b"\x01\x06\x04")

    async def pan_tilt_drive(
        self, pan_dir: int, tilt_dir: int, pan_speed: int = 12, tilt_speed: int = 12
    ) -> bool:
        """Continuous pan/tilt. dir: -1/0/1 for pan (left/none/right), tilt (down/none/up).

        Both directions 0 is a stop: it goes ahead of a command that is only
        waiting for a long move to finish.
        """
        vv = _clamp(pan_speed, 1, PAN_SPEED_MAX)
        ww = _clamp(tilt_speed, 1, TILT_SPEED_MAX)
        pan_byte = {-1: 0x01, 0: 0x03, 1: 0x02}.get(pan_dir, 0x03)
        tilt_byte = {-1: 0x02, 0: 0x03, 1: 0x01}.get(tilt_dir, 0x03)
        return await self._command(
            bytes([0x01, 0x06, 0x01, vv, ww, pan_byte, tilt_byte]),
            urgent=pan_byte == 0x03 and tilt_byte == 0x03,
        )

    async def pan_tilt_stop(self) -> bool:
        return await self.pan_tilt_drive(0, 0)

    async def pan_tilt_absolute(
        self, pan_units: int, tilt_units: int, pan_speed: int = 0x10, tilt_speed: int = 0x10
    ) -> bool:
        vv = _clamp(pan_speed, 1, PAN_SPEED_MAX)
        ww = _clamp(tilt_speed, 1, TILT_SPEED_MAX)
        body = bytes([0x01, 0x06, 0x02, vv, ww]) + _split_nibbles_16(pan_units) + _split_nibbles_16(tilt_units)
        return await self._command(body)

    async def zoom_drive(self, direction: int, speed: int = 4) -> bool:
        """Continuous zoom. direction: -1 wide, 0 stop, 1 tele."""
        if direction == 0:
            return await self._command(b"\x01\x04\x07\x00", urgent=True)
        p = _clamp(speed, 0, ZOOM_SPEED_MAX)
        code = 0x20 | p if direction > 0 else 0x30 | p
        return await self._command(bytes([0x01, 0x04, 0x07, code]))

    async def zoom_absolute(self, position: int) -> bool:
        position = _clamp(position, ZOOM_POS_MIN, ZOOM_POS_MAX)
        body = bytes([0x01, 0x04, 0x47]) + _split_nibbles_16(position)
        return await self._command(body)

    async def set_preset_recall_speed(self, speed: int) -> bool:
        """PTZOptics preset recall speed (``8x 01 06 01 pp FF``, pp = 1..24).

        Optional: only sent when ``preset_recall_speed`` is configured (> 0).
        """
        pp = _clamp(int(speed), 1, PRESET_SPEED_MAX)
        ok = await self._command(bytes([0x01, 0x06, 0x01, pp]))
        if ok:
            self._sent_preset_speed = pp
        return ok

    async def recall_preset(self, preset: int, *, wait_completion: bool = True) -> ViscaOutcome:
        """Recall a preset and say what is known about it afterwards.

        PTZOptics only sends the completion when the move finishes, so with
        ``wait_completion`` the call blocks (up to ``completion_timeout``) for
        the motion to end; the outcome is ``accepted`` if only the ACK arrived.
        """
        if self.preset_recall_speed > 0 and self._sent_preset_speed != _clamp(
            self.preset_recall_speed, 1, PRESET_SPEED_MAX
        ):
            if not await self.set_preset_recall_speed(self.preset_recall_speed):
                logger.debug("VISCA preset recall speed not accepted; continuing with recall")
        return await self._run(
            bytes([0x01, 0x04, 0x3F, 0x02, preset & 0x7F]), wait_completion=wait_completion
        )

    async def preset_recall(self, preset: int, *, wait_completion: bool = True) -> bool:
        """Recall a preset. True once the camera ACKs the recall."""
        return (await self.recall_preset(preset, wait_completion=wait_completion)).accepted

    async def store_preset(self, preset: int) -> ViscaOutcome:
        """Save the current position as a preset and say what is known about it."""
        return await self._run(bytes([0x01, 0x04, 0x3F, 0x01, preset & 0x7F]))

    async def preset_set(self, preset: int) -> bool:
        return (await self.store_preset(preset)).accepted

    # -- inquiries ------------------------------------------------------------
    async def _inquire(self, body: bytes, reply_len: int) -> Optional[bytes]:
        """The data nibbles of an inquiry's reply, or None on failure."""
        try:
            reply = await self._transact(
                bytes([self._addr_byte]) + body + b"\xff", inquiry=True, reply_len=reply_len
            )
        except Exception:
            return None
        data = reply.packet[2:-1] if reply.packet else b""
        if not data or any(byte > 0x0F for byte in data):
            return None
        return data

    async def get_pan_tilt(self) -> Optional[Tuple[int, int]]:
        """Return (pan_units, tilt_units) signed, or None on failure."""
        data = await self._inquire(b"\x09\x06\x12", _PAN_TILT_REPLY_LEN)
        if data is None:
            return None
        return _to_signed(_join_nibbles(data[0:4])), _to_signed(_join_nibbles(data[4:8]))

    async def get_zoom(self) -> Optional[int]:
        """Return raw zoom position 0..0x4000, or None on failure."""
        data = await self._inquire(b"\x09\x04\x47", _ZOOM_REPLY_LEN)
        return None if data is None else _join_nibbles(data[0:4])

    # -- health ---------------------------------------------------------------
    def health(self) -> dict:
        """Transport health for status endpoints and diagnostics."""
        now = time.monotonic()
        next_retry = self._next_retry_at
        return {
            # ``connected`` is the transport; ``ready`` is the camera.
            "connected": self._connected,
            "verified": self._verified,
            "ready": self.ready,
            "transport": "udp" if self.use_udp else "tcp",
            "framing": self.framing,
            "host": self.host,
            "port": self.port,
            "reconnecting": self.reconnecting,
            "next_retry_in": None if next_retry is None else round(max(0.0, next_retry - now), 2),
            "reconnect_count": self.reconnect_count,
            "connect_attempts": self.connect_attempts,
            "consecutive_timeouts": self._consecutive_timeouts,
            "last_error": self.last_error,
            "last_error_age": age(now, self.last_error_at),
            "last_ok_age": age(now, self.last_ok_at),
            "last_inquiry_age": age(now, self.last_reply_at["inquiry"]),
            "last_ack_age": age(now, self.last_reply_at["ack"]),
            "last_completion_age": age(now, self.last_reply_at["completion"]),
            "last_outcome": self.last_outcome.value if self.last_outcome else None,
            "commands_ok": self.commands_ok,
            "commands_failed": self.commands_failed,
            "uncertain_commands": self.uncertain_commands,
            "unconfirmed_completions": self.unconfirmed_completions,
            "stale_discarded": self.stale_discarded,
            "malformed_discarded": self.malformed_discarded,
            "ack_timeout": self.ack_timeout,
            "completion_timeout": self.completion_timeout,
            "preset_recall_speed": self.preset_recall_speed,
        }

    # -- unit conversion helpers ---------------------------------------------
    @staticmethod
    def pan_deg_to_units(deg: float) -> int:
        return int(round(deg * PAN_UNITS_PER_DEG))

    @staticmethod
    def tilt_deg_to_units(deg: float) -> int:
        return int(round(deg * TILT_UNITS_PER_DEG))

    @staticmethod
    def units_to_pan_deg(units: int) -> float:
        return round(units / PAN_UNITS_PER_DEG, 2)

    @staticmethod
    def units_to_tilt_deg(units: int) -> float:
        return round(units / TILT_UNITS_PER_DEG, 2)

    @staticmethod
    def zoom_pct_to_pos(pct: float) -> int:
        return int(round(_clamp_float(pct, 0.0, 100.0) / 100.0 * ZOOM_POS_MAX))

    @staticmethod
    def pos_to_zoom_pct(pos: int) -> float:
        return round(pos / ZOOM_POS_MAX * 100.0, 1)


def _clamp_float(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))
