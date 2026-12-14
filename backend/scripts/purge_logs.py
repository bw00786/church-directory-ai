"""Purge stale generated logs while retaining seven days of AI Director history."""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

backend_root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(backend_root))

from app.log_retention import prune_jsonl


def main() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    cutoff = datetime.now(timezone.utc) - timedelta(days=7)
    log_directories = (
        repo_root,
        repo_root / "backend",
        repo_root / "backend" / "logs",
        repo_root / "frontend",
        repo_root / "atem-bridge",
    )

    deleted_logs = 0
    for directory in log_directories:
        if not directory.exists():
            continue
        for log_path in directory.glob("*.log"):
            if log_path.is_file() and log_path.stat().st_mtime < cutoff.timestamp():
                log_path.unlink()
                deleted_logs += 1

    removed_cycles = prune_jsonl(
        backend_root / "data" / "ai_director_cycles.jsonl",
        retention_days=7,
    )
    print(
        f"Purged {deleted_logs} stale .log file(s) and "
        f"{removed_cycles} expired AI Director cycle record(s)."
    )


if __name__ == "__main__":
    main()
