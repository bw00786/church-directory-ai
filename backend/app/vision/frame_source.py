"""Frame source abstractions for vision input.

cv2 ``VideoCapture`` open/read calls block (a read lasts a frame interval), so
USB and file sources run them on the ``capture`` thread pool. RTSP is different:
each camera's stream has one supervised owner (``app.vision.stream_capture``)
and :class:`RTSPSource` only reads the frame that owner last published.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import Any

try:
    import cv2
except ImportError:  # pragma: no cover
    cv2 = None  # type: ignore

from app.config import settings
from app.logging_config import get_logger

from .endpoints import mask_url
from .executors import run_in
from .models import FrameMetadata, VideoSourceType
from .stream_capture import rtsp_capture_factory, stream_registry

logger = get_logger(__name__)


class VideoSource(ABC):
    def __init__(self, camera_id: int, source_name: str):
        self.camera_id = camera_id
        self.source_name = source_name
        self.metadata = None

    @abstractmethod
    async def connect(self) -> None:
        raise NotImplementedError

    @abstractmethod
    async def disconnect(self) -> None:
        raise NotImplementedError

    @abstractmethod
    async def get_frame(self) -> tuple[Any | None, FrameMetadata | None]:
        raise NotImplementedError

    def get_metadata(self) -> dict[str, Any]:
        return {
            "camera_id": self.camera_id,
            "source": self.source_name,
        }


class RTSPSource(VideoSource):
    """A camera's RTSP stream, read through its shared owner.

    The stream is opened once per camera by ``app.vision.stream_capture`` and
    shared with every other reader (the named ``camera_<id>`` vision input),
    so this never creates a capture of its own. ``get_frame`` returns each
    published frame at most once and nothing when the stream has no fresh
    frame; an unreachable camera is retried in the background instead of
    failing ``connect``.
    """

    def __init__(self, camera_id: int, rtsp_url: str, *, sample_hz: float = 0.0, registry=None):
        super().__init__(camera_id, VideoSourceType.RTSP.value)
        self.rtsp_url = rtsp_url
        self.endpoint = mask_url(rtsp_url)
        self._sample_hz = sample_hz
        self._registry = stream_registry if registry is None else registry
        self._owner = None
        self._last_key: tuple[int, int] | None = None

    async def connect(self) -> None:
        if self._owner is not None:
            return
        if cv2 is None:
            raise RuntimeError("opencv-python is required for RTSP sources")
        # Off the event loop: the registry can be waiting on a stream that is stopping.
        self._owner = await run_in(
            "capture",
            self._registry.acquire,
            self.rtsp_url,
            publish_hz=self._sample_hz,
            capture_factory=rtsp_capture_factory(settings.vision_rtsp_timeout_ms),
        )

    async def disconnect(self) -> None:
        """Release the stream. A worker that will not stop is reported, not
        raised: the caller is shutting down and has other sources to release;
        the stream's status shows ``worker_blocked``."""
        owner, self._owner = self._owner, None
        if owner is not None and not await run_in("capture", self._registry.release, owner):
            logger.error("RTSP stream did not stop cleanly", endpoint=self.endpoint, camera_id=self.camera_id)

    async def get_frame(self) -> tuple[Any | None, FrameMetadata | None]:
        if self._owner is None:
            return None, None
        self._owner.ensure_running()
        packet = self._owner.latest()
        if packet is None:
            return None, None
        key = (packet.generation, packet.sequence)
        age = packet.age()
        if key == self._last_key or age >= settings.vision_stall_seconds:
            return None, None
        self._last_key = key
        metadata = FrameMetadata(
            camera_id=self.camera_id,
            source=self.source_name,
            timestamp=datetime.now(timezone.utc).replace(tzinfo=None).timestamp() - age,
            width=packet.width,
            height=packet.height,
        )
        return packet.frame, metadata


class USBSource(VideoSource):
    def __init__(self, camera_id: int, device_index: int = 0):
        super().__init__(camera_id, VideoSourceType.USB.value)
        self.device_index = device_index
        self.capture = None

    async def connect(self) -> None:
        if cv2 is None:
            raise RuntimeError("opencv-python is required for USB sources")
        self.capture = await run_in("capture", cv2.VideoCapture, self.device_index)
        if not self.capture.isOpened():
            raise ConnectionError(f"Unable to open USB video source {self.device_index}")

    async def disconnect(self) -> None:
        if self.capture is not None:
            self.capture.release()
            self.capture = None

    async def get_frame(self) -> tuple[Any | None, FrameMetadata | None]:
        if self.capture is None:
            return None, None
        ret, frame = await run_in("capture", self.capture.read)
        if not ret:
            return None, None
        height, width = frame.shape[:2]
        metadata = FrameMetadata(
            camera_id=self.camera_id,
            source=self.source_name,
            timestamp=datetime.utcnow().timestamp(),
            width=width,
            height=height,
        )
        return frame, metadata


class FileSource(VideoSource):
    def __init__(self, camera_id: int, file_path: str):
        super().__init__(camera_id, VideoSourceType.FILE.value)
        self.file_path = file_path
        self.capture = None

    async def connect(self) -> None:
        if cv2 is None:
            raise RuntimeError("opencv-python is required for file sources")
        self.capture = await run_in("capture", cv2.VideoCapture, self.file_path)
        if not self.capture.isOpened():
            raise FileNotFoundError(f"Unable to open video file: {self.file_path}")

    async def disconnect(self) -> None:
        if self.capture is not None:
            self.capture.release()
            self.capture = None

    async def get_frame(self) -> tuple[Any | None, FrameMetadata | None]:
        if self.capture is None:
            return None, None
        ret, frame = await run_in("capture", self.capture.read)
        if not ret:
            self.capture.set(cv2.CAP_PROP_POS_FRAMES, 0)
            return None, None
        height, width = frame.shape[:2]
        metadata = FrameMetadata(
            camera_id=self.camera_id,
            source=self.source_name,
            timestamp=datetime.utcnow().timestamp(),
            width=width,
            height=height,
        )
        return frame, metadata


class TestPatternSource(VideoSource):
    def __init__(self, camera_id: int, width: int = 640, height: int = 360):
        super().__init__(camera_id, VideoSourceType.TEST_PATTERN.value)
        self.width = width
        self.height = height
        self.frame_count = 0

    async def connect(self) -> None:
        self.frame_count = 0

    async def disconnect(self) -> None:
        pass

    async def get_frame(self) -> tuple[Any | None, FrameMetadata | None]:
        if cv2 is None:
            raise RuntimeError("opencv-python is required for test pattern source")
        import numpy as np

        frame = 255 * np.ones((self.height, self.width, 3), dtype='uint8')
        color = (100, 150, 200)
        cv2.putText(
            frame,
            f"Camera {self.camera_id}",
            (20, 40),
            cv2.FONT_HERSHEY_SIMPLEX,
            1.0,
            color,
            2,
        )
        metadata = FrameMetadata(
            camera_id=self.camera_id,
            source=self.source_name,
            timestamp=datetime.utcnow().timestamp(),
            width=self.width,
            height=self.height,
        )
        self.frame_count += 1
        return frame, metadata
