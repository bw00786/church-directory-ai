"""Hardware-free fakes shared by the vision capture tests."""

import asyncio
import threading
import time

import numpy as np

from app.vision.stream_capture import Backoff

URL = "rtsp://camera.test:554/2"


def frame_number(frame) -> int:
    """The frame counter a :class:`FakeStream` wrote into the picture."""
    return int(frame[0, 0, 0]) + (int(frame[0, 0, 1]) << 8)


def numbered_frame(number: int, width: int = 64, height: int = 36):
    frame = np.full((height, width, 3), 90, dtype=np.uint8)
    frame[0, 0] = (number & 255, (number >> 8) & 255, 0)
    return frame


class FakeStream:
    """A cv2.VideoCapture stand-in: every ``grab()`` is the next camera frame."""

    def __init__(self, opened=True, fail_after=None, bad_frames=False):
        self._opened = opened
        self.fail_after = fail_after
        self.bad_frames = bad_frames
        self.grabbed = 0
        self.retrieved = 0
        self.released = False
        self.gate = threading.Event()  # cleared -> grab() blocks like a stalled socket
        self.gate.set()
        self.blocked = threading.Event()  # set while a grab() is waiting on the gate

    def isOpened(self):
        return self._opened

    def stall(self) -> bool:
        """Stop sending frames and wait until the reader is stuck inside grab()."""
        self.gate.clear()
        return self.blocked.wait(3.0)

    def grab(self):
        deadline = time.monotonic() + 5.0
        while not self.gate.wait(0.005) and time.monotonic() < deadline:
            self.blocked.set()
        self.blocked.clear()
        if self.fail_after is not None and self.grabbed >= self.fail_after:
            return False
        self.grabbed += 1
        return True

    def retrieve(self):
        self.retrieved += 1
        if self.bad_frames:
            return True, np.zeros((0, 0, 3), dtype=np.uint8)
        return True, numbered_frame(self.grabbed)

    def release(self):
        self.released = True
        self.gate.set()


class StreamFactory:
    """Capture factory that records every open and hands out scripted streams."""

    def __init__(self, *streams, default=FakeStream):
        self._scripted = list(streams)
        self._default = default
        self.opened_urls = []
        self.streams = []

    def __call__(self, url):
        self.opened_urls.append(url)
        stream = self._scripted.pop(0) if self._scripted else self._default()
        if isinstance(stream, Exception):
            raise stream
        self.streams.append(stream)
        return stream


def fast_backoff():
    """Millisecond retries so reconnect tests run instantly."""
    return Backoff(initial=0.001, maximum=0.004, jitter=0.0)


def wait_for(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.002)
    return bool(predicate())


async def wait_until(predicate, timeout=3.0):
    """``wait_for`` that lets the event loop run (for tasks, not threads)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not predicate():
        await asyncio.sleep(0.005)
    return bool(predicate())


class EventLog:
    """Collects event-bus messages; ``names()`` lists the event types."""

    def __init__(self):
        self.messages = []

    def publish(self, message):
        self.messages.append(message)

    def names(self):
        return [m["event"] for m in self.messages]


class LogRecorder:
    """Stands in for a structlog logger and keeps every call for inspection."""

    def __init__(self):
        self.calls = []

    def _record(self, level):
        def log(message, **fields):
            self.calls.append((level, message, fields))

        return log

    def __getattr__(self, level):
        return self._record(level)

    def text(self) -> str:
        return repr(self.calls)

    def count(self, level, message) -> int:
        return sum(1 for lvl, msg, _ in self.calls if lvl == level and msg == message)


def record_registrations(monkeypatch):
    """Point ``app.vision.startup`` at recording stand-ins, so registering the
    vision inputs opens nothing. Returns ``{"inputs": ..., "unavailable": ...}``."""
    from app.config import settings
    from app.vision import startup

    seen = {"inputs": {}, "unavailable": {}}
    monkeypatch.setattr(
        startup.frame_capture,
        "register_input",
        lambda tag, provider: seen["inputs"].__setitem__(tag, provider),
    )
    monkeypatch.setattr(
        startup.frame_capture,
        "mark_unavailable",
        lambda tag, state, reason: seen["unavailable"].__setitem__(tag, (state, reason)),
    )
    monkeypatch.setattr(startup, "stream_provider", lambda url, **options: ("rtsp", url))
    monkeypatch.setattr(startup, "snapshot_provider", lambda url, auth: ("snapshot", url, auth))
    monkeypatch.setattr(startup, "device_provider", lambda device: ("device", device))
    monkeypatch.setattr(settings, "vision_frame_source", "live")
    monkeypatch.setattr(settings, "vision_program_device", None)
    monkeypatch.setattr(settings, "vision_camera_source", "auto")
    for n in range(1, 5):
        monkeypatch.delenv(f"CAMERA_{n}_RTSP_URL", raising=False)
    return seen
