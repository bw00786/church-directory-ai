"""Multi-input frame capture (WO-VISION-1 FR-1; shared infra for WO-EWVERIFY-1).

Named inputs (``program``, ``multiview``, ``camera_<id>``) each poll a frame
*provider* on a background task and keep only the latest frame plus a small
bounded diagnostic ring buffer. Nothing is persisted. Subscribers request the
latest frame by tag; per-input readiness is tracked and an input that stops
delivering (or never starts) emits one ``PERCEPTION_DEGRADED`` tagged
``vision:<input>``, then one ``PERCEPTION_RESTORED`` when frames return.

Providers are pluggable so this is testable without hardware: built-ins cover
a camera RTSP stream (:func:`stream_provider`, the shared single owner in
``app.vision.stream_capture``), a cv2 capture device (program), a PTZOptics
HTTP ``snapshot.jpg`` endpoint (``app.vision.snapshot``) and a directory of
images (``FRAME_SOURCE=dir`` for replay). Tests inject a callable.

Freshness (WO-VISION-RTSP). A frame's age is measured from when the *source*
produced it, never from when it was last polled. Providers that keep a frame
between polls expose ``provider.packet()``, returning a ``FramePacket`` with
the source timestamp and a sequence number; a poll that gets the packet it
already stored changes nothing, so a stalled camera ages and goes ``stale``
instead of being re-stamped as new. Plain callables (replay, tests, HTTP
snapshots) return a frame that was produced by that call and is stamped then.

``get_frame`` returns the last frame with its age and a ``stale`` flag (for
diagnostics); ``get_fresh_frame`` returns no frame once it is older than
``VISION_STALL_SECONDS``. Anything that draws a conclusion from a frame
(perception, PTZ verification, slide OCR) must use the fresh form.

Input states: ``connecting`` (no frame yet, inside the startup grace),
``ready``, ``degraded`` (frames arrive below ``VISION_MIN_FPS``),
``reconnecting``, ``stale``, ``auth_failed``, ``empty_response``, ``failed``
and ``disabled`` (configured off). Providers may expose ``provider.health()``
to report why they have no frame, and ``provider.close()``, called on stop.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Callable, Deque, Dict, Optional, Tuple

from app.config import settings
from app.events.bus import event_bus
from app.logging_config import get_logger
from app.vision.input_states import (  # noqa: F401 - re-exported for callers
    STATE_AUTH_FAILED,
    STATE_CONNECTING,
    STATE_DEGRADED,
    STATE_DISABLED,
    STATE_EMPTY_RESPONSE,
    STATE_FAILED,
    STATE_READY,
    STATE_RECONNECTING,
    STATE_STALE,
)
from app.vision.snapshot import snapshot_provider  # noqa: F401 - re-exported provider factory
from app.vision.stream_capture import (
    Backoff,
    FramePacket,
    SUMMARY_SECONDS,
    frame_size,
    stream_registry,
)

logger = get_logger(__name__)

try:
    import cv2
except ImportError:  # pragma: no cover
    cv2 = None  # type: ignore

# A provider returns the latest decoded BGR frame (np.ndarray) or None.
FrameProvider = Callable[[], "Optional[object]"]

# States a provider may report for itself when it has no fresh frame.
_PROVIDER_STATES = frozenset({STATE_RECONNECTING, STATE_AUTH_FAILED, STATE_EMPTY_RESPONSE, STATE_FAILED})


def provider_health(provider: Any) -> dict:
    """The provider's own diagnostics (``provider.health()``), or ``{}``."""
    health = getattr(provider, "health", None)
    if not callable(health):
        return {}
    try:
        return dict(health() or {})
    except Exception:  # noqa: BLE001 - diagnostics must never break capture
        logger.debug("Vision provider health failed", exc_info=True)
        return {}


def _read_provider(provider: Any) -> Optional[Tuple[object, Optional[float], Optional[tuple]]]:
    """Blocking: ``(frame, captured_at, source_key)`` or None when there is no frame.

    ``captured_at``/``source_key`` are None for a plain callable: its frame was
    produced by this call and is stamped by the service."""
    packet_fn = getattr(provider, "packet", None)
    if not callable(packet_fn):
        frame = provider()
        return None if frame is None else (frame, None, None)
    packet = packet_fn()
    if packet is None:
        return None
    return packet.frame, packet.captured_at, (packet.generation, packet.sequence)


