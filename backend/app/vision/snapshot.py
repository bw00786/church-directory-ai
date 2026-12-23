"""Authenticated HTTP still-frame provider (PTZOptics ``snapshot.jpg``).

One persistent ``httpx.Client`` per camera, HTTP Digest by default (see
``app.cameras.http_auth``), a bounded timeout and no redirects, so the
credentials can never follow a redirect to another origin.

Every response is classified, and only a decoded image counts as a frame:

- ``auth_failed`` / ``forbidden``  the final answer was 401/407/403. The first
  401 of a Digest exchange is the challenge and is handled inside httpx; it
  never reaches this code. Rejected credentials are not retried every poll:
  the provider backs off (30 s doubling to 5 min) so a wrong password cannot
  hammer or lock the camera. There is no fallback to Basic.
- ``not_found``, ``redirect_refused``, ``http_<status>``
- ``timeout``, ``unreachable``     transport errors; the connection is dropped
  and the next poll reconnects.
- ``empty_response``               200 with a zero-byte body (seen on the
  church's Camera 1). Rejected before any decoding is attempted.
- ``invalid_mime``                 a body that says it is not an image
- ``invalid_image``                bytes that do not decode to a BGR frame
- ``too_large``                    a body over 16 MiB, or an image header that
  declares more than 64 megapixels. The body is read in pieces and dropped at
  the limit, and an oversized image is refused before it is decoded.

Credentials written into the URL (``http://user:pw@host/...``) are taken out
before the request and used as authentication with the configured scheme, so
they are neither sent as Basic nor printed by the HTTP client's request log.

Failures are logged once when the category changes, never per poll. Nothing
here logs credentials, ``Authorization`` or ``WWW-Authenticate`` values.
"""

from __future__ import annotations

import contextlib
import struct
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple

from app.cameras.http_auth import build_http_auth
from app.logging_config import get_logger
from app.vision.endpoints import mask_url, split_credentials
from app.vision.input_states import (
    STATE_AUTH_FAILED,
    STATE_CONNECTING,
    STATE_EMPTY_RESPONSE,
    STATE_FAILED,
    STATE_READY,
)
from app.vision.stream_capture import Backoff, frame_size

logger = get_logger(__name__)

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None  # type: ignore

try:
    import cv2
except ImportError:  # pragma: no cover
    cv2 = None  # type: ignore

AUTH_COOLDOWN_INITIAL_SECONDS = 30.0
AUTH_COOLDOWN_MAX_SECONDS = 300.0
MAX_SNAPSHOT_BYTES = 16 * 1024 * 1024
MAX_SNAPSHOT_PIXELS = 64_000_000
TOTAL_TIMEOUT_FACTOR = 3.0  # a whole response may take this many per-operation timeouts
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# JPEG start-of-frame markers (they carry the image size); C4, C8 and CC are not frames.
_JPEG_FRAME_MARKERS = frozenset(range(0xC0, 0xD0)) - {0xC4, 0xC8, 0xCC}
_JPEG_STANDALONE_MARKERS = frozenset(range(0xD0, 0xDA)) | {0x01}

_STATUS_FAILURES = {401: "auth_failed", 407: "auth_failed", 403: "forbidden", 404: "not_found"}
_AUTH_FAILURES = frozenset({"auth_failed", "forbidden"})
_FAILURE_STATES = {
    "auth_failed": STATE_AUTH_FAILED,
    "forbidden": STATE_AUTH_FAILED,
    "empty_response": STATE_EMPTY_RESPONSE,
}


def decode_image(body: bytes):
    """Decode image bytes to a BGR frame, or None when they are not an image."""
    if np is None or cv2 is None or not body:
        return None
    try:
        frame = cv2.imdecode(np.frombuffer(body, dtype=np.uint8), cv2.IMREAD_COLOR)
    except Exception:  # noqa: BLE001 - cv2 raises on some malformed buffers
        return None
    return frame if frame_size(frame) is not None else None


def image_dimensions(body: bytes) -> Optional[Tuple[int, int]]:
    """``(width, height)`` from a PNG or JPEG header; None for anything else."""
    if body[:8] == _PNG_SIGNATURE and len(body) >= 24:
        width, height = struct.unpack(">II", body[16:24])
        return width, height
    if body[:2] == b"\xff\xd8":
        return _jpeg_dimensions(body)
    return None


def _jpeg_dimensions(body: bytes) -> Optional[Tuple[int, int]]:
    position = 2
    while position + 9 <= len(body) and body[position] == 0xFF:
        marker = body[position + 1]
        if marker in _JPEG_FRAME_MARKERS:
            height, width = struct.unpack(">HH", body[position + 5 : position + 9])
            return width, height
        if marker == 0xFF:  # fill byte before a marker
            position += 1
        elif marker in _JPEG_STANDALONE_MARKERS:
            position += 2
        else:
            position += 2 + int.from_bytes(body[position + 2 : position + 4], "big")
    return None


def _oversized(body: bytes) -> bool:
    size = image_dimensions(body)
    return size is not None and size[0] * size[1] > MAX_SNAPSHOT_PIXELS


def read_capped(
    resp: Any,
    limit: int = MAX_SNAPSHOT_BYTES,
    deadline: Optional[float] = None,
    clock: Callable[[], float] = time.monotonic,
) -> Optional[bytes]:
    """The response body, or None when it is larger than ``limit``. Raises
    TimeoutError when the body is still arriving after ``deadline``."""
    declared = resp.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        return None
    chunks, size = [], 0
    for chunk in resp.iter_bytes():
        size += len(chunk)
        if size > limit:
            return None
        if deadline is not None and clock() > deadline:
            raise TimeoutError("snapshot body took too long")
        chunks.append(chunk)
    return b"".join(chunks)


