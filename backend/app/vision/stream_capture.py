"""One supervised owner per camera stream (WO-VISION-RTSP).

A camera stream (RTSP) is decoded by exactly one :class:`StreamOwner`, however
many subsystems look at it. The owner runs one worker thread that opens the
capture, drains it at the camera's native rate so the decoder buffer never
holds old frames, and publishes the newest valid frame into a one-slot buffer
as an immutable :class:`FramePacket`. Consumers (the named-input
``FrameCaptureService`` and the legacy ``VisionManager``) read that slot; they
never touch the capture object, so a slow consumer cannot stall the stream and
no lock is held across a blocking read.

Freshness is explicit. Every packet carries the monotonic time it left the
decoder, a sequence number that never repeats and the generation (reopen
count) it belongs to. A consumer that polls twice without a new frame gets the
same packet with the same timestamp, so a stalled stream ages instead of
looking alive. The timestamp is ingest time on this PC, not the camera's
exposure time: network and decode latency are not included.

Recovery: an open failure, a failed or timed-out read, or a run of undecodable
frames invalidates the slot at once, releases the capture and reopens it after
an exponential backoff (2 s doubling to 30 s, with jitter). The backoff resets
only after the stream has stayed up for a while, so a flapping camera does not
get hammered. State changes are logged once, with a rate-limited summary while
an outage lasts.

Shutdown is bounded. ``stop()`` waits a few seconds for the worker; if the
capture backend is still blocked in a native call the owner reports ``failed``
(``worker_blocked``) instead of pretending it stopped, refuses to start a
second worker for the same stream, and the blocked worker can no longer
publish (its token was revoked).

:data:`stream_registry` hands out owners by URL with reference counting; that
is what guarantees a single capture per camera.
"""

from __future__ import annotations

import os
import random
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional

from app.logging_config import get_logger
from app.vision.endpoints import STREAM_SCHEMES, has_scheme, mask_url
from app.vision.input_states import (
    STATE_CONNECTING,
    STATE_FAILED,
    STATE_READY,
    STATE_RECONNECTING,
    STATE_STOPPED,
)

logger = get_logger(__name__)

try:
    import cv2
except ImportError:  # pragma: no cover
    cv2 = None  # type: ignore

CaptureFactory = Callable[[str], Any]

RTSP_TRANSPORT_ENV = "OPENCV_FFMPEG_CAPTURE_OPTIONS"
RTSP_TRANSPORT_OPTIONS = "rtsp_transport;tcp"
_TIMEOUT_PROPERTIES = ("CAP_PROP_OPEN_TIMEOUT_MSEC", "CAP_PROP_READ_TIMEOUT_MSEC")

MIN_PUBLISH_HZ = 5.0  # decode at least this often so a 1 Hz sampler sees a fresh frame
BACKOFF_INITIAL_SECONDS = 2.0
BACKOFF_MAX_SECONDS = 30.0
BACKOFF_JITTER = 0.25  # +/- fraction of the delay
SUSTAINED_SUCCESS_SECONDS = 10.0
SUMMARY_SECONDS = 60.0
STOP_TIMEOUT_SECONDS = 3.0
STOP_MARGIN_SECONDS = 1.0  # a stop waits this much longer than a bounded open/read can take


@dataclass(frozen=True)
class FramePacket:
    """One decoded frame and where it came from. The frame is read-only."""

    frame: Any
    sequence: int  # never repeats for the life of the owner
    generation: int  # which open of the stream produced it
    captured_at: float  # time.monotonic() when the frame left the decoder
    width: int
    height: int

    def age(self, now: Optional[float] = None) -> float:
        return max(0.0, (time.monotonic() if now is None else now) - self.captured_at)


class Backoff:
    """Exponential delay with jitter; ``reset()`` after sustained success."""

    def __init__(
        self,
        initial: float = BACKOFF_INITIAL_SECONDS,
        maximum: float = BACKOFF_MAX_SECONDS,
        jitter: float = BACKOFF_JITTER,
        rng: Callable[[], float] = random.random,  # timing jitter only, not a security use
    ) -> None:
        self._initial = max(0.0, initial)
        self._maximum = max(self._initial, maximum)
        self._jitter = max(0.0, jitter)
        self._rng = rng
        self._current = self._initial

    def next(self) -> float:
        base = self._current
        self._current = min(self._maximum, max(base * 2, self._initial))
        return max(0.0, base * (1.0 + self._jitter * (2.0 * self._rng() - 1.0)))

    def reset(self) -> None:
        self._current = self._initial


def frame_size(frame: Any) -> Optional[tuple[int, int]]:
    """``(width, height)`` of a decoded BGR frame, or None when it is not one."""
    shape = getattr(frame, "shape", None)
    if shape is None or len(shape) != 3 or shape[2] != 3 or shape[0] <= 0 or shape[1] <= 0:
        return None
    return int(shape[1]), int(shape[0])


