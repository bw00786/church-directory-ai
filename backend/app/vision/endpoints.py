"""Camera endpoint URLs: credential injection and masking.

A stream or snapshot URL may carry credentials (``rtsp://user:pw@host/1``).
The full URL is only ever handed to the capture backend; everything that is
logged, raised, published on the event bus or shown by an API goes through
:func:`mask_url` first.
"""

from __future__ import annotations

from typing import Optional
from urllib.parse import quote, urlsplit, urlunsplit

MASKED_ENDPOINT = "<unparseable endpoint>"


def _host_port(parts) -> str:
    host = parts.hostname or ""
    if ":" in host:  # IPv6 literal
        host = f"[{host}]"
    return f"{host}:{parts.port}" if parts.port else host


def mask_url(url: Optional[str]) -> Optional[str]:
    """``scheme://host[:port]/path`` with the userinfo, query and fragment removed.

    A password written into a URL without percent-encoding can contain ``/``,
    ``?`` or ``#``, which moves part of it into what parses as the host, path
    or query. Any ``@`` outside the userinfo is the sign of that, and then no
    part of the URL is shown: a wrong guess would print a piece of the secret.
    """
    if not url:
        return None
    try:
        parts = urlsplit(str(url))
        if (
            not parts.scheme
            or not parts.hostname
            or "@" in parts.path + parts.query + parts.fragment
        ):
            return MASKED_ENDPOINT
        return urlunsplit((parts.scheme, _host_port(parts), parts.path, "", ""))
    except ValueError:
        return MASKED_ENDPOINT


def with_credentials(url: str, username: Optional[str], password: Optional[str]) -> str:
    """``url`` with ``username:password@`` added, percent-encoded.

    Credentials already present in the URL win; without a username the URL is
    returned unchanged. The result must not be logged (see :func:`mask_url`).
    """
    if not username:
        return url
    parts = urlsplit(url)
    if parts.username or not parts.hostname:
        return url
    userinfo = quote(username, safe="")
    if password:
        userinfo += ":" + quote(password, safe="")
    return urlunsplit(
        (parts.scheme, f"{userinfo}@{_host_port(parts)}", parts.path, parts.query, parts.fragment)
    )
