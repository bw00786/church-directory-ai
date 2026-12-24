"""Discover the ATEM switcher's current IP on the LAN.

The ATEM takes a DHCP address, so it changes each time it's power-cycled.
This resolver sweeps the configured subnets (ping to populate ARP) and
identifies the ATEM by its MAC OUI (Blackmagic = 7c:2e:0d), caching the result
and re-scanning when the cached address stops answering. No .env edit or
backend restart needed between Sundays.
"""

from __future__ import annotations

import asyncio
import ipaddress
import subprocess
from typing import Optional

from app.config import settings
from app.logging_config import get_logger

logger = get_logger(__name__)


# How the address in use was established, strongest first.
MATCH_EXACT_MAC = "exact_mac"  # the configured MAC answered at this address
MATCH_OUI = "oui_prefix"  # the only device with the maker's prefix; not proof of identity
MATCH_CONFIGURED = "configured"  # ATEM_IP as written, not verified by the resolver
MATCH_CACHED = "cached"  # an earlier scan's result
MATCH_AMBIGUOUS = "ambiguous"  # several devices share the prefix: none chosen
MATCH_NONE = "none"

_CONFIDENCE = {
    MATCH_EXACT_MAC: "high",
    MATCH_OUI: "low",
    MATCH_CONFIGURED: "unverified",
    MATCH_CACHED: "unverified",
    MATCH_AMBIGUOUS: "none",
    MATCH_NONE: "none",
}


def _normal_mac(mac: str) -> str:
    """Lower case, colons, two digits an octet: macOS prints ``7c:2e:d:0:0:2``
    for ``7c:2e:0d:00:00:02``, which would match neither a MAC nor an OUI."""
    octets = (mac or "").strip().lower().replace("-", ":").split(":")
    return ":".join(octet.zfill(2) if octet else octet for octet in octets)


def _arp_rows(output: str) -> dict[str, str]:
    """``{ip: mac}`` from ``arp -a`` on Windows (``10.0.0.5  aa-bb-..``) or on
    macOS/Linux (``? (10.0.0.5) at aa:bb:.. on en0``)."""
    table: dict[str, str] = {}
    for line in output.splitlines():
        tokens = [word.strip("()") for word in line.split()]
        ip = next(filter(_is_ipv4, tokens), None)
        mac = next(filter(_is_mac, tokens), None)
        if ip and mac:
            table[ip] = _normal_mac(mac)
    return table


def _is_ipv4(token: str) -> bool:
    try:
        return ipaddress.ip_address(token).version == 4
    except ValueError:
        return False


def _is_mac(token: str) -> bool:
    parts = _normal_mac(token).split(":")
    return len(parts) == 6 and all(0 < len(part) <= 2 and _is_hex(part) for part in parts)


def _is_hex(text: str) -> bool:
    try:
        int(text, 16)
    except ValueError:
        return False
    return True