def _status_failure(status: int) -> Optional[str]:
    if status in _STATUS_FAILURES:
        return _STATUS_FAILURES[status]
    if 300 <= status < 400:
        return "redirect_refused"
    return None if status == 200 else f"http_{status}"


def classify_response(
    resp: Any,
    decode: Callable[[bytes], Any] = decode_image,
    read: Callable[[Any], Optional[bytes]] = read_capped,
) -> Tuple[Any, Optional[str]]:
    """``(frame, None)`` for a usable image, else ``(None, failure_category)``."""
    failure = _status_failure(resp.status_code)
    if failure is not None:
        return None, failure
    body = read(resp)
    if body is None:
        return None, "too_large"
    if not body:
        return None, "empty_response"
    mime = resp.headers.get("content-type", "").split(";")[0].strip().lower()
    if mime and not mime.startswith("image/"):
        return None, "invalid_mime"
    if _oversized(body):
        return None, "too_large"
    frame = decode(body)
    return (frame, None) if frame is not None else (None, "invalid_image")


def _as_auth(auth: Any) -> Any:
    """A ``(username, password)`` pair becomes Digest auth; an httpx auth object is used as is."""
    if isinstance(auth, (tuple, list)):
        username, password = (list(auth) + [None, None])[:2]
        return build_http_auth(username, password)
    return auth


class SnapshotSource:
    """Callable frame provider for one camera's still-image URL.

    Calling it fetches one frame (or None); ``health()`` says why there is no
    frame; ``close()`` drops the connection. Built by :func:`snapshot_provider`.
    """

    def __init__(
        self,
        url: str,
        auth: Any = None,
        transport: Any = None,
        *,
        timeout: float = 3.0,
        decode: Callable[[bytes], Any] = decode_image,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._url, url_username, url_password = split_credentials(url)
        self.endpoint = mask_url(url)
        self._auth = _as_auth(auth)
        if self._auth is None and url_username:
            self._auth = build_http_auth(url_username, url_password)
        self._transport = transport
        self._timeout = timeout
        self._decode = decode
        self._clock = clock
        self._lock = threading.Lock()  # guards the client; never held across a request
        self._client: Any = None
        self._cooldown = Backoff(AUTH_COOLDOWN_INITIAL_SECONDS, AUTH_COOLDOWN_MAX_SECONDS)
        self._blocked_until = 0.0
        self._failure: Optional[str] = None
        self._state = STATE_CONNECTING
        self._failures = 0

    def __call__(self):
        if self._clock() < self._blocked_until:
            return None  # credentials were rejected: wait out the cooldown
        frame, category = self._fetch()
        if category is None:
            self._succeed()
        else:
            self._fail(category)
        return frame

    def close(self) -> None:
        with self._lock:
            current, self._client = self._client, None
        if current is not None:
            with contextlib.suppress(Exception):
                current.close()

    def health(self) -> dict:
        retry = self._blocked_until - self._clock()
        return {
            "source": "snapshot",
            "endpoint": self.endpoint,
            "state": self._state,
            "failure": self._failure,
            "last_error": self._failure,
            "reconnects": self._failures,
            "next_retry_seconds": round(retry, 1) if retry > 0 else None,
        }

    def _http(self):
        import httpx

        with self._lock:
            if self._client is None:
                options: Dict[str, Any] = {"timeout": self._timeout, "follow_redirects": False}
                if self._auth is not None:
                    options["auth"] = self._auth
                if self._transport is not None:
                    options["transport"] = self._transport
                self._client = httpx.Client(**options)
            return self._client

    def _fetch(self) -> Tuple[Any, Optional[str]]:
        """One request -> ``(frame, failure_category)``."""
        import httpx

        deadline = self._clock() + self._timeout * TOTAL_TIMEOUT_FACTOR
        try:
            with self._http().stream("GET", self._url) as resp:
                return classify_response(
                    resp,
                    self._decode,
                    lambda r: read_capped(r, deadline=deadline, clock=self._clock),
                )
        except (httpx.TimeoutException, TimeoutError):
            category = "timeout"
        except Exception:  # noqa: BLE001 - any transport error: drop the connection and retry later
            category = "unreachable"
        self.close()  # the connection may be broken; the next poll reconnects
        return None, category

    def _succeed(self) -> None:
        if self._failure is not None:
            logger.info(
                "Camera snapshot recovered", endpoint=self.endpoint, recovered_from=self._failure
            )
        self._failure = None
        self._state = STATE_READY
        self._blocked_until = 0.0
        self._cooldown.reset()

    def _fail(self, category: str) -> None:
        self._failures += 1
        if category in _AUTH_FAILURES:
            self._blocked_until = self._clock() + self._cooldown.next()
        if category != self._failure:
            logger.warning("Camera snapshot unusable", endpoint=self.endpoint, failure=category)
        self._failure = category
        self._state = _FAILURE_STATES.get(category, STATE_FAILED)


def snapshot_provider(
    url: str, auth: Any = None, transport: Any = None, **options: Any
) -> SnapshotSource:
    """PTZOptics HTTP snapshot.jpg provider with one persistent connection.

    ``auth`` is None, a ``(username, password)`` pair (sent as HTTP Digest) or
    an ``httpx`` auth object from :func:`app.cameras.http_auth.build_http_auth`.
    ``options`` are the keyword arguments of :class:`SnapshotSource`.
    """
    return SnapshotSource(url, auth, transport, **options)
