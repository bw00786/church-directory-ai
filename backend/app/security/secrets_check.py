"""Placeholder-secret detection (pure; the integrator decides what to do).

``placeholder_secret_problems(settings)`` returns human-readable problems for
secrets still at their shipped/vendor defaults. No I/O, no logging.
"""

from __future__ import annotations

import re
from typing import Any

from app.security.auth import is_loopback_host

# The shipped placeholder, named here so startup can refuse it; not a credential.
PLACEHOLDER_POSTGRES_PASSWORD = "changeme"  # nosec B105
PLACEHOLDER_SECRET_KEY_MARKERS = ("change", "your-secret")
# Factory credentials PTZOptics ships on its cameras.
PTZOPTICS_DEFAULT_PASSWORDS = frozenset({"smgadmin", "admin"})
# Secrets the app authenticates with. ``KEY=      # explanation`` in a .env
# loads the explanation as the value (python-dotenv only strips a comment that
# follows a value), which turns a public sentence into a working credential.
SECRET_SETTINGS = ("api_key", "api_admin_key", "secret_key", "postgres_password", "camera_1_password")
# "#" then a space is a comment however short it is ("# changeme"). A value
# that starts with "#" and no space ("#1Church") can be a real secret and is
# left alone.
_COMMENT_AS_VALUE = re.compile(r"^#\s")


def comment_as_secret_problems(settings: Any) -> list[str]:
    """Secrets whose value is a .env comment rather than a secret."""
    problems = []
    for name in SECRET_SETTINGS:
        value = getattr(settings, name, None)
        if isinstance(value, str) and _COMMENT_AS_VALUE.match(value.strip()):
            problems.append(
                f"{name.upper()} holds a .env comment, not a secret; put the comment on its own "
                "line and set a real value"
            )
    return problems


def placeholder_secret_problems(settings: Any) -> list[str]:
    """Flag secrets that are empty, a .env comment, or still at a well-known
    placeholder value."""
    problems: list[str] = comment_as_secret_problems(settings)

    if settings.postgres_password == PLACEHOLDER_POSTGRES_PASSWORD:
        problems.append("POSTGRES_PASSWORD is the placeholder 'changeme'")

    secret_key = (settings.secret_key or "").lower()
    if not secret_key or any(marker in secret_key for marker in PLACEHOLDER_SECRET_KEY_MARKERS):
        problems.append("SECRET_KEY is empty or still the placeholder from .env.example")

    camera_password = settings.camera_1_password
    if camera_password and camera_password.lower() in PTZOPTICS_DEFAULT_PASSWORDS:
        problems.append("CAMERA_1_PASSWORD is a PTZOptics factory default; change it on the camera and in .env")

    return problems + _missing_api_key_problems(settings)


def _missing_api_key_problems(settings: Any) -> list[str]:
    """Serving the LAN with authentication on but no key set."""
    if not settings.api_auth_enabled or settings.api_key or settings.api_admin_key:
        return []
    if is_loopback_host(settings.api_host):
        return []
    return [f"API_KEY and API_ADMIN_KEY are empty while API_HOST={settings.api_host} is not loopback"]
