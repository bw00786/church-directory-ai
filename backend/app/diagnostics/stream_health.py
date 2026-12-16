"""Deterministic livestream health rules.

Pure logic, no I/O: :class:`StreamHealthEvaluator` consumes timestamped RTMP
telemetry samples from the ATEM bridge (``GET /stream/diagnostics``) and
returns the rules currently firing; :func:`diagnose` combines those findings
with network probes taken from this PC into one operator-facing diagnosis.

Motivating incident (Dec 2026): the ATEM showed ON AIR, its streaming timer
sat at 00:00:00 and the cache climbed to 100%, while this PC's internet was
fine. ``streaming`` never went false, so the old STREAM_FAILURE edge detector
stayed silent. These rules key on the cache and on the on-air timer not
advancing instead.

Telemetry units follow the ATEM SDK manual: ``cache_used`` 0.0-1.0,
``encoding_bitrate_bps`` bits per second, ``duration_frames`` frames.
"""

from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

WARNING = "warning"
CRITICAL = "critical"
_RANK = {None: 0, WARNING: 1, CRITICAL: 2}

ON_AIR_STATES = {"connecting", "streaming"}


def worst(levels) -> Optional[str]:
    """Highest severity in ``levels`` (None when empty or all None)."""
    best: Optional[str] = None
    for level in levels:
        if _RANK.get(level, 0) > _RANK[best]:
            best = level
    return best


@dataclass(frozen=True)
class StreamTelemetry:
    """One read of the bridge's RTMP telemetry."""

    supported: bool = False
    sdk_connected: bool = False
    is_streaming: bool = False
    state: str = "unknown"
    error: str = "unknown"
    cache_used: float = 0.0
    encoding_bitrate_bps: int = 0
    duration_frames: int = 0
    timecode: str = ""
    service_name: str = ""
    url_host: str = ""
    key_configured: bool = False
    video_bitrate_low_bps: int = 0
    video_bitrate_high_bps: int = 0
    can_stream_rtmps: bool = False
    recent_events: tuple = ()

    @classmethod
    def from_bridge(cls, data: dict) -> "StreamTelemetry":
        """Build from the bridge JSON, tolerating missing or malformed fields."""

        def num(key: str, kind=float, default=0):
            try:
                return kind(data.get(key, default))
            except (TypeError, ValueError):
                return default

        cache = num("cache_used")
        return cls(
            supported=bool(data.get("supported", False)),
            sdk_connected=bool(data.get("sdk_connected", False)),
            is_streaming=bool(data.get("is_streaming", False)),
            state=str(data.get("state") or "unknown"),
            error=str(data.get("error") or "unknown"),
            cache_used=min(max(cache, 0.0), 1.0),
            encoding_bitrate_bps=num("encoding_bitrate_bps", int),
            duration_frames=num("duration_frames", int),
            timecode=str(data.get("timecode") or ""),
            service_name=str(data.get("service_name") or ""),
            url_host=str(data.get("url_host") or ""),
            key_configured=bool(data.get("key_configured", False)),
            video_bitrate_low_bps=num("video_bitrate_low_bps", int),
            video_bitrate_high_bps=num("video_bitrate_high_bps", int),
            can_stream_rtmps=bool(data.get("can_stream_rtmps", False)),
            recent_events=tuple(e for e in data.get("recent_events") or () if isinstance(e, dict)),
        )

    @property
    def on_air(self) -> bool:
        """The switcher is trying to stream (connecting or streaming)."""
        return self.state in ON_AIR_STATES or self.is_streaming

    def summary(self) -> dict:
        """Compact, secret-free view for events, logs and the UI."""
        return {
            "state": self.state,
            "error": self.error,
            "on_air": self.on_air,
            "cache_used": round(self.cache_used, 3),
            "encoding_bitrate_bps": self.encoding_bitrate_bps,
            "duration_frames": self.duration_frames,
            "timecode": self.timecode,
            "service_name": self.service_name,
            "url_host": self.url_host,
            "key_configured": self.key_configured,
        }


@dataclass(frozen=True)
class Thresholds:
    cache_warn: float = 0.50
    cache_warn_seconds: float = 10.0
    cache_critical: float = 0.80
    cache_critical_seconds: float = 15.0
    stall_seconds: float = 15.0
    connecting_seconds: float = 20.0
    telemetry_stale_seconds: float = 10.0
    # Early warning: cache at least this full and projected to fill within
    # cache_eta_warn_seconds at its current rate.
    cache_eta_min: float = 0.20
    cache_eta_warn_seconds: float = 120.0

    @classmethod
    def from_settings(cls, settings: Any) -> "Thresholds":
        defaults = cls()
        return cls(**{
            name: float(getattr(settings, f"stream_{name}", getattr(defaults, name)))
            for name in defaults.__dataclass_fields__
        })


