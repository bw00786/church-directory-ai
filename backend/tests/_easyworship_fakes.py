"""A stand-in for EasyWorship's remote-control server, for the driver tests."""

import asyncio
import contextlib
import json
from typing import Optional

from app.easyworship.remote_protocol import RemoteProtocolDriver


class FakeEasyWorship:
    """Minimal stand-in for EasyWorship's remote-control server.

    Speaks \\r\\n-delimited JSON, pairs on ``connect``, tracks pres_no/slide_no
    and pushes a ``status`` after every navigation command (unless
    ``push_status`` is False, to simulate a command that never took effect).
    """

    def __init__(
        self,
        *,
        pair: bool = True,
        push_status: bool = True,
        slides_per_item: int = 3,
        report_positions: bool = True,
        status_on_pair: bool = True,
        close_unpaired: bool = False,
        status_delay: float = 0.0,
        drop_on: Optional[str] = None,
    ):
        # True: pair. False: answer notPaired. None: never answer.
        self.pair = pair
        self.status_on_pair = status_on_pair
        self.close_unpaired = close_unpaired  # hang up after answering notPaired
        self.status_delay = status_delay  # the confirming status arrives this late
        self.drop_on = drop_on  # act on this protocol action, then hang up unconfirmed
        self.pair_requests = 0
        self.push_status = push_status
        self.slides_per_item = slides_per_item
        self.report_positions = (
            report_positions  # False: pres_no/slide_no always 0, as the real server does
        )
        self.pres_no = 1
        self.slide_no = 1
        self.logo = False
        self.black = False
        self.clear = False
        self.requestrev = 100
        self.received: list[dict] = []
        self.connections = 0
        self._server: Optional[asyncio.AbstractServer] = None
        self._writers: list[asyncio.StreamWriter] = []
        self._tasks: set[asyncio.Task] = set()

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)

    @property
    def port(self) -> int:
        assert self._server is not None
        return self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        for w in self._writers:
            w.close()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def drop_clients(self) -> None:
        for w in self._writers:
            w.close()
            try:
                await w.wait_closed()
            except Exception:
                pass
        self._writers.clear()

    def _status(self) -> dict:
        self.requestrev += 1
        return {
            "action": "status",
            "logo": self.logo,
            "black": self.black,
            "clear": self.clear,
            "rectype": 1,
            "pres_rowid": 1000 + self.pres_no,
            "slide_rowid": 5000 + self.slide_no,
            "pres_no": self.pres_no if self.report_positions else 0,
            "slide_no": self.slide_no if self.report_positions else 0,
            "schedulerev": "7",
            "liverev": str(self.requestrev),
            "imagehash": "abc",
            "permissions": 1,
            "requestrev": str(self.requestrev),
        }

    async def _send(self, writer: asyncio.StreamWriter, payload: dict) -> None:
        writer.write((json.dumps(payload) + "\r\n").encode("latin-1"))
        await writer.drain()

    async def _answer_pairing(self, writer: asyncio.StreamWriter) -> bool:
        """Answer a pairing request. False: hang up."""
        self.pair_requests += 1
        if self.pair is None:
            return True
        if self.pair:
            await self._send(writer, {"action": "paired", "requestrev": str(self.requestrev)})
            if self.status_on_pair:
                await self._send(writer, self._status())
            return True
        await self._send(writer, {"action": "notPaired", "requestrev": str(self.requestrev)})
        return not self.close_unpaired

    async def _push(self, writer: asyncio.StreamWriter) -> None:
        if not self.status_delay:
            await self._send(writer, self._status())
            return

        async def later() -> None:
            await asyncio.sleep(self.status_delay)
            with contextlib.suppress(Exception):
                await self._send(writer, self._status())

        task = asyncio.create_task(later())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def sent(self, action: str) -> int:
        """How many times the client sent protocol action ``action``."""
        return sum(1 for message in self.received if message.get("action") == action)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        self._writers.append(writer)
        try:
            while True:
                raw = await reader.readuntil(b"\r\n")
                msg = json.loads(raw.decode("latin-1"))
                self.received.append(msg)
                if not await self._serve(msg, writer):
                    break
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    async def _serve(self, msg: dict, writer: asyncio.StreamWriter) -> bool:
        """Act on one message. False: hang up."""
        action = msg.get("action", "")
        if action == "connect":
            return await self._answer_pairing(writer)
        if action == "heartbeat":
            return True
        changed = self._apply(action, msg)
        if action == self.drop_on:
            return False  # EasyWorship acted; the confirmation never arrives
        if changed and self.push_status:
            await self._push(writer)
        return True

    def _apply(self, action: str, msg: dict) -> bool:
        """Move the fake's position. True when the live output changed."""
        verb, _, argument = action.partition(" ")
        move = getattr(self, f"_on_{verb}", None)
        return bool(move(argument or msg)) if move else False

    def _on_nextSlide(self, _):  # noqa: N802 - named after the protocol action
        if self.slide_no >= self.slides_per_item:
            return False
        self.slide_no += 1
        return True

    def _on_prevSlide(self, _):  # noqa: N802
        if self.slide_no <= 1:
            return False
        self.slide_no -= 1
        return True

    def _on_nextSchedule(self, _):  # noqa: N802
        self.pres_no += 1
        return False

    def _on_prevSchedule(self, _):  # noqa: N802
        self.pres_no = max(1, self.pres_no - 1)
        return False

    def _on_gotoSchedule(self, number):  # noqa: N802
        self.pres_no = int(number)
        return False

    def _on_gotoSlide(self, number):  # noqa: N802
        self.slide_no = int(number)
        return True

    def _on_gotoStartPresentation(self, _):  # noqa: N802
        self.slide_no = 1
        return True

    def _on_status(self, msg):
        self.logo = bool(msg.get("logo"))
        self.black = bool(msg.get("black"))
        self.clear = bool(msg.get("clear"))
        return True


def make_driver(server: FakeEasyWorship, **kwargs) -> RemoteProtocolDriver:
    """A driver pinned to ``server``; keyword arguments override the defaults."""
    options = dict(
        device_name="pytest",
        uid="00000000-0000-0000-0000-000000000001",
        connect_timeout=2.0,
        pair_timeout=2.0,
        discovery_seconds=0,
        backoff=(0.05,),
    )
    options.update(kwargs)
    return RemoteProtocolDriver("127.0.0.1", server.port, **options)
