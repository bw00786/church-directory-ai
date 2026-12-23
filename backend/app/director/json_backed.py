"""A JSON file read once, on first use, into an in-memory store.

Shared by the operator-editable stores that keep their entries in a small
JSON file (slide texts, learned slide texts, operator advance history). A
missing file is an empty store; an unreadable or malformed one is logged and
whatever was read before the fault is kept.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from app.logging_config import get_logger

logger = get_logger(__name__)


class LoadOnceJson:
    """Mixin. The class sets ``_path``, names the list its entries sit under
    (``_entries_key``) and takes each entry in ``_load_entry``. Call
    ``_ensure_loaded()`` under the store's own lock."""

    _path: Path
    _loaded: bool = False
    _entries_key: str = "items"
    _load_failure: str = "Could not read JSON store"

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            for entry in raw.get(self._entries_key, []):
                self._load_entry(entry)
        except (OSError, ValueError, KeyError, TypeError):
            logger.warning(self._load_failure, path=str(self._path), exc_info=True)

    def _load_entry(self, entry: Any) -> None:
        raise NotImplementedError
