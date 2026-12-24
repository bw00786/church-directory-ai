"""Yamaha MGX16 mixer integration.

The MGX16 has no remote-control protocol, so nothing here can move the desk's
own faders, preamps, mutes, pan or routing. What *is* controllable is the
companion ``mgx-ai-mixer`` app's **software-DSP takeover**: the MGX16 USB MAIN
is a bidirectional 22x22 interface, and with channel inputs patched to USB the
computer sits in the signal path running per-channel HPF / parametric EQ /
compressor / trim / reverb / delay plus an autonomous feedback guard and a
mix-quality keeper. This service consumes that app's WebSocket (``meters`` for
per-channel RMS, ``analysis`` for spectral/masking/loudness snapshots, ``dsp``
for the takeover state) and drives its REST API.

Meter availability: every meter sample is stored with a monotonic timestamp. A
channel whose last sample is older than ``MIXER_METER_STALE_SECONDS`` -- or
any channel while the WebSocket is down -- is **unavailable**. That is not the
same thing as silent:

* ``channel_level`` returns None and ``channel_state`` returns ``"unknown"``;
  decisions (song end, cue advance, who is speaking) use these.
* ``channel_rms`` still returns -90 dBFS for an unavailable channel, because
  older callers expect a number. It must not be read as "nobody is singing".
* ``wait_for_song_end`` counts silence only while every channel it watches has
  fresh data. A feed that drops in the middle of a song does not end the song.

One ``PERCEPTION_DEGRADED`` (``reason: "mixer meter feed stale"``) is published
per outage and ``PERCEPTION_RESTORED`` when samples flow again. The feed is
redialled with a growing, jittered delay, and one warning and one
``MIXER_CONNECTION_FAILED`` are published per outage, not per attempt.
"""

import asyncio
import contextlib
import json
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit, urlunsplit

from app.config import settings
from app.events.bus import event_bus
from app.logging_config import get_logger
from app.services.timing import age, jittered, remaining
from app.vision.endpoints import mask_url

logger = get_logger(__name__)

# Move actions accepted by mgx-ai-mixer's POST /api/moves/apply.
MOVE_ACTIONS = ("fader", "eq_cut", "eq_boost", "hpf", "pan", "comp", "gain")

SILENCE_DB = -90.0
STALE_REASON = "mixer meter feed stale"

# Channel states for decisions. "unknown" means there is no fresh sample.
ACTIVE, SILENT, UNKNOWN = "active", "silent", "unknown"

# Redial delay for the meter feed: doubles from the first value to the cap,
# and each wait is stretched by up to this fraction so that a restart of the
# companion app is not met by every client at the same instant.
RECONNECT_INITIAL_SECONDS = 2.0
RECONNECT_MAX_SECONDS = 30.0
RECONNECT_JITTER = 0.25
SONG_POLL_SECONDS = 0.2
# Channel numbers above this are not a desk's: a feed that sends them is
# malformed, and must not be able to grow the meter table without limit.
_MAX_METER_CHANNEL = 256


def api_url_from_ws(ws_url: str) -> str:
    """ws://host:port/ws -> http://host:port (mgx-ai-mixer serves both)."""
    parts = urlsplit(ws_url)
    scheme = "https" if parts.scheme == "wss" else "http"
    return urlunsplit((scheme, parts.netloc, "", "", ""))