def freeze(frame: Any) -> None:
    """Make a frame read-only so every consumer can share it without a copy."""
    setflags = getattr(frame, "setflags", None)
    if callable(setflags):
        setflags(write=False)


def bounded_reads_supported() -> bool:
    """True when this OpenCV build can time out a blocked open/read."""
    return cv2 is not None and all(hasattr(cv2, name) for name in _TIMEOUT_PROPERTIES)


def rtsp_capture_factory(timeout_ms: int = 5000) -> CaptureFactory:
    """Open an RTSP URL with FFmpeg over TCP and bounded open/read timeouts.

    The transport option is process-wide (an environment variable OpenCV reads
    at open), so it is set once and never per camera; a value the operator
    already set is left alone. Timeouts are passed per capture where the build
    supports them (:func:`bounded_reads_supported`).
    """

    def factory(url: str) -> Any:
        if cv2 is None:
            raise RuntimeError("opencv-python is required for RTSP capture")
        if not has_scheme(url, STREAM_SCHEMES):
            # FFmpeg would also open a file, a device, a pipe or another protocol.
            raise ValueError("not an rtsp:// or rtsps:// URL")
        os.environ.setdefault(RTSP_TRANSPORT_ENV, RTSP_TRANSPORT_OPTIONS)
        if not bounded_reads_supported():
            return cv2.VideoCapture(url, cv2.CAP_FFMPEG)
        params: list[int] = []
        for name in _TIMEOUT_PROPERTIES:
            params += [int(getattr(cv2, name)), int(timeout_ms)]
        return cv2.VideoCapture(url, cv2.CAP_FFMPEG, params)

    factory.timeout_seconds = timeout_ms / 1000.0  # type: ignore[attr-defined]
    return factory


def _release(cap: Any) -> None:
    if cap is None:
        return
    try:
        cap.release()
    except Exception:  # noqa: BLE001 - releasing a broken capture must not kill the worker
        logger.debug("Capture release failed", exc_info=True)


def _call(fn: Callable[[], Any], default: Any) -> Any:
    try:
        return fn()
    except Exception:  # noqa: BLE001 - a backend error is a failed read, handled by the caller
        return default


def _nominal_fps(cap: Any) -> Optional[float]:
    prop = getattr(cv2, "CAP_PROP_FPS", None) if cv2 is not None else None
    getter = getattr(cap, "get", None)
    if prop is None or not callable(getter):
        return None
    value = _call(lambda: float(getter(prop)), 0.0)
    return round(value, 2) if 0.0 < value < 1000.0 else None


