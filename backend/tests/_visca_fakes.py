"""Scripted VISCA peers for the camera transport tests: a TCP camera behind
an ``asyncio.StreamReader`` and a UDP camera behind a datagram queue. Nothing
here opens a socket."""

import asyncio
import time
from unittest.mock import AsyncMock

from app.cameras import visca as visca_module
from app.cameras.ptz import PTZOpticsDriver
from app.cameras.visca import ViscaOverIPClient

ACK = bytes([0x90, 0x41, 0xFF])
COMPLETION = bytes([0x90, 0x51, 0xFF])
ERROR_NOT_EXECUTABLE = bytes([0x90, 0x60, 0x41, 0xFF])
ERROR_CANCELLED = bytes([0x90, 0x61, 0x04, 0xFF])  # socket 1, the one ACK names


class FakeCamera:
    """Scripted VISCA camera behind an asyncio.StreamReader + fake StreamWriter.

    ``mode`` selects the reply: ``normal`` (ACK then completion after
    ``completion_delay``), ``silent`` (never answers), ``error`` (VISCA error),
    ``ack_then_drop`` (ACK, then the socket closes), ``ack_then_error`` (ACK,
    then "cancelled" on the same socket). ``ack_delay`` holds the
    ACK back, ``inquiry_silent`` leaves inquiries unanswered, and packets in
    ``inject`` are delivered ahead of the next reply.
    """

    def __init__(self):
        self.reader = asyncio.StreamReader()
        self.sent: list[bytes] = []
        self.mode = "normal"
        self.completion_delay = 0.0
        self.ack_delay = 0.0
        self.inquiry_silent = False
        self.inject: list[bytes] = []
        self.pan_tilt = (0x0120, 0xFF80)  # pan +288 units, tilt -128 units
        self.closed = False
        self.eof = False
        self._tasks: set[asyncio.Task] = set()

    # -- StreamWriter interface ---------------------------------------------
    def write(self, data: bytes) -> None:
        self.sent.append(bytes(data))
        task = asyncio.get_running_loop().create_task(self._reply(bytes(data)))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        pass

    def drop(self) -> None:
        """Simulate the camera closing the socket (EOF)."""
        self.eof = True
        self.reader.feed_eof()

    def is_closing(self) -> bool:
        return self.closed

    # -- camera behaviour ---------------------------------------------------
    async def _reply(self, payload: bytes) -> None:
        if self.mode == "silent" or self.eof:
            return
        reader = self.reader  # replies belong to the socket the command came in on
        while self.inject:
            reader.feed_data(self.inject.pop(0))
        if self.mode == "error":
            reader.feed_data(ERROR_NOT_EXECUTABLE)
        elif payload[1] == 0x09:
            self._answer_inquiry(reader, payload)
        else:
            await self._answer_command(reader)

    def _answer_inquiry(self, reader: asyncio.StreamReader, payload: bytes) -> None:
        if self.inquiry_silent:
            return
        if payload[2:4] == b"\x06\x12":
            pan, tilt = self.pan_tilt
            data = visca_module._split_nibbles_16(pan) + visca_module._split_nibbles_16(tilt)
        else:
            data = visca_module._split_nibbles_16(0x2000)
        reader.feed_data(bytes([0x90, 0x50]) + data + b"\xff")

    async def _answer_command(self, reader: asyncio.StreamReader) -> None:
        if self.ack_delay:
            await asyncio.sleep(self.ack_delay)
        reader.feed_data(ACK)
        if self.mode == "ack_then_drop":
            self.drop()
            return
        if self.mode == "ack_then_error":
            reader.feed_data(ERROR_CANCELLED)
            return
        if self.completion_delay:
            await asyncio.sleep(self.completion_delay)
        if not self.eof and reader is self.reader:
            reader.feed_data(COMPLETION)

    def commands(self) -> list[bytes]:
        """Command bodies sent so far (address and terminator stripped)."""
        return [p[1:-1] for p in self.sent]


def make_client(camera: FakeCamera, outcomes=None, **kwargs) -> ViscaOverIPClient:
    """Client wired to ``camera``. ``outcomes`` scripts connect attempts
    (True = succeed, False = fail); afterwards attempts fail."""
    options = dict(
        ack_timeout=0.05, completion_timeout=0.2, reconnect_initial=0.01, reconnect_max=0.04
    )
    options.update(kwargs)
    client = ViscaOverIPClient("camera.test", 1240, **options)
    script = iter(outcomes if outcomes is not None else [True])
    client.connect_log: list = []  # type: ignore[attr-defined]

    async def open_connection(host, port):
        ok = next(script, False)
        client.connect_log.append((ok, client._backoff))  # type: ignore[attr-defined]
        if not ok:
            raise ConnectionRefusedError("camera offline")
        # A new connection is a new socket: nothing of the old one is left in it.
        camera.reader = asyncio.StreamReader()
        camera.eof = False
        return camera.reader, camera

    client._open_connection = open_connection
    return client


def make_driver(client: ViscaOverIPClient) -> tuple[PTZOpticsDriver, AsyncMock]:
    driver = PTZOpticsDriver()
    driver._host = "camera.test"
    driver._client = object()  # non-None: CGI path is "available"
    driver._visca = client
    driver._connected = True
    cgi = AsyncMock(return_value=True)
    driver._cgi = cgi  # type: ignore[method-assign]
    return driver, cgi


async def until(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition not met in time"
        await asyncio.sleep(0.005)


class FakeDatagramTransport:
    def __init__(self, queue: asyncio.Queue, script):
        self.queue = queue
        self.script = script  # callable(seq, payload) -> list[bytes] datagrams to deliver
        self.sent: list[bytes] = []

    def sendto(self, data: bytes, addr=None) -> None:
        self.sent.append(bytes(data))
        if data[0] & 0x80:  # bare VISCA: no header, so no sequence number
            seq, payload = None, bytes(data)
        else:
            seq, payload = int.from_bytes(data[4:8], "big"), data[8:]
        for datagram in self.script(seq, payload):
            self.queue.put_nowait(datagram)

    def close(self) -> None:
        pass


def udp_reply(seq: int, payload: bytes, ptype: bytes = b"\x01\x11") -> bytes:
    return ptype + len(payload).to_bytes(2, "big") + seq.to_bytes(4, "big") + payload


def make_udp_client(script, **kwargs) -> tuple[ViscaOverIPClient, FakeDatagramTransport]:
    """UDP client whose socket is open but which the camera has not answered yet."""
    client = ViscaOverIPClient(
        "camera.test", 52381, use_udp=True, ack_timeout=0.05, completion_timeout=0.2, **kwargs
    )
    queue: asyncio.Queue = asyncio.Queue()
    transport = FakeDatagramTransport(queue, script)
    client._udp_transport = transport
    client._udp_queue = queue
    client._connected = True
    client._seq = 41
    return client, transport