class _Input:
    def __init__(self, tag: str, provider: FrameProvider, hz: float, ring_frames: int, ring_bytes: int):
        self.tag = tag
        self.provider = provider
        self.interval = 1.0 / hz if hz > 0 else 1.0
        self.latest = None
        self.latest_ts: Optional[float] = None      # monotonic time the source produced the frame
        self.sequence = 0                           # distinct id of the stored frame
        self.source_key: Optional[tuple] = None     # (generation, sequence) the provider gave it
        self.size: Optional[Tuple[int, int]] = None
        self.ring: Deque[Tuple[float, object]] = deque(maxlen=max(1, ring_frames))
        self.ring_bytes = 0
        self._ring_byte_cap = ring_bytes
        self._fps_samples: Deque[float] = deque(maxlen=20)
        self._task: Optional[asyncio.Task] = None
        self._degraded = False
        self._closed = False
        self.state = STATE_CONNECTING
        self.registered_at = time.monotonic()
        self.last_success_wall: Optional[float] = None
        self.last_summary = float("-inf")

    def remember(self, ts: float, frame: object) -> None:
        """Append to the diagnostic ring, bounded by frame count and bytes."""
        if len(self.ring) == self.ring.maxlen:
            self.ring_bytes -= _nbytes(self.ring[0][1])
        self.ring.append((ts, frame))
        self.ring_bytes += _nbytes(frame)
        while self.ring_bytes > self._ring_byte_cap and len(self.ring) > 1:
            self.ring_bytes -= _nbytes(self.ring.popleft()[1])


def _nbytes(frame: object) -> int:
    return int(getattr(frame, "nbytes", 0) or 0)


