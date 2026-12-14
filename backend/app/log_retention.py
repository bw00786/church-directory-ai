"""Shared, process-safe retention helpers for append-only JSONL logs."""

from __future__ import annotations

import json
import os
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator, Optional

_thread_lock = threading.Lock()


@contextmanager
def process_file_lock(path: Path) -> Iterator[None]:
    """Serialize access across threads and processes using a sidecar lock file."""
    lock_path = path.with_name(path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with _thread_lock, lock_path.open("a+b") as lock_file:
        lock_file.seek(0, os.SEEK_END)
        if lock_file.tell() == 0:
            lock_file.write(b"\0")
            lock_file.flush()
        lock_file.seek(0)

        if os.name == "nt":
            import msvcrt

            while True:
                try:
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(0.05)
            try:
                yield
            finally:
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _is_expired_record(line: str, cutoff: datetime) -> bool:
    try:
        record = json.loads(line)
        raw_timestamp = record["ts"]
        if not isinstance(raw_timestamp, str):
            return False
        timestamp = datetime.fromisoformat(raw_timestamp.replace("Z", "+00:00"))
    except (AttributeError, json.JSONDecodeError, KeyError, TypeError, ValueError):
        return False
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    return timestamp.astimezone(timezone.utc) < cutoff


def prune_jsonl(
    path: Path, retention_days: int = 7, now: Optional[datetime] = None
) -> int:
    """Remove timestamped JSONL records older than the retention window."""
    if retention_days < 1:
        raise ValueError("retention_days must be at least 1")
    current_time = now or datetime.now(timezone.utc)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)
    cutoff = current_time.astimezone(timezone.utc) - timedelta(days=retention_days)

    with process_file_lock(path):
        if not path.exists():
            return 0

        temporary_path = path.with_name(path.name + ".tmp")
        removed = 0
        try:
            with path.open("r", encoding="utf-8") as source, temporary_path.open(
                "w", encoding="utf-8", newline=""
            ) as destination:
                for line in source:
                    if _is_expired_record(line, cutoff):
                        removed += 1
                    else:
                        destination.write(line)
                destination.flush()
                os.fsync(destination.fileno())

            if removed:
                temporary_path.replace(path)
            else:
                temporary_path.unlink()
        finally:
            if temporary_path.exists():
                temporary_path.unlink()
        return removed