class StreamOwner:
    """The only reader of one camera stream. See the module docstring."""

    def __init__(
        self,
        url: str,
        *,
        capture_factory: Optional[CaptureFactory] = None,
        publish_hz: float = MIN_PUBLISH_HZ,
        stall_seconds: float = 5.0,
        max_read_failures: int = 30,
        backoff: Optional[Backoff] = None,
        idle_sleep: float = 0.001,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.url = url
        self.endpoint = mask_url(url)
        self._factory = capture_factory or rtsp_capture_factory()
        # A stop must outlast one bounded open/read, or stopping during a
        # camera outage would be mistaken for a worker stuck in the backend.
        bounded = float(getattr(self._factory, "timeout_seconds", 0.0))
        self.stop_timeout = max(STOP_TIMEOUT_SECONDS, bounded + STOP_MARGIN_SECONDS)
        self._publish_interval = 1.0 / max(publish_hz, MIN_PUBLISH_HZ)
        self._stall_seconds = stall_seconds
        self._max_read_failures = max(1, max_read_failures)
        self._backoff = backoff or Backoff()
        self._idle_sleep = idle_sleep
        self._clock = clock

        self._life_lock = threading.Lock()  # start/stop
        self._slot_lock = threading.Lock()  # the latest-frame slot; never held across I/O
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._token: Optional[object] = None  # identity of the worker allowed to publish
        self._retired = False  # dropped by the registry: never started again

        self._packet: Optional[FramePacket] = None
        self._sequence = 0
        self._generation = 0
        self._state = STATE_STOPPED
        self._failure: Optional[str] = None
        self._last_error: Optional[str] = None
        self._nominal_fps: Optional[float] = None
        self._ready_since: Optional[float] = None
        self._last_success_wall: Optional[float] = None
        self._last_summary = float("-inf")
        self._next_retry_seconds: Optional[float] = None
        self._next_publish = float("-inf")  # monotonic time the next frame is due to be decoded
        self.reconnects = 0
        self.invalid_frames = 0

    # -- lifecycle ------------------------------------------------------------
    @property
    def running(self) -> bool:
        return self._token is not None and self._thread is not None and self._thread.is_alive()

    @property
    def state(self) -> str:
        return self._state

    def raise_publish_hz(self, hz: float) -> None:
        """Decode at least ``hz`` times a second (the fastest consumer wins)."""
        if hz > 0:
            self._publish_interval = min(self._publish_interval, 1.0 / max(hz, MIN_PUBLISH_HZ))

    def start(self) -> bool:
        """Start the worker. False when an earlier worker is still blocked in
        the capture backend: a second one would open a duplicate connection."""
        with self._life_lock:
            if self._retired:
                return False
            if self._thread is not None and self._thread.is_alive():
                if self._token is not None:
                    return True
                self._mark_blocked()
                return False
            token = object()
            self._stop.clear()
            self._token = token
            self._state = STATE_CONNECTING
            self._failure = None
            self._thread = threading.Thread(
                target=self._run, args=(token,), name=f"vision-stream-{self.endpoint}", daemon=True
            )
            self._thread.start()
            return True

    def ensure_running(self) -> bool:
        """Start the worker again if it is not running. Readers call this on
        every poll, so a worker that was refused while an earlier one was
        still winding down is started as soon as that one has gone."""
        return self.running or self.start()

    def retire(self) -> None:
        """The registry has dropped this owner. A reader that still holds it
        (one last poll racing a shutdown) can no longer start a worker that
        nothing would ever stop."""
        with self._life_lock:
            self._retired = True

    def stop(self, timeout: Optional[float] = None) -> bool:
        """Stop the worker and release the capture. False when the worker did
        not exit within ``timeout`` (default :attr:`stop_timeout`): a blocked
        native call."""
        timeout = self.stop_timeout if timeout is None else timeout
        with self._life_lock:
            thread = self._thread
            self._token = None
            self._stop.set()
            self._invalidate()
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout)
            if thread is not None and thread.is_alive():
                self._mark_blocked()
                return False
            self._thread = None
            self._state = STATE_STOPPED
            return True

    def _mark_blocked(self) -> None:
        first = self._failure != "worker_blocked"
        self._state = STATE_FAILED
        self._failure = "worker_blocked"
        self._last_error = (
            "capture backend did not return; restart the backend to release the stream"
        )
        if first:  # readers retry on every poll: say it once
            logger.error(
                "Vision stream worker is blocked in the capture backend", endpoint=self.endpoint
            )

    # -- access ---------------------------------------------------------------
    def latest(self) -> Optional[FramePacket]:
        """The newest packet, or None before the first frame and during an outage."""
        with self._slot_lock:
            return self._packet

    def status(self) -> dict:
        packet = self.latest()
        success = self._last_success_wall
        return {
            "source": "rtsp",
            "endpoint": self.endpoint,
            "state": self._state,
            "generation": self._generation,
            "sequence": self._sequence,
            "resolution": f"{packet.width}x{packet.height}" if packet else None,
            "nominal_fps": self._nominal_fps,
            "frame_age": round(packet.age(self._clock()), 3) if packet else None,
            "failure": self._failure,
            "last_error": self._last_error,
            "reconnects": self.reconnects,
            "invalid_frames": self.invalid_frames,
            "next_retry_seconds": self._next_retry_seconds,
            "last_success": (
                datetime.fromtimestamp(success, timezone.utc).isoformat() if success else None
            ),
            "bounded_reads": bounded_reads_supported(),
        }

    # -- worker ---------------------------------------------------------------
    def _alive(self, token: object) -> bool:
        return self._token is token and not self._stop.is_set()

    def _run(self, token: object) -> None:
        while self._alive(token):
            cap = self._open(token)
            if cap is not None:
                try:
                    self._drain(cap, token)
                finally:
                    _release(cap)
            if self._alive(token):
                self._pause()

    def _pause(self) -> None:
        delay = self._backoff.next()
        self.reconnects += 1
        self._next_retry_seconds = round(delay, 2)
        self._stop.wait(delay)
        self._next_retry_seconds = None

    def _open(self, token: object) -> Any:
        try:
            cap = self._factory(self.url)
        except (
            Exception
        ) as exc:  # noqa: BLE001 - reported by type only: the message may hold the URL
            self._fail(token, "open_failed", type(exc).__name__)
            return None
        if cap is None or not _call(cap.isOpened, False):
            _release(cap)
            self._fail(token, "open_failed", "stream did not open")
            return None
        if not self._alive(token):
            _release(cap)
            return None
        with self._slot_lock:
            self._generation += 1
        self._nominal_fps = _nominal_fps(cap)
        return cap

    def _drain(self, cap: Any, token: object) -> None:
        """Read frames until the stream fails or the worker is stopped."""
        failures = 0
        last_ok = self._clock()
        self._next_publish = float("-inf")
        while self._alive(token):
            if self._read_frame(cap, token):
                failures = 0
                last_ok = self._clock()
                self._stop.wait(
                    self._idle_sleep
                )  # yields; a live grab already blocks a frame interval
                continue
            failures += 1
            if (
                failures >= self._max_read_failures
                or self._clock() - last_ok >= self._stall_seconds
            ):
                self._fail(token, "read_failed", f"{failures} consecutive failed reads")
                return
            self._stop.wait(0.01)

    def _read_frame(self, cap: Any, token: object) -> bool:
        """Grab the next frame, and decode and publish it when one is due.
        False when the grab failed or the due frame could not be decoded."""
        if not _call(cap.grab, False):
            return False
        self._sequence += 1
        now = self._clock()
        if now < self._next_publish:
            return True  # drained, not decoded
        if not self._publish(cap, now, token):
            return False
        self._next_publish = now + self._publish_interval
        return True

    def _publish(self, cap: Any, now: float, token: object) -> bool:
        ok, frame = _call(cap.retrieve, (False, None))
        size = frame_size(frame) if ok else None
        if size is None:
            self.invalid_frames += 1
            return False
        freeze(frame)
        packet = FramePacket(frame, self._sequence, self._generation, now, size[0], size[1])
        with self._slot_lock:
            if self._token is not token:
                return False  # a replaced worker must not write
            self._packet = packet
        self._on_frame(now)
        return True

    def _on_frame(self, now: float) -> None:
        self._last_success_wall = time.time()
        if self._state != STATE_READY:
            logger.info(
                "Vision stream ready",
                endpoint=self.endpoint,
                generation=self._generation,
                recovered_from=self._failure,
            )
            self._state = STATE_READY
            self._failure = None
            self._last_error = None
            self._ready_since = now
        elif self._ready_since is not None and now - self._ready_since >= SUSTAINED_SUCCESS_SECONDS:
            self._backoff.reset()

    def _invalidate(self) -> None:
        with self._slot_lock:
            self._packet = None

    def _fail(self, token: object, category: str, detail: str) -> None:
        if self._token is not token:
            return
        self._invalidate()
        first = self._failure is None
        self._failure = category
        self._last_error = detail
        self._state = STATE_RECONNECTING if self._last_success_wall else STATE_CONNECTING
        self._ready_since = None
        now = self._clock()
        if first or now - self._last_summary >= SUMMARY_SECONDS:
            self._last_summary = now
            logger.warning(
                "Vision stream unavailable; retrying",
                endpoint=self.endpoint,
                failure=category,
                detail=detail,
                reconnects=self.reconnects,
                first=first,
            )