class FrameCaptureService:
    """Owns all named vision inputs and their latest frames."""

    def __init__(self) -> None:
        self._inputs: Dict[str, _Input] = {}
        self._unavailable: Dict[str, Tuple[str, str]] = {}  # tag -> (state, reason)
        self._running = False
        self.stall_seconds = settings.vision_stall_seconds
        self.startup_grace_seconds = settings.vision_startup_grace_seconds
        self._ring_frames = max(1, int(settings.vision_ring_minutes * 60 * settings.vision_snapshot_hz))
        self._ring_bytes = max(1, int(settings.vision_ring_max_mb)) * 1024 * 1024

    # -- registration ---------------------------------------------------------
    def register_input(self, tag: str, provider: FrameProvider, hz: Optional[float] = None) -> None:
        rate = settings.vision_snapshot_hz if hz is None else hz
        old = self._inputs.get(tag)
        if old is not None:
            if old._task is not None:
                old._task.cancel()
            if old.provider is not provider:
                self._close_input(old)
        self._unavailable.pop(tag, None)
        inp = _Input(tag, provider, rate, self._ring_frames, self._ring_bytes)
        self._inputs[tag] = inp
        if self._running:
            # start() already ran; poll the late-registered input too.
            with contextlib.suppress(RuntimeError):
                inp._task = asyncio.get_running_loop().create_task(self._poll(inp))
        logger.info("Vision input registered", tag=tag, hz=rate, **_describe(provider))

    async def unregister_input(self, tag: str) -> None:
        """Stop polling ``tag`` and close its provider (bounded)."""
        inp = self._inputs.pop(tag, None)
        if inp is not None:
            await self._shutdown_input(inp)

    def mark_unavailable(self, tag: str, state: str, reason: str) -> None:
        """Record an input that has no provider (configured off, or
        misconfigured) so status and readiness can say so."""
        self._unavailable[tag] = (state, reason)

    def has_input(self, tag: str) -> bool:
        return tag in self._inputs

    def push_frame(self, tag: str, frame) -> None:
        """Directly set a frame (used by tests and the dir replay driver)."""
        inp = self._inputs.get(tag)
        if inp is None:
            inp = _Input(tag, lambda: None, settings.vision_snapshot_hz, self._ring_frames, self._ring_bytes)
            self._inputs[tag] = inp
        self._store(inp, frame)
        self._update_state(inp)

    # -- lifecycle ------------------------------------------------------------
    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        for inp in self._inputs.values():
            inp._closed = False
            inp.registered_at = time.monotonic()
            if inp._task is None:
                inp._task = asyncio.create_task(self._poll(inp))
        logger.info("Frame capture started", inputs=list(self._inputs))

    async def stop(self) -> None:
        self._running = False
        for inp in list(self._inputs.values()):
            await self._shutdown_input(inp)

    async def _shutdown_input(self, inp: _Input) -> None:
        task, inp._task = inp._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        # Closing joins a capture thread for a bounded time: keep it off the loop.
        await asyncio.to_thread(self._close_input, inp)

    @staticmethod
    def _close_input(inp: _Input) -> None:
        if inp._closed:
            return
        inp._closed = True
        _close_provider(inp.provider)

    # -- access ---------------------------------------------------------------
    def get_frame(self, tag: str):
        """Return ``(frame, meta)``: the last frame this input produced, however
        old. ``meta["stale"]`` says whether it is past ``stall_seconds``; use
        :meth:`get_fresh_frame` when the frame is evidence. ``frame`` is None
        if the input has never produced one."""
        inp = self._inputs.get(tag)
        if inp is None or inp.latest is None:
            return None, {"tag": tag, "age": None, "available": False}
        age = time.monotonic() - (inp.latest_ts or 0.0)
        return inp.latest, {
            "tag": tag,
            "age": round(age, 3),
            "available": True,
            "stale": age >= self.stall_seconds,
            "sequence": inp.sequence,
            "source": provider_health(inp.provider).get("source"),
        }

    def get_fresh_frame(self, tag: str):
        """``get_frame`` for evidence: no frame once it is stale."""
        frame, meta = self.get_frame(tag)
        return fresh_or_none(frame, meta), meta

    def healthy(self, tag: str) -> bool:
        inp = self._inputs.get(tag)
        if inp is None or inp.latest_ts is None:
            return False
        return (time.monotonic() - inp.latest_ts) < self.stall_seconds

    def effective_fps(self, tag: str) -> float:
        """Rate at which *new* frames were stored; 0 once the input is stale."""
        inp = self._inputs.get(tag)
        if inp is None or len(inp._fps_samples) < 2 or not self.healthy(tag):
            return 0.0
        span = inp._fps_samples[-1] - inp._fps_samples[0]
        return round((len(inp._fps_samples) - 1) / span, 2) if span > 0 else 0.0

    def state(self, tag: str) -> str:
        if tag in self._inputs:
            return self._state_of(self._inputs[tag])
        return self._unavailable.get(tag, ("unknown", ""))[0]

    def status(self) -> dict:
        report = {tag: self._input_status(inp) for tag, inp in self._inputs.items()}
        for tag, (state, reason) in self._unavailable.items():
            report.setdefault(tag, {"healthy": False, "fps": 0.0, "age": None, "state": state, "detail": reason})
        return report

    def _input_status(self, inp: _Input) -> dict:
        health = provider_health(inp.provider)
        success = inp.last_success_wall
        return {
            "healthy": self.healthy(inp.tag),
            "fps": self.effective_fps(inp.tag),
            "age": None if inp.latest_ts is None else round(time.monotonic() - inp.latest_ts, 3),
            "state": self._state_of(inp),
            "source": health.get("source", "callable"),
            "endpoint": health.get("endpoint"),
            "resolution": f"{inp.size[0]}x{inp.size[1]}" if inp.size else None,
            "nominal_fps": health.get("nominal_fps"),
            "sequence": inp.sequence,
            "last_success": datetime.fromtimestamp(success, timezone.utc).isoformat() if success else None,
            "failure": health.get("failure"),
            "last_error": health.get("last_error"),
            "reconnects": health.get("reconnects", 0),
        }

    # -- internals ------------------------------------------------------------
    def _store(
        self, inp: _Input, frame, captured_at: Optional[float] = None, source_key: Optional[tuple] = None
    ) -> bool:
        """Keep ``frame`` as the latest. False (and nothing changes) when the
        provider handed back the frame already stored: it is never re-stamped."""
        if source_key is not None and source_key == inp.source_key:
            return False
        inp.source_key = source_key
        inp.latest = frame
        inp.latest_ts = time.monotonic() if captured_at is None else captured_at
        inp.sequence += 1
        inp.size = frame_size(frame)
        inp.last_success_wall = time.time()
        inp.remember(inp.latest_ts, frame)
        inp._fps_samples.append(inp.latest_ts)
        return True

    def _state_of(self, inp: _Input) -> str:
        now = time.monotonic()
        if inp.latest_ts is not None and now - inp.latest_ts < self.stall_seconds:
            fps = self.effective_fps(inp.tag)
            return STATE_DEGRADED if 0.0 < fps < settings.vision_min_fps else STATE_READY
        reported = provider_health(inp.provider).get("state")
        if reported in _PROVIDER_STATES:
            return reported
        if inp.latest_ts is not None:
            return STATE_STALE
        if now - inp.registered_at < self.startup_grace_seconds:
            return STATE_CONNECTING
        return STATE_FAILED

    def _update_state(self, inp: _Input) -> None:
        """Publish one event when an input stops being ready and one when it
        recovers; log every state change once, plus a rate-limited summary."""
        new = self._state_of(inp)
        old, inp.state = inp.state, new
        if new == old:
            self._summarise(inp)
            return
        health = provider_health(inp.provider)
        logger.info(
            "Vision input state changed", tag=inp.tag, state=new, previous=old,
            failure=health.get("failure"), endpoint=health.get("endpoint"),
        )
        source = f"vision:{inp.tag}"
        if new == STATE_READY:
            if inp._degraded:
                inp._degraded = False
                event_bus.publish({"event": "PERCEPTION_RESTORED", "payload": {"source": source, "state": new}})
        elif new != STATE_CONNECTING and not inp._degraded:
            inp._degraded = True
            event_bus.publish(
                {
                    "event": "PERCEPTION_DEGRADED",
                    "payload": {"source": source, "state": new, "reason": health.get("failure") or new},
                }
            )

    def _summarise(self, inp: _Input) -> None:
        if inp.state in (STATE_READY, STATE_CONNECTING):
            return
        now = time.monotonic()
        if now - inp.last_summary < SUMMARY_SECONDS:
            return
        inp.last_summary = now
        health = provider_health(inp.provider)
        logger.warning(
            "Vision input still not ready", tag=inp.tag, state=inp.state, failure=health.get("failure"),
            reconnects=health.get("reconnects", 0),
            age=None if inp.latest_ts is None else round(now - inp.latest_ts, 1),
        )

    async def _poll(self, inp: _Input) -> None:
        while self._running and self._inputs.get(inp.tag) is inp:
            await self._poll_once(inp)
            await asyncio.sleep(inp.interval)

    async def _poll_once(self, inp: _Input) -> None:
        """Ask the provider for its frame (off the loop) and take it in."""
        try:
            result = await asyncio.to_thread(_read_provider, inp.provider)
        except Exception:
            result = None
            logger.exception("Vision provider failed", tag=inp.tag)
        if self._inputs.get(inp.tag) is not inp:
            return  # replaced while reading: a late frame must not land
        if result is not None:
            self._store(inp, *result)
        self._update_state(inp)