class AtemResolver:
    """Resolves and caches the ATEM IP; re-resolves on failure.

    A maker's MAC prefix says "a Blackmagic device", not "this switcher". With
    ``ATEM_RESOLVE_MAC`` set the match is exact; without it a prefix match is
    used only when exactly one device on the configured subnets has it. Two or
    more is ambiguous: none is chosen, and the candidates are reported.
    """

    def __init__(self) -> None:
        self._resolved: Optional[str] = None
        self._lock = asyncio.Lock()
        self._match = MATCH_NONE
        self._candidates: list[dict] = []
        self._scanned = False

    def _subnets(self) -> list[str]:
        raw = settings.atem_resolve_subnets.strip()
        if not raw:
            return []
        return [s.strip() for s in raw.split(",") if s.strip()]

    def _networks(self) -> list:
        networks = []
        for subnet in self._subnets():
            try:
                networks.append(ipaddress.ip_network(f"{subnet}.0/24", strict=False))
            except ValueError:
                logger.warning("Invalid ATEM resolve subnet", subnet=subnet)
        return networks

    def _matches(self, mac: str) -> bool:
        mac = _normal_mac(mac)
        configured = _normal_mac(settings.atem_resolve_mac)
        if configured:
            return mac == configured
        return mac.startswith(_normal_mac(settings.atem_resolve_oui))

    def _arp_table(self) -> dict[str, str]:
        try:
            # A fixed command with no caller-supplied argument.
            output = subprocess.run(  # nosec B603 B607
                ["arp", "-a"], capture_output=True, text=True, timeout=15
            ).stdout
        except Exception:
            return {}
        return _arp_rows(output)

    async def _ping_sweep(self) -> None:
        from app.diagnostics.network import _ping_command

        hosts = [str(host) for network in self._networks() for host in network.hosts()]
        timeout_s = settings.atem_resolve_ping_timeout_ms / 1000.0
        # Ping concurrently in bounded batches to populate the ARP cache fast.
        semaphore = asyncio.Semaphore(64)

        async def _ping(ip: str) -> None:
            async with semaphore:
                proc = await asyncio.create_subprocess_exec(
                    *_ping_command(ip, timeout_s),
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await proc.wait()

        await asyncio.gather(*(_ping(host) for host in hosts), return_exceptions=True)

    def _on_subnets(self, ip: str) -> bool:
        """Only addresses on the configured subnets count: the ARP table also
        lists whatever else this machine has talked to."""
        networks = self._networks()
        if not networks:
            return True
        try:
            address = ipaddress.ip_address(ip)
        except ValueError:
            return False
        return any(address in network for network in networks)

    async def _scan(self) -> Optional[str]:
        """Read-only: ping the configured subnets, then read the ARP table."""
        await self._ping_sweep()
        table = await asyncio.to_thread(self._arp_table)  # arp can take seconds
        found = sorted(
            (ip, mac) for ip, mac in table.items() if self._matches(mac) and self._on_subnets(ip)
        )
        self._scanned = True
        self._candidates = [{"ip": ip, "mac": mac} for ip, mac in found]
        if not found:
            self._match = MATCH_NONE
            return None
        if len(found) > 1:
            self._match = MATCH_AMBIGUOUS
            logger.warning(
                "Several devices match the ATEM's MAC prefix; none chosen. "
                "Set ATEM_RESOLVE_MAC to the switcher's own MAC address.",
                candidates=len(found),
            )
            return None
        ip, mac = found[0]
        self._match = MATCH_EXACT_MAC if _normal_mac(settings.atem_resolve_mac) else MATCH_OUI
        logger.info("ATEM resolver found switcher", ip=ip, mac=mac, match=self._match)
        return ip

    async def resolve(self, *, force: bool = False) -> Optional[str]:
        """Return the ATEM IP: cached, then configured, then a subnet scan."""
        if not settings.atem_resolve_enabled:
            return self._resolved or settings.atem_ip
        async with self._lock:
            if not force:
                if self._resolved:
                    return self._resolved
                if settings.atem_ip:
                    # Trust the configured IP first; we re-resolve on connect failure.
                    return settings.atem_ip
            found = await self._scan()
            if found:
                self._resolved = found
            elif not force and settings.atem_ip:
                return settings.atem_ip
            return self._resolved

    def _effective_match(self) -> str:
        if self._match != MATCH_NONE:
            return self._match  # the last scan's verdict
        if self._resolved:
            return MATCH_CACHED
        return MATCH_CONFIGURED if settings.atem_ip else MATCH_NONE

    def describe(self) -> dict:
        """Where the address in use came from and how far it can be trusted.

        Holds LAN addresses and MACs: for the authenticated API only, never
        for the public readiness rows.
        """
        match = self._effective_match()
        return {
            "enabled": settings.atem_resolve_enabled,
            "configured_ip": settings.atem_ip,
            "resolved_ip": self._resolved,
            "effective_ip": self._resolved or settings.atem_ip,
            "match": match,
            "confidence": _CONFIDENCE[match],
            "scanned": self._scanned,
            "candidates": list(self._candidates),
        }


atem_resolver = AtemResolver()
