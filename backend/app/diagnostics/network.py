"""Network probes run from the production PC.

Used when a livestream problem is detected (to tell a church-network failure
apart from an ATEM-only failure) and by the pre-service stream check. Every
probe is bounded by ``network_probe_timeout_seconds`` and never raises.

These run on the PC, not on the ATEM: a passing probe shows the church
network and the streaming server are fine, not that the ATEM can reach them.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
import sys
import time
from typing import Optional

from app.config import settings
from app.logging_config import get_logger

from .stream_health import NetworkProbe, NetworkSnapshot

logger = get_logger(__name__)

# RTMP, then RTMPS: the bridge reports only the ingest host, not the scheme.
INGEST_PORTS = (1935, 443)


def _timeout() -> float:
    return float(getattr(settings, "network_probe_timeout_seconds", 3.0))


def _ping_command(host: str, timeout_s: float) -> list[str]:
    ms = max(int(timeout_s * 1000), 100)
    if sys.platform.startswith("win"):
        return ["ping", "-n", "1", "-w", str(ms), host]
    if sys.platform == "darwin":
        return ["ping", "-c", "1", "-W", str(ms), host]
    return ["ping", "-c", "1", "-W", str(max(int(timeout_s), 1)), host]


async def ping(name: str, host: Optional[str], timeout_s: Optional[float] = None) -> NetworkProbe:
    """ICMP echo via the OS ``ping`` (no raw-socket privileges needed)."""
    if not host:
        return NetworkProbe(name, None, "not configured")
    timeout_s = timeout_s or _timeout()
    started = time.monotonic()
    try:
        proc = await asyncio.create_subprocess_exec(
            *_ping_command(host, timeout_s),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        code = await asyncio.wait_for(proc.wait(), timeout_s + 2)
    except asyncio.TimeoutError:
        with contextlib.suppress(Exception):
            proc.kill()
        return NetworkProbe(name, False, f"{host} did not answer")
    except Exception as exc:  # noqa: BLE001 - a failed probe is a finding
        return NetworkProbe(name, None, f"ping unavailable: {type(exc).__name__}")
    elapsed = (time.monotonic() - started) * 1000
    if code == 0:
        return NetworkProbe(name, True, f"{host} answered", round(elapsed, 1))
    return NetworkProbe(name, False, f"{host} did not answer")


async def resolve(name: str, host: str, timeout_s: Optional[float] = None) -> NetworkProbe:
    if not host:
        return NetworkProbe(name, None, "no host")
    started = time.monotonic()
    try:
        loop = asyncio.get_running_loop()
        infos = await asyncio.wait_for(
            loop.getaddrinfo(host, None, type=socket.SOCK_STREAM), timeout_s or _timeout()
        )
    except asyncio.TimeoutError:
        return NetworkProbe(name, False, f"lookup of {host} timed out")
    except OSError as exc:
        return NetworkProbe(name, False, f"cannot resolve {host}: {exc.strerror or type(exc).__name__}")
    elapsed = (time.monotonic() - started) * 1000
    address = infos[0][4][0] if infos else "?"
    return NetworkProbe(name, True, f"{host} -> {address}", round(elapsed, 1))


async def tcp_connect(name: str, host: str, ports=INGEST_PORTS, timeout_s: Optional[float] = None) -> NetworkProbe:
    """Open (and immediately close) a TCP connection to the first port that answers."""
    if not host:
        return NetworkProbe(name, None, "no streaming server configured")
    failures = []
    for port in ports:
        started = time.monotonic()
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout_s or _timeout())
        except asyncio.TimeoutError:
            failures.append(f"{port}: timed out")
            continue
        except OSError as exc:
            failures.append(f"{port}: {exc.strerror or type(exc).__name__}")
            continue
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()
        elapsed = (time.monotonic() - started) * 1000
        return NetworkProbe(name, True, f"{host}:{port} accepted a connection", round(elapsed, 1))
    return NetworkProbe(name, False, f"{host} unreachable ({'; '.join(failures)})")


async def probe_network(ingest_host: str = "", atem_ip: Optional[str] = None) -> NetworkSnapshot:
    """Run all probes concurrently."""
    gateway, dns, ingest, atem = await asyncio.gather(
        ping("gateway", getattr(settings, "network_gateway_ip", "") or None),
        resolve("dns", getattr(settings, "network_dns_probe_host", "www.google.com")),
        tcp_connect("ingest", ingest_host),
        ping("atem", atem_ip),
    )
    snapshot = NetworkSnapshot(gateway=gateway, dns=dns, ingest=ingest, atem=atem)
    logger.info("Network probe", **{k: v["ok"] for k, v in snapshot.as_dict().items()})
    return snapshot