def fresh_or_none(frame, meta: Optional[dict]):
    """``frame`` unless ``meta`` (from ``get_frame``) marks it stale."""
    return None if (meta or {}).get("stale") else frame


def _describe(provider: Any) -> dict:
    health = provider_health(provider)
    return {key: health[key] for key in ("source", "endpoint") if health.get(key)}


# -- built-in provider factories ---------------------------------------------
def _close_provider(provider: Any) -> None:
    close = getattr(provider, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            logger.warning("Vision provider close failed", exc_info=True)


def stream_provider(url: str, hz: Optional[float] = None, registry=None, **owner_options: Any) -> FrameProvider:
    """Camera stream (RTSP) provider backed by the shared single owner.

    The stream is acquired from the registry on the first poll, so registering
    an input never opens hardware, and released on ``close()``. Every reader
    of the same URL shares one capture (``app.vision.stream_capture``)."""
    from app.vision.endpoints import mask_url

    reg = stream_registry if registry is None else registry
    rate = settings.vision_snapshot_hz if hz is None else hz
    state: Dict[str, Any] = {"owner": None}
    lock = threading.Lock()

    def owner():
        with lock:
            if state["owner"] is None:
                state["owner"] = reg.acquire(url, publish_hz=rate, **owner_options)
            return state["owner"]

    def packet() -> Optional[FramePacket]:
        current = owner()
        current.ensure_running()
        return current.latest()

    def provide():
        current = packet()
        return None if current is None else current.frame

    def close() -> None:
        with lock:
            current, state["owner"] = state["owner"], None
        if current is not None:
            reg.release(current)

    def health() -> dict:
        current = state["owner"]
        if current is None:
            return {"source": "rtsp", "endpoint": mask_url(url), "state": STATE_CONNECTING}
        return current.status()

    provide.packet = packet  # type: ignore[attr-defined]
    provide.close = close    # type: ignore[attr-defined]
    provide.health = health  # type: ignore[attr-defined]
    return provide


RETRIEVE_WAIT_SECONDS = 0.1  # how long a reader waits for the grab thread's lock


def device_label(device: Any) -> str:
    """A capture device as it may be shown: an index or name as is, a URL (an
    IP encoder) with its credentials removed."""
    from app.vision.endpoints import mask_url

    text = str(device)
    return (mask_url(text) or text) if "://" in text else text


class DeviceGrabber:
    """Continuously ``grab()`` a cv2 capture on a background thread and keep
    only the newest frame; ``latest()`` ``retrieve()``s it on demand.

    ``capture_factory(device)`` must return an object with ``isOpened()``,
    ``grab()``, ``retrieve() -> (ok, frame)`` and ``release()`` (cv2
    ``VideoCapture`` or a test fake). After ``reopen_after`` consecutive failed
    grabs the device is released and reopened (unplugged/replugged HDMI tap).

    A device that will not open is retried with an exponential backoff
    (``reopen_delay`` doubling to 30 s) and logged once, then once a minute,
    not once per attempt. ``packet()`` returns the frame with the time it was
    grabbed, so a consumer never mistakes a cached frame for a new one.
    """

    def __init__(
        self,
        device,
        capture_factory: Optional[Callable[[Any], Any]] = None,
        reopen_after: int = 30,
        reopen_delay: float = 1.0,
        idle_sleep: float = 0.001,
    ) -> None:
        self.device = int(device) if str(device).isdigit() else device
        self.label = device_label(self.device)  # what logs and status show
        self._factory = capture_factory or self._cv2_factory
        self._reopen_after = max(1, reopen_after)
        self._reopen_delay = reopen_delay
        self._idle_sleep = idle_sleep
        self._cap = None
        self._lock = threading.Lock()      # guards the capture object
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._pending = False              # a grabbed frame awaits retrieve()
        self._grab_ts: Optional[float] = None
        self._frame = None                 # last retrieved frame
        self._frame_ts: Optional[float] = None
        self._grab_seq = 0                 # grabs so far (guarded by the lock)
        self._frame_seq = 0                # grab number of the retrieved frame
        self._open_backoff = Backoff(initial=reopen_delay, maximum=max(reopen_delay, 30.0))
        self._open_failed = False
        self._last_open_log = float("-inf")
        self.grabs = 0
        self.failures = 0
        self.reopens = 0
        self.opens = 0

    @staticmethod
    def _cv2_factory(device):
        if cv2 is None:
            raise RuntimeError("opencv-python is required for device capture")
        return cv2.VideoCapture(device)

    # -- lifecycle ------------------------------------------------------------
    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.running:
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name=f"frame-grab-{self.label}", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)
        self._thread = None
        self._release()

    close = stop

    def _open(self) -> bool:
        try:
            cap = self._factory(self.device)
        except Exception as exc:  # noqa: BLE001
            self._open_failure(type(exc).__name__)
            return False
        if cap is None or not cap.isOpened():
            self._open_failure("device did not open")
            with contextlib.suppress(Exception):
                if cap is not None:
                    cap.release()
            return False
        with self._lock:
            self._cap = cap
            self._pending = False
        if self._open_failed:
            logger.info("Capture device opened", device=self.label)
        self._open_failed = False
        self._open_backoff.reset()
        self.opens += 1
        return True

    def _open_failure(self, detail: str) -> None:
        """Log the first failed open of an outage, then at most once a minute."""
        now = time.monotonic()
        if self._open_failed and now - self._last_open_log < SUMMARY_SECONDS:
            return
        self._open_failed = True
        self._last_open_log = now
        logger.warning("Capture device not opened; retrying with backoff", device=self.label, detail=detail)

    def _release(self) -> None:
        with self._lock:
            cap, self._cap = self._cap, None
            self._pending = False
        if cap is not None:
            with contextlib.suppress(Exception):
                cap.release()

    def _run(self) -> None:
        consecutive = 0
        while not self._stop.is_set():
            if self._cap is None:
                consecutive = 0
                if not self._open():
                    self._stop.wait(self._open_backoff.next())
                    continue
            if self._grab_next():
                consecutive = 0
            else:
                consecutive = self._grab_failed(consecutive + 1)

    def _grab_next(self) -> bool:
        """Grab one frame (no decode). The lock keeps ``retrieve()`` off the
        capture while the device is being read."""
        with self._lock:
            cap = self._cap
            try:
                ok = cap is not None and bool(cap.grab())
            except Exception:
                ok = False
            if ok:
                self._pending = True
                self._grab_ts = time.monotonic()
                self._grab_seq += 1
        if ok:
            self.grabs += 1
            if self._idle_sleep:
                # grab() on a live device blocks for a frame interval;
                # on a fake/finished source yield so we don't spin hot.
                self._stop.wait(self._idle_sleep)
        return ok

    def _grab_failed(self, consecutive: int) -> int:
        """Count a failed grab; reopen the device after ``reopen_after`` in a
        row. Returns the new consecutive-failure count."""
        self.failures += 1
        if consecutive < self._reopen_after:
            self._stop.wait(0.01)
            return consecutive
        logger.warning("Capture device stalled; reopening", device=self.label)
        self._release()
        self.reopens += 1
        self._stop.wait(self._reopen_delay)
        return 0

    # -- access ---------------------------------------------------------------
    def latest(self):
        """Decode and return the most recently grabbed frame, or the last
        decoded one if nothing new was grabbed; None before the first frame.

        The grab thread holds the lock while ``grab()`` waits for the device
        (a frame interval when live, much longer when it has stalled). This
        waits only ``RETRIEVE_WAIT_SECONDS`` for it and otherwise returns the
        frame already decoded, unchanged, so a stalled device cannot stall
        its reader."""
        if not self._lock.acquire(timeout=RETRIEVE_WAIT_SECONDS):
            return self._frame
        try:
            if self._pending and self._cap is not None:
                self._retrieve_pending()
            return self._frame
        finally:
            self._lock.release()

    def _retrieve_pending(self) -> None:
        """Decode the grabbed frame. Caller holds the lock."""
        try:
            ok, frame = self._cap.retrieve()
        except Exception:
            ok, frame = False, None
        self._pending = False
        if ok and frame is not None:
            self._frame = frame
            self._frame_ts = self._grab_ts
            self._frame_seq = self._grab_seq

    def packet(self) -> Optional[FramePacket]:
        """``latest()`` with its grab time and sequence (None before the first frame)."""
        frame = self.latest()
        if frame is None or self._frame_ts is None:
            return None
        width, height = frame_size(frame) or (0, 0)
        return FramePacket(frame, self._frame_seq, self.opens, self._frame_ts, width, height)

    def health(self) -> dict:
        failed = self._open_failed
        return {
            "source": "device",
            "endpoint": self.label,
            "state": STATE_FAILED if failed else STATE_READY,
            "failure": "open_failed" if failed else None,
            "reconnects": self.reopens,
        }

    def frame_age(self) -> Optional[float]:
        return None if self._frame_ts is None else max(0.0, time.monotonic() - self._frame_ts)