class MixerService:
    """Reads per-channel audio levels from the mixer meter feed and controls
    the companion app's software-DSP layer."""

    def __init__(self, mock: Optional[bool] = None, ws_url: Optional[str] = None):
        self.mock = settings.enable_mock_mixer if mock is None else mock
        self.ws_url = ws_url or settings.mixer_ws_url
        self.api_url = (settings.mixer_api_url or api_url_from_ws(self.ws_url)).rstrip("/")
        # channel -> (rms_db, monotonic timestamp of the sample)
        self._levels: Dict[int, Tuple[float, float]] = {}
        self._stale_reported = False  # one PERCEPTION_DEGRADED per outage
        self._analysis: Optional[dict] = None
        self._analysis_at: Optional[float] = None
        self._dsp: Optional[dict] = None
        self._connected = False
        self._connected_at: Optional[float] = None
        self._outage_reported = False  # one warning + event per outage
        self._reconnect_attempts = 0
        self._next_retry_at: Optional[float] = None
        self._malformed_frames = 0
        self._task: Optional[asyncio.Task] = None
        self._transport = None  # httpx transport override (tests)
        # Mock-mode DSP state so the assistant/UI flow can be exercised.
        self._mock_dsp: dict = {
            "master_bypass": True,
            "engaged": False,
            "channels": {},
            "autoguard": {"enabled": False, "armed": False, "excluded": [], "catches": []},
            "automix": {"enabled": False, "armed": False, "events": []},
        }

    async def start(self) -> None:
        if self.mock:
            self._connected = True
            logger.info("Mixer service started (mock)")
            return
        if self._task is not None:
            return
        self._task = asyncio.create_task(self._reader_loop())
        logger.info(
            "Mixer service started", ws_url=mask_url(self.ws_url), api_url=mask_url(self.api_url)
        )

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        self._connected = False
        self._levels.clear()

    @property
    def connected(self) -> bool:
        return self._connected

    # -- meter freshness ------------------------------------------------------
    @property
    def stale_seconds(self) -> float:
        return float(settings.mixer_meter_stale_seconds)

    def _sample(self, channel: int) -> Optional[Tuple[float, Optional[float]]]:
        """``(rms_db, monotonic_ts)`` for a channel. A bare float (legacy
        callers/tests poking ``_levels`` directly) is treated as untimestamped
        and therefore never ages out."""
        raw = self._levels.get(channel)
        if raw is None:
            return None
        if isinstance(raw, tuple):
            return raw
        return float(raw), None

    def meter_age(self, channel: int) -> Optional[float]:
        """Seconds since the last meter sample for ``channel`` (None if never)."""
        sample = self._sample(channel)
        if sample is None:
            return None
        rms, ts = sample
        return 0.0 if ts is None else max(0.0, time.monotonic() - ts)

    def _fresh(self, channel: int, now: Optional[float] = None) -> bool:
        sample = self._sample(channel)
        if sample is None:
            return False
        if self.mock:
            return True
        if not self._connected:
            return False
        ts = sample[1]
        if ts is None:
            return True
        now = time.monotonic() if now is None else now
        return (now - ts) <= self.stale_seconds

    def _newest_sample_at(self) -> Optional[float]:
        stamps = [s[1] for s in (self._sample(ch) for ch in list(self._levels)) if s and s[1] is not None]
        return max(stamps) if stamps else None

    @property
    def stale(self) -> bool:
        """True when the meter feed cannot be trusted: disconnected, or the
        newest sample is older than ``mixer_meter_stale_seconds``. A feed that
        has only just connected is given that long to send its first meters;
        after that, an open socket with nothing on it is stale too. Mock mode
        is never stale."""
        if self.mock:
            return False
        if not self._connected:
            return True
        newest = self._newest_sample_at()
        if newest is None:
            newest = self._connected_at
        if newest is None:
            return False  # untimestamped samples only (legacy callers)
        return (time.monotonic() - newest) > self.stale_seconds

    def availability(self) -> str:
        """``mock``, ``disconnected``, ``no_meters`` (connected, nothing
        received yet), ``stale`` or ``live``. Only ``live`` and ``mock`` carry
        levels that can be used for decisions."""
        if self.mock:
            return "mock"
        if not self._connected:
            return "disconnected"
        if self.stale:
            return "stale"
        return "live" if self._levels else "no_meters"

    def _check_stale(self) -> None:
        """Lazy outage detection on read paths (the reader loop is parked on
        the socket and cannot notice a silent-but-open feed)."""
        if self.mock or self._stale_reported:
            return
        if self.stale:
            self._mark_degraded()

    def _mark_degraded(self) -> None:
        if self._stale_reported:
            return
        self._stale_reported = True
        logger.warning("Mixer meter feed stale; channels read as silence", stale_seconds=self.stale_seconds)
        event_bus.publish({"event": "PERCEPTION_DEGRADED", "payload": {"reason": STALE_REASON, "channel": None}})

    def _mark_restored(self) -> None:
        if not self._stale_reported:
            return
        self._stale_reported = False
        logger.info("Mixer meter feed restored")
        event_bus.publish({"event": "PERCEPTION_RESTORED", "payload": {"source": "mixer_meters", "channel": None}})

    def levels(self) -> Dict[int, float]:
        """Fresh per-channel RMS only; stale/disconnected channels are omitted."""
        self._check_stale()
        now = time.monotonic()
        out: Dict[int, float] = {}
        for ch in list(self._levels):
            sample = self._sample(ch)
            if sample is not None and self._fresh(ch, now):
                out[ch] = sample[0]
        return out

    def channel_level(self, channel: int) -> Optional[float]:
        """Latest RMS for ``channel``, or None when there is no fresh sample
        (never received, older than ``mixer_meter_stale_seconds``, or the feed
        is down). None means unknown, not quiet."""
        self._check_stale()
        sample = self._sample(channel)
        if sample is None or not self._fresh(channel):
            return None
        return sample[0]

    def channel_available(self, channel: int) -> bool:
        return self.channel_level(channel) is not None

    def channel_rms(self, channel: int) -> float:
        """Latest RMS for ``channel`` as a number: -90.0 when it is unavailable.

        Kept for callers that need a number to show. Do not decide anything
        from it: -90 here can mean "no data". Use :meth:`channel_level` or
        :meth:`channel_state`."""
        level = self.channel_level(channel)
        return SILENCE_DB if level is None else level

    def channel_state(self, channel: int, threshold_db: Optional[float] = None) -> str:
        """``active``, ``silent`` or ``unknown`` (no fresh sample)."""
        level = self.channel_level(channel)
        if level is None:
            return UNKNOWN
        threshold = settings.song_end_silence_db if threshold_db is None else threshold_db
        return ACTIVE if level > threshold else SILENT

    def status(self) -> dict:
        now = time.monotonic()
        newest = self._newest_sample_at()
        return {
            "mock": self.mock,
            "connected": self._connected,
            "stale": self.stale,
            "stale_seconds": self.stale_seconds,
            "availability": self.availability(),
            "last_meter_age": age(now, newest, 3),
            "reconnect_attempts": self._reconnect_attempts,
            "next_retry_in": remaining(now, self._next_retry_at),
            "malformed_frames": self._malformed_frames,
            "channels": {
                ch: {
                    "rms_db": sample[0],
                    "age": None if sample[1] is None else round(now - sample[1], 3),
                    "fresh": self._fresh(ch, now),
                }
                for ch, sample in ((ch, self._sample(ch)) for ch in sorted(self._levels))
                if sample is not None
            },
        }

    def channel_active(self, channel: int, threshold_db: Optional[float] = None) -> bool:
        """True only on fresh evidence of signal. False covers both silent and
        unknown; use :meth:`channel_state` where the difference matters."""
        return self.channel_state(channel, threshold_db) == ACTIVE

    def analysis(self) -> Optional[dict]:
        """Latest MixSnapshot from the companion app (per-channel spectral
        bands, headroom, crest factor, masking pairs, LUFS), with its age."""
        if self._analysis is None:
            return None
        age = None if self._analysis_at is None else round(time.monotonic() - self._analysis_at, 1)
        return {**self._analysis, "age_seconds": age}

    def dsp_state(self) -> Optional[dict]:
        """Last pushed software-DSP state (engaged, per-channel processing,
        feedback guard, mix keeper)."""
        return self._mock_dsp if self.mock else self._dsp

    async def _reader_loop(self) -> None:
        """Maintain a WebSocket connection to the mixer meter feed."""
        try:
            import websockets
        except ImportError:
            logger.warning("`websockets` not installed; mixer meters unavailable")
            return

        delay = RECONNECT_INITIAL_SECONDS
        while True:
            error = await self._read_feed(websockets)
            if self._feed_lost(error):
                delay = RECONNECT_INITIAL_SECONDS  # it had been delivering meters: start over
            wait = jittered(delay, RECONNECT_JITTER)
            self._next_retry_at = time.monotonic() + wait
            await asyncio.sleep(wait)
            self._next_retry_at = None
            self._reconnect_attempts += 1
            delay = min(delay * 2, RECONNECT_MAX_SECONDS)

    async def _read_feed(self, websockets) -> str:
        """Read the feed until it ends; returns why it ended."""
        try:
            async with websockets.connect(self.ws_url) as ws:
                self._connected = True
                self._connected_at = time.monotonic()
                logger.info("Mixer meter feed connected", ws_url=mask_url(self.ws_url))
                async for raw in ws:
                    self._ingest(raw)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            return type(e).__name__
        return "closed"

    def _feed_lost(self, error: str) -> bool:
        """The feed ended. Returns True when it had been delivering meters."""
        was_live = bool(self._levels)
        self._connected = False
        self._connected_at = None
        # Never serve the last value as live: a channel "speaking" at the
        # instant of the drop must not stay speaking forever.
        self._levels.clear()
        if self._outage_reported:
            logger.debug("Mixer feed still down", error=error, attempts=self._reconnect_attempts)
            return was_live
        self._outage_reported = True
        logger.warning("Mixer feed lost; redialling in the background", error=error)
        event_bus.publish({"event": "MIXER_CONNECTION_FAILED", "payload": {}})
        self._mark_degraded()
        return was_live

    def _ingest(self, raw: str) -> None:
        try:
            message = json.loads(raw)
        except (ValueError, TypeError):
            self._malformed_frames += 1
            return
        if not isinstance(message, dict):
            self._malformed_frames += 1
            return
        kind = message.get("type")
        data = message.get("data")
        if kind == "meters":
            self._ingest_meters(data)
        elif kind == "analysis" and isinstance(data, dict):
            self._analysis = data
            self._analysis_at = time.monotonic()
        elif kind == "dsp" and isinstance(data, dict):
            self._dsp = data

    def _ingest_meters(self, meters) -> None:
        """Store each well-formed meter. One without a usable channel or level
        is skipped: it is not a reading of silence."""
        if not isinstance(meters, list):
            self._malformed_frames += 1
            return
        now = time.monotonic()
        stored = 0
        for meter in meters:
            reading = _meter_reading(meter)
            if reading is None:
                self._malformed_frames += 1
                continue
            self._levels[reading[0]] = (reading[1], now)
            stored += 1
        if stored and (self._connected or self.mock):
            # Fresh evidence: this, not the socket opening, ends the outage.
            self._outage_reported = False
            self._reconnect_attempts = 0
            self._mark_restored()

    # -- software-DSP control (mgx-ai-mixer REST API) --------------------------
    async def _post(self, path: str, body: Optional[dict] = None) -> dict:
        import httpx

        async with httpx.AsyncClient(
            base_url=self.api_url, timeout=10.0, transport=self._transport
        ) as client:
            resp = await client.post(path, json=body if body is not None else {})
            resp.raise_for_status()
            return resp.json()

    async def _get(self, path: str) -> dict:
        import httpx

        async with httpx.AsyncClient(
            base_url=self.api_url, timeout=10.0, transport=self._transport
        ) as client:
            resp = await client.get(path)
            resp.raise_for_status()
            return resp.json()

    async def fetch_dsp_state(self) -> dict:
        if self.mock:
            return self._mock_dsp
        self._dsp = await self._get("/api/dsp")
        return self._dsp

    async def engage_dsp(self, engage: bool) -> dict:
        """Master software-DSP takeover on/off (bypass hands back the untouched
        signal instantly)."""
        if self.mock:
            self._mock_dsp["engaged"] = engage
            self._mock_dsp["master_bypass"] = not engage
            return self._mock_dsp
        self._dsp = await self._post("/api/dsp/engage", {"engage": engage})
        return self._dsp

    async def reset_dsp(self, channel: Optional[int] = None) -> dict:
        if self.mock:
            if channel is None:
                self._mock_dsp["channels"] = {}
            else:
                self._mock_dsp["channels"].pop(str(channel), None)
            return self._mock_dsp
        self._dsp = await self._post("/api/dsp/reset", {"channel": channel})
        return self._dsp

    async def command(self, text: str) -> dict:
        """Natural-language per-channel effect command, e.g. "hpf 120 Hz on the
        vocals", "the keys are muddy", "channel 2 has feedback, fix it"."""
        if self.mock:
            return {"understood": text, "applied": [], "mode": "mock"}
        return await self._post("/api/command", {"text": text})

    async def apply_move(
        self, channel: int, action: str, param: str = "", amount: str = "", reason: str = ""
    ) -> dict:
        if action not in MOVE_ACTIONS:
            raise ValueError(f"unknown move action '{action}'; use one of {list(MOVE_ACTIONS)}")
        move = {
            "channel": channel,
            "action": action,
            "param": param,
            "amount": amount,
            "reason": reason,
            "priority": 3,
        }
        if self.mock:
            self._mock_dsp["channels"].setdefault(str(channel), {})[action] = f"{param} {amount}".strip()
            return {"applied": True, "mode": "mock", "detail": f"{action} {param} {amount}".strip()}
        return await self._post("/api/moves/apply", move)

    async def advise(self, apply: bool = False) -> dict:
        """Ask the companion app's Claude advisor for a prioritized move sheet
        from the current mix analysis; ``apply`` executes it on the DSP."""
        if self.mock:
            return {"summary": "mock advisor: no live audio", "moves": [], "applied": apply}
        return await self._post("/api/advise?apply=true" if apply else "/api/advise", {})

    async def set_feedback_guard(
        self, enabled: Optional[bool] = None, excluded: Optional[List[int]] = None
    ) -> dict:
        body: Dict[str, Any] = {}
        if enabled is not None:
            body["enabled"] = enabled
        if excluded is not None:
            body["excluded"] = excluded
        if self.mock:
            self._mock_dsp["autoguard"].update({k: v for k, v in body.items()})
            self._mock_dsp["autoguard"]["armed"] = bool(
                self._mock_dsp["autoguard"]["enabled"] and self._mock_dsp["engaged"]
            )
            return self._mock_dsp["autoguard"]
        result = await self._post("/api/autoguard", body)
        if self._dsp is not None:
            self._dsp["autoguard"] = result
        return result

    async def set_mix_keeper(self, enabled: bool) -> dict:
        if self.mock:
            self._mock_dsp["automix"]["enabled"] = enabled
            self._mock_dsp["automix"]["armed"] = bool(enabled and self._mock_dsp["engaged"])
            return self._mock_dsp["automix"]
        result = await self._post("/api/automix", {"enabled": enabled})
        if self._dsp is not None:
            self._dsp["automix"] = result
        return result

    async def wait_for_song_end(
        self,
        channels: List[int],
        *,
        threshold_db: Optional[float] = None,
        hold_seconds: Optional[float] = None,
        max_wait_seconds: Optional[float] = None,
    ) -> bool:
        """Wait until the given channels are active, then fall silent.

        Returns True when a song-end (sustained silence) is detected, or False
        if ``max_wait_seconds`` elapses first (caller should fall back to a
        manual advance).

        Silence is counted only while every channel has a fresh meter sample.
        A stale or disconnected feed is "unknown": it neither starts nor
        continues the silence hold, so losing the feed can never end a song.
        """
        threshold = settings.song_end_silence_db if threshold_db is None else threshold_db
        hold = settings.song_end_hold_seconds if hold_seconds is None else hold_seconds
        max_wait = settings.song_max_wait_seconds if max_wait_seconds is None else max_wait_seconds

        if self.mock:
            await asyncio.sleep(settings.mock_song_seconds)
            return True

        deadline = time.monotonic() + max_wait
        if await self._song_started(channels, threshold, deadline) and await self._song_fell_silent(
            channels, threshold, hold, deadline
        ):
            return True
        logger.warning(
            "Song-end detection timed out",
            channels=channels,
            meters=self.availability(),
        )
        return False

    async def _song_started(self, channels: List[int], threshold: float, deadline: float) -> bool:
        """Phase 1: wait for fresh evidence that the song is actually playing."""
        while time.monotonic() < deadline:
            if any(self.channel_state(ch, threshold) == ACTIVE for ch in channels):
                return True
            await asyncio.sleep(SONG_POLL_SECONDS)
        return False

    async def _song_fell_silent(
        self, channels: List[int], threshold: float, hold: float, deadline: float
    ) -> bool:
        """Phase 2: every channel measured silent, without a gap, for ``hold``.

        The hold is measured between samples, not on the wall clock: silence
        is known from the first silent sample to the newest one, and a sample
        that is merely still "fresh" does not extend it. So one quiet reading
        followed by a dead feed never adds up to a song end.
        """
        silent_since: Optional[float] = None
        warned = False
        while time.monotonic() < deadline:
            states = {self.channel_state(ch, threshold) for ch in channels}
            measured_at = self._measured_until(channels)
            # Anything but "all measured silent" starts the hold again.
            silent_since = (silent_since or measured_at) if states == {SILENT} else None
            if silent_since is not None and measured_at - silent_since >= hold:
                return True
            if UNKNOWN in states and not warned:
                warned = True
                logger.warning(
                    "Mixer meters unavailable during a song; not treated as silence",
                    channels=channels,
                )
            await asyncio.sleep(SONG_POLL_SECONDS)
        return False

    def _measured_until(self, channels: List[int]) -> float:
        """The time up to which every one of ``channels`` has reported: the
        oldest of their newest samples (now, for samples without a time)."""
        now = time.monotonic()
        stamps = [sample[1] for sample in map(self._sample, channels) if sample is not None]
        return min([now if stamp is None else stamp for stamp in stamps], default=now)


def _meter_reading(meter) -> Optional[Tuple[int, float]]:
    """``(channel, rms_db)`` from one meter entry, or None when it has no
    usable channel or level."""
    if not isinstance(meter, dict):
        return None
    try:
        channel = int(meter["channel"])
        level = float(meter["rms_db"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if level != level:  # NaN
        return None
    if not 0 <= channel <= _MAX_METER_CHANNEL:
        return None  # no desk has this channel; it would only grow the table
    return channel, level


# Module-level singleton
mixer_service = MixerService()
