"""HTTP authentication policy shared by the camera HTTP clients.

PTZOptics cameras challenge with HTTP Digest (the church's Camera 1 answers
``WWW-Authenticate: Digest algorithm=SHA-256, qop="auth"``). Sending the
credentials as HTTP Basic is rejected with a 401 and puts the password on the
wire in clear text, so Digest is the default and nothing here downgrades to
Basic on its own: Basic is used only when the scheme is set to ``basic``.

``httpx.DigestAuth`` negotiates the algorithm the camera asks for (MD5, SHA,
SHA-256, SHA-512 and their ``-sess`` forms); the first 401 of that exchange is
the challenge, not a failure.
"""

from __future__ import annotations

from typing import Any, Literal, Optional

AuthScheme = Literal["digest", "basic", "none"]
AUTH_SCHEMES: tuple[str, ...] = ("digest", "basic", "none")
DEFAULT_AUTH_SCHEME: AuthScheme = "digest"


def build_http_auth(
    username: Optional[str], password: Optional[str], scheme: str = DEFAULT_AUTH_SCHEME
) -> Optional[Any]:
    """An ``httpx`` auth object for the camera, or None when it has no
    credentials or the scheme is ``none``."""
    scheme = (scheme or DEFAULT_AUTH_SCHEME).strip().lower()
    if scheme not in AUTH_SCHEMES:
        raise ValueError(f"unknown HTTP auth scheme {scheme!r} (one of: {', '.join(AUTH_SCHEMES)})")
    if scheme == "none" or not username:
        return None
    import httpx

    if scheme == "basic":
        return httpx.BasicAuth(username, password or "")
    return httpx.DigestAuth(username, password or "")