def device_provider(device, capture_factory: Optional[Callable[[Any], Any]] = None) -> FrameProvider:
    """cv2 capture device provider (for the ATEM program via USB/HDMI capture).

    Backed by a :class:`DeviceGrabber` thread so every poll gets the *newest*
    frame rather than the next one queued in the driver buffer."""
    grabber = DeviceGrabber(device, capture_factory=capture_factory)

    def running() -> bool:
        if cv2 is None and capture_factory is None:
            return False
        if not grabber.running:
            grabber.start()
        return True

    def provide():
        return grabber.latest() if running() else None

    def packet() -> Optional[FramePacket]:
        return grabber.packet() if running() else None

    provide.close = grabber.stop    # type: ignore[attr-defined]
    provide.grabber = grabber       # type: ignore[attr-defined]
    provide.packet = packet         # type: ignore[attr-defined]
    provide.health = grabber.health  # type: ignore[attr-defined]
    return provide


def dir_provider(directory: str) -> FrameProvider:
    """Replay provider: iterate image files in a directory, looping."""
    from pathlib import Path

    files = sorted(Path(directory).glob("*.jpg")) + sorted(Path(directory).glob("*.png"))
    idx = {"i": 0}

    def provide():
        if not files or cv2 is None:
            return None
        path = files[idx["i"] % len(files)]
        idx["i"] += 1
        return cv2.imread(str(path))

    return provide


# Module-level singleton
frame_capture = FrameCaptureService()
