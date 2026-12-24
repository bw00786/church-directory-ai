"""Run the read-only pre-service check against a running backend and print it.

It asks the backend two questions and changes nothing: ``GET /health/ready``
(what is working, what the room can do) and ``GET /system/preflight`` (the
evidence behind each answer). No camera is moved, nothing is cut, the stream
is not started or stopped, no mixer setting or slide is changed.

Usage (from backend/, with the backend running):
    python scripts/preflight.py                  # http://127.0.0.1:8000
    python scripts/preflight.py --deep           # also one short test inference
    python scripts/preflight.py --json > preflight.json

The API key is read from the environment (``API_KEY`` by default, or the
variable named with ``--key-env``). It is never taken from the command line
and never printed. On a loopback backend with no keys configured none is
needed.

Exit code: 0 everything passed, 1 warnings only, 2 a required check failed,
3 the backend could not be asked.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Optional

import httpx

EXIT = {"pass": 0, "warn": 1, "fail": 2}
UNREACHABLE = 3
MARK = {"pass": "PASS", "warn": "WARN", "fail": "FAIL", "skip": "skip"}


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Read-only pre-service check of the Church Production Director."
    )
    parser.add_argument("--url", default="http://127.0.0.1:8000", help="backend base URL")
    parser.add_argument(
        "--deep", action="store_true", help="also run one short inference on the director's model"
    )
    parser.add_argument("--json", action="store_true", help="print the raw answers as JSON")
    parser.add_argument(
        "--key-env", default="API_KEY", help="environment variable holding the API key"
    )
    parser.add_argument(
        "--timeout", type=float, default=120.0, help="seconds to wait for the backend"
    )
    return parser.parse_args(argv)


def fetch(args: argparse.Namespace, transport: Optional[httpx.BaseTransport] = None) -> dict:
    """Both answers, or ``{"error": ...}`` naming what went wrong (never the key)."""
    key = os.environ.get(args.key_env, "").strip()
    try:
        with httpx.Client(
            base_url=args.url.rstrip("/"), timeout=args.timeout, transport=transport
        ) as client:
            # Readiness is public: the key goes only where it is needed.
            ready = client.get("/health/ready")
            preflight = client.get(
                "/system/preflight",
                params={"deep": str(args.deep).lower()},
                headers={"X-API-Key": key} if key else {},
            )
    except httpx.HTTPError as error:
        return {"error": f"the backend at {args.url} did not answer ({type(error).__name__})"}
    if preflight.status_code in (401, 403):
        return {
            "error": f"the backend refused the API key (HTTP {preflight.status_code}); set {args.key_env}"
        }
    if preflight.status_code != 200 or ready.status_code != 200:
        return {
            "error": f"unexpected answer (ready HTTP {ready.status_code}, preflight HTTP {preflight.status_code})"
        }
    try:
        answers = {"ready": ready.json(), "preflight": preflight.json()}
    except ValueError:
        return {"error": f"{args.url} answered, but not as the Church Production Director does"}
    if not all(isinstance(answer, dict) for answer in answers.values()):
        return {"error": f"{args.url} answered, but not as the Church Production Director does"}
    return answers


def _capability_lines(ready: dict) -> list[str]:
    lines = ["", "What the room can do"]
    for capability in (ready.get("capabilities") or {}).values():
        because = f"  ({capability['detail']})" if capability.get("detail") else ""
        lines.append(f"  {capability['state']:<12} {capability['label']}{because}")
    return lines


def _check_lines(preflight: dict) -> list[str]:
    lines = ["", "Checks"]
    group = None
    for check in preflight.get("checks", []):
        if check["group"] != group:
            group = check["group"]
            lines.append(f"  [{group}]")
        optional = "" if check.get("required", True) else " (optional)"
        lines.append(
            f"    {MARK.get(check['status'], check['status']):<5} {check['label']}{optional}: {check['detail']}"
        )
    return lines


def render(answers: dict) -> str:
    ready, preflight = answers["ready"], answers["preflight"]
    lines = [
        f"Church Production Director {preflight.get('version', '')} - pre-service check (read-only)",
        f"Readiness: {ready.get('status')}    Preflight: {preflight.get('status')}",
    ]
    for blocker in ready.get("blocking") or []:
        lines.append(f"  not ready because: {blocker['component']} {blocker['reason']}")
    if ready.get("mock"):
        lines.append(f"  MOCK in use (not the real equipment): {', '.join(ready['mock'])}")
    lines += _capability_lines(ready)
    lines += _check_lines(preflight)
    summary = preflight.get("summary") or {}
    lines += [
        "",
        "  ".join(f"{word}: {summary.get(word, 0)}" for word in ("pass", "warn", "fail", "skip")),
    ]
    lines.append("Nothing was changed: " + "; ".join(preflight.get("nothing_changed", [])) + ".")
    if preflight.get("traffic"):
        lines.append("What it sent: " + "; ".join(preflight["traffic"]) + ".")
    return "\n".join(lines)


def main(
    argv: Optional[list[str]] = None,
    transport: Optional[httpx.BaseTransport] = None,
    out: Any = None,
) -> int:
    out = out or sys.stdout
    args = parse_args(argv)
    answers = fetch(args, transport)
    if "error" in answers:
        print(answers["error"], file=out)
        return UNREACHABLE
    print(json.dumps(answers, indent=2) if args.json else render(answers), file=out)
    return exit_code(answers)


def exit_code(answers: dict) -> int:
    """The preflight's verdict, and never better than "failed" while the
    system itself says it is not ready (an older backend's check does not
    include that)."""
    code = EXIT.get(answers["preflight"].get("status"), EXIT["fail"])
    if answers["ready"].get("status") == "not_ready":
        code = max(code, EXIT["fail"])
    return code


if __name__ == "__main__":
    raise SystemExit(main())