class StreamRegistry:
    """Owners by URL, reference counted: one capture per stream, shared."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._owners: Dict[str, StreamOwner] = {}
        self._refs: Dict[str, int] = {}

    def acquire(
        self, url: str, *, publish_hz: float = MIN_PUBLISH_HZ, **owner_options: Any
    ) -> StreamOwner:
        """The owner for ``url``, created and started on first use. Options
        apply to a new owner only; an existing one keeps its own."""
        with self._lock:
            owner = self._owners.get(url)
            if owner is None:
                owner = StreamOwner(url, publish_hz=publish_hz, **owner_options)
                self._owners[url] = owner
                self._refs[url] = 0
            else:
                owner.raise_publish_hz(publish_hz)
            self._refs[url] += 1
            owner.start()
            return owner

    def release(self, owner: StreamOwner, timeout: Optional[float] = None) -> bool:
        """Drop one reference; the last one stops the owner. False when the
        worker would not stop (the owner then stays registered so the stream
        is not opened a second time).

        The stop runs outside the registry lock: it can wait several seconds
        on a camera that is not answering, and other cameras must not wait
        with it."""
        url = owner.url
        with self._lock:
            if self._owners.get(url) is not owner:
                return True
            self._refs[url] = max(0, self._refs[url] - 1)
            if self._refs[url] > 0:
                return True
        stopped = owner.stop(timeout)
        with self._lock:
            if self._owners.get(url) is not owner:
                return stopped
            if self._refs[url] > 0:
                owner.start()  # acquired again while it was stopping: keep it going
            elif stopped:
                owner.retire()
                del self._owners[url]
                del self._refs[url]
        return stopped

    def references(self, url: str) -> int:
        with self._lock:
            return self._refs.get(url, 0)

    def status(self) -> list[dict]:
        with self._lock:
            owners = list(self._owners.values())
        return [owner.status() for owner in owners]

    def shutdown(self, timeout: Optional[float] = None) -> None:
        """Stop every owner (process exit / tests)."""
        with self._lock:
            owners = list(self._owners.values())
            self._owners.clear()
            self._refs.clear()
        for owner in owners:
            owner.retire()
            owner.stop(timeout)


# Module-level singleton
stream_registry = StreamRegistry()