@dataclass(frozen=True)
class Finding:
    rule: str
    severity: str
    title: str
    detail: str

    def as_dict(self) -> dict:
        return asdict(self)


class StreamHealthEvaluator:
    """Stateful rule engine; feed it one sample per poll with a monotonic time.

    Rules (thresholds from :class:`Thresholds`):

    ========  ==========================================================  ========
    ATEM-001  Bridge lost the ATEM SDK connection while on air            critical
    ATEM-002  Cache >= cache_warn for cache_warn_seconds                  warning
    ATEM-003  Cache >= cache_critical for cache_critical_seconds          critical
    ATEM-004  Cache full (100%)                                           critical
    ATEM-005  On air but the stream timer has not advanced (stall)        critical
    ATEM-006  SDK reports a streaming error while on air                  warn/crit
    ATEM-007  Stuck "connecting" for connecting_seconds                   critical
    ATEM-008  Cache rising; projected full within cache_eta_warn_seconds  warning
    ATEM-011  No telemetry from the bridge while on air (stale)           critical
    ========  ==========================================================  ========
    """

    def __init__(self, thresholds: Thresholds | None = None) -> None:
        self.thresholds = thresholds or Thresholds()
        self.reset()

    def reset(self) -> None:
        self._cache_warn_since: Optional[float] = None
        self._cache_critical_since: Optional[float] = None
        self._connecting_since: Optional[float] = None
        self._progress_marker: Optional[tuple] = None
        self._last_progress_at: Optional[float] = None
        self._last_sample_at: Optional[float] = None
        self._last_state: Optional[str] = None
        self._was_on_air = False
        self._cache_history: deque[tuple[float, float]] = deque()

    _TREND_WINDOW_SECONDS = 20.0
    _TREND_MIN_SPAN_SECONDS = 6.0
    _TREND_MIN_RATE = 0.001  # fraction per second; slower counts as flat

    def cache_trend(self) -> dict:
        """Cache fill rate over the last ~20 s and the projected time to full.

        ``rate_per_second`` is a fraction per second (0.01 = 1%/s);
        ``seconds_to_full`` is None unless the cache is rising.
        """
        if len(self._cache_history) < 2:
            return {"rate_per_second": None, "seconds_to_full": None}
        (t0, c0), (t1, c1) = self._cache_history[0], self._cache_history[-1]
        span = t1 - t0
        if span < self._TREND_MIN_SPAN_SECONDS:
            return {"rate_per_second": None, "seconds_to_full": None}
        rate = (c1 - c0) / span
        eta = None
        if rate >= self._TREND_MIN_RATE and c1 < 1.0:
            eta = round((1.0 - c1) / rate, 1)
        return {"rate_per_second": round(rate, 4), "seconds_to_full": eta}

    def seconds_since_progress(self, now: float) -> Optional[float]:
        """How long the on-air timer has been still (None when off air)."""
        if not self._was_on_air or self._last_progress_at is None:
            return None
        return now - self._last_progress_at

    @staticmethod
    def _since(started: Optional[float], now: float, active: bool) -> Optional[float]:
        if not active:
            return None
        return now if started is None else started

    def observe(self, sample: Optional[StreamTelemetry], now: float) -> list[Finding]:
        """Evaluate one poll. ``sample`` is None when the bridge could not be read."""
        t = self.thresholds
        findings: list[Finding] = []

        if sample is None or not sample.supported:
            # Only meaningful if we were on air: otherwise there is nothing to protect.
            if self._was_on_air and self._last_sample_at is not None:
                silent = now - self._last_sample_at
                if silent >= t.telemetry_stale_seconds:
                    findings.append(Finding(
                        "ATEM-011", CRITICAL, "Stream telemetry lost",
                        f"No stream telemetry from the ATEM bridge for {silent:.0f}s while on air.",
                    ))
            return findings

        self._last_sample_at = now

        if not sample.sdk_connected:
            if self._was_on_air:
                findings.append(Finding(
                    "ATEM-001", CRITICAL, "ATEM connection lost",
                    "The bridge lost its SDK connection to the ATEM while the stream was on air.",
                ))
            return findings

        if not sample.on_air:
            self.reset()
            self._last_sample_at = now
            return findings

        if not self._was_on_air or (sample.state == "streaming" and self._last_state != "streaming"):
            # Fresh start, or just finished connecting: give the timer a full
            # stall window to begin moving.
            self._last_progress_at = now
        self._was_on_air = True
        self._last_state = sample.state

        # --- cache -----------------------------------------------------------
        cache = sample.cache_used
        self._cache_history.append((now, cache))
        while self._cache_history and now - self._cache_history[0][0] > self._TREND_WINDOW_SECONDS:
            self._cache_history.popleft()
        self._cache_warn_since = self._since(self._cache_warn_since, now, cache >= t.cache_warn)
        self._cache_critical_since = self._since(self._cache_critical_since, now, cache >= t.cache_critical)
        pct = f"{cache * 100:.0f}%"
        if cache >= 1.0:
            findings.append(Finding(
                "ATEM-004", CRITICAL, "Stream cache full",
                f"The ATEM streaming cache is {pct}; viewers are no longer receiving live video.",
            ))
        elif self._cache_critical_since is not None and now - self._cache_critical_since >= t.cache_critical_seconds:
            findings.append(Finding(
                "ATEM-003", CRITICAL, "Stream cache critical",
                f"The ATEM streaming cache has been at or above {t.cache_critical * 100:.0f}% "
                f"for {now - self._cache_critical_since:.0f}s (now {pct}).",
            ))
        elif self._cache_warn_since is not None and now - self._cache_warn_since >= t.cache_warn_seconds:
            findings.append(Finding(
                "ATEM-002", WARNING, "Stream cache building",
                f"The ATEM streaming cache has been at or above {t.cache_warn * 100:.0f}% "
                f"for {now - self._cache_warn_since:.0f}s (now {pct}).",
            ))

        # --- cache filling fast (predictive) ---------------------------------
        eta = self.cache_trend()["seconds_to_full"]
        if (cache < 1.0 and cache >= t.cache_eta_min and eta is not None
                and eta <= t.cache_eta_warn_seconds
                and not any(f.rule in ("ATEM-003", "ATEM-004") for f in findings)):
            findings.append(Finding(
                "ATEM-008", WARNING, "Stream cache filling",
                f"The ATEM streaming cache is {pct} and rising; at this rate it will be full in about {eta:.0f}s.",
            ))

        # --- connecting too long --------------------------------------------
        connecting = sample.state == "connecting"
        self._connecting_since = self._since(self._connecting_since, now, connecting)
        if self._connecting_since is not None and now - self._connecting_since >= t.connecting_seconds:
            findings.append(Finding(
                "ATEM-007", CRITICAL, "Stream not connecting",
                f"The ATEM has been trying to connect to {sample.url_host or 'the streaming server'} "
                f"for {now - self._connecting_since:.0f}s.",
            ))

        # --- stall: on air but the timer does not advance --------------------
        marker = (sample.duration_frames, sample.timecode)
        if self._progress_marker is None or marker != self._progress_marker:
            if self._progress_marker is not None:
                self._last_progress_at = now
            self._progress_marker = marker
        stalled_for = now - (self._last_progress_at if self._last_progress_at is not None else now)
        if not connecting and stalled_for >= t.stall_seconds:
            findings.append(Finding(
                "ATEM-005", CRITICAL, "Stream timer stopped",
                f"The ATEM reports on air but its stream timer has not advanced for {stalled_for:.0f}s"
                f" (timer {sample.timecode or 'unknown'}).",
            ))

        # --- SDK error --------------------------------------------------------
        if sample.error not in ("none", ""):
            severity = WARNING if sample.error == "invalid_state" else CRITICAL
            findings.append(Finding(
                "ATEM-006", severity, "ATEM streaming error",
                f"The ATEM reports streaming error '{sample.error}' while in state '{sample.state}'.",
            ))

        return findings


