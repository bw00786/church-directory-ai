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

Failures are logged once when the category changes, never per poll. Nothing
here logs credentials, ``Authorization`` or ``WWW-Authenticate`` values.
"""

from __future__ import annotations

import contextlib
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple

from app.cameras.http_auth import build_http_auth
from app.logging_config import get_logger
from app.vision.endpoints import mask_url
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


def classify_response(
    resp: Any, decode: Callable[[bytes], Any] = decode_image
) -> Tuple[Any, Optional[str]]:
    """``(frame, None)`` for a usable image, else ``(None, failure_category)``."""
    status = resp.status_code
    if status in _STATUS_FAILURES:
        return None, _STATUS_FAILURES[status]
    if 300 <= status < 400:
        return None, "redirect_refused"
    if status != 200:
        return None, f"http_{status}"
    body = resp.content
    if not body:
        return None, "empty_response"
    mime = resp.headers.get("content-type", "").split(";")[0].strip().lower()
    if mime and not mime.startswith("image/"):
        return None, "invalid_mime"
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
        self._url = url
        self.endpoint = mask_url(url)
        self._auth = _as_auth(auth)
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

        try:
            return classify_response(self._http().get(self._url), self._decode)
        except httpx.TimeoutException:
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