# ---------------------------------------------------------------------------
# Diagnosis
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class NetworkProbe:
    """Result of one probe run from this PC (see app.diagnostics.network)."""

    name: str
    ok: Optional[bool]  # None = not run (e.g. not configured)
    detail: str = ""
    latency_ms: Optional[float] = None

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class NetworkSnapshot:
    gateway: NetworkProbe = field(default_factory=lambda: NetworkProbe("gateway", None, "not configured"))
    dns: NetworkProbe = field(default_factory=lambda: NetworkProbe("dns", None, "not run"))
    ingest: NetworkProbe = field(default_factory=lambda: NetworkProbe("ingest", None, "not run"))
    atem: NetworkProbe = field(default_factory=lambda: NetworkProbe("atem", None, "not run"))

    def as_dict(self) -> dict:
        return {p.name: p.as_dict() for p in (self.gateway, self.dns, self.ingest, self.atem)}


@dataclass(frozen=True)
class Diagnosis:
    code: str
    summary: str
    recommendation: str
    confidence: str  # "high" | "medium" | "low"

    def as_dict(self) -> dict:
        return asdict(self)


# The timer counts as "moving" if it advanced within this window (two polls).
_RECENT_PROGRESS_SECONDS = 6.0

HEALTHY = Diagnosis("HEALTHY", "Livestream healthy.", "", "high")


def diagnose(
    findings: list[Finding],
    telemetry: Optional[StreamTelemetry],
    network: Optional[NetworkSnapshot] = None,
    seconds_since_progress: Optional[float] = None,
) -> Diagnosis:
    """Reduce firing rules plus this PC's network view to one likely cause.

    A healthy network *from this PC* does not prove the ATEM can reach the
    internet; that gap is exactly what ATEM_OUTBOUND_FAILURE names.
    """
    if not findings:
        return HEALTHY
    rules = {f.rule for f in findings}

    if rules & {"ATEM-001", "ATEM-011"}:
        return Diagnosis(
            "ATEM_UNREACHABLE",
            "The production PC has lost contact with the ATEM.",
            "Check the ATEM's power and Ethernet cable, and whether ATEM Software Control still connects. "
            "If the ATEM is fine, restart the ATEM bridge.",
            "medium",
        )

    if telemetry is not None and not telemetry.key_configured:
        return Diagnosis(
            "STREAM_KEY_MISSING",
            "The ATEM has no stream key configured, so the streaming service cannot accept the stream.",
            "Stop the stream, paste the stream key from the streaming service into ATEM Software Control "
            "(Output > Live Stream), start again, then File > Save Startup State so it survives a power cycle.",
            "high",
        )

    stall_rules = {"ATEM-005", "ATEM-007"}
    cache_only = not (rules & stall_rules) and rules <= {"ATEM-002", "ATEM-003", "ATEM-004", "ATEM-006", "ATEM-008"}
    if cache_only and seconds_since_progress is not None and seconds_since_progress >= _RECENT_PROGRESS_SECONDS:
        return Diagnosis(
            "STREAM_STALLING",
            f"The ATEM cache is filling and its stream timer has not moved for {seconds_since_progress:.0f}s; "
            "the stream may be failing to reach the server.",
            "Watch the ATEM stream timer. If it stays frozen, check the ATEM's network connection.",
            "low",
        )
    if cache_only:
        return Diagnosis(
            "UPLOAD_BACKPRESSURE",
            "The stream is connected but the upload cannot keep up, so the ATEM cache is filling.",
            "Lower the ATEM streaming quality (e.g. Streaming High -> Medium) and check for other heavy "
            "uploads on the church network.",
            "medium",
        )

    if network is None:
        return Diagnosis(
            "STREAM_STALLED",
            "The stream is not reaching the streaming service.",
            "Check the ATEM's network connection and the streaming service dashboard.",
            "low",
        )

    if network.gateway.ok is False:
        return Diagnosis(
            "LOCAL_NETWORK_FAILURE",
            "This PC cannot reach the church router, so the local network is likely down.",
            "Check the router and the network switch the ATEM and PC share.",
            "medium",
        )
    if network.dns.ok is False:
        return Diagnosis(
            "DNS_FAILURE",
            "This PC cannot resolve internet names; the ATEM probably cannot either.",
            "Check the router's internet connection. On the ATEM, a secondary DNS of 8.8.8.8 can help.",
            "medium",
        )
    if network.ingest.ok is False:
        return Diagnosis(
            "INGEST_UNREACHABLE",
            f"This PC cannot reach the streaming server ({network.ingest.detail}).",
            "Check the streaming service's status page and the church internet connection; "
            "try another ingest server in ATEM Software Control.",
            "medium",
        )
    if network.ingest.ok is True:
        return Diagnosis(
            "ATEM_OUTBOUND_FAILURE",
            "The church internet and the streaming server work from this PC, but the ATEM's stream "
            "is not getting out. The ATEM's own network connection has most likely failed.",
            "Stop the stream, check the ATEM's network settings, then power-cycle the ATEM. Afterwards "
            "confirm the stream key is still set and save the startup state.",
            "medium",
        )
    return Diagnosis(
        "STREAM_STALLED",
        "The stream is not reaching the streaming service.",
        "Check the ATEM's network connection and the streaming service dashboard.",
        "low",
    )
