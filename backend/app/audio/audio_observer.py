"""Source-arbitrating audio observer (WO-MGX-USB-1).

Preferred perception source is the MGX16 **USB MAIN** PCM stream: real
per-channel waveform -> Silero VAD -> role-attributed Whisper ASR. The
listen-only **meter feed** (RMS-only energy VAD, no ASR) is the degraded
fallback. Both may run; USB wins per channel while healthy.

Degradation ladder: a channel with no USB frame within ``MGX_USB_STALL_SECONDS``
falls back to the meter feed and emits ``PERCEPTION_DEGRADED``; when USB frames
resume it switches back and emits ``PERCEPTION_RESTORED``. The decision loop
never stalls on a dead device.

Cross-channel bleed: the congregation mic hears the pastor through the PA, so a
quiet copy of the sermon shows up on channel 8 and would be transcribed twice
(and mis-attributed). Before VAD/ASR each USB frame's RMS is compared with the
loudest *other* channel active in the same ~200 ms window; a channel more than
``AUDIO_BLEED_SUPPRESS_DB`` below the leader is treated as silence for that
frame (``AUDIO_BLEED_SUPPRESS_ENABLED``).

Availability: a channel with neither a healthy USB stream nor a fresh meter
sample has no audio evidence at all. It is recorded as **unavailable** --
``AudioObservation(available=False)`` and one ``AUDIO_UNAVAILABLE`` event --
and never as silence: no ``AUDIO_STOPPED`` is published for it, and its meter
VAD is discarded so that it starts clean when samples return.

Regression gate (AC-5): with ``MGX_USB_ENABLED=false`` and a live meter feed
this behaves like the pre-WO meter-only observer.
"""

import asyncio
import contextlib
import time
from typing import Dict, Optional, Tuple

import numpy as np

from app.audio.silero_vad import make_channel_vad, resolve_provider
from app.audio.vad import ChannelVAD
from app.audio.whisper_service import multichannel_transcriber
from app.audio.yamaha_capture import configured_role_channels
from app.config import settings
from app.domain.observations import AudioObservation
from app.domain.service_context import service_context
from app.events.bus import event_bus
from app.logging_config import get_logger

logger = get_logger(__name__)

BLEED_WINDOW_SECONDS = 0.2  # "co-active" = level sample within this of the frame
_SILENCE_DB = -90.0
# Reopening a USB device that is missing or has gone quiet: first wait, and
# the cap the wait doubles up to. One attempt per wait, never a tight loop.
USB_RECOVER_INITIAL_SECONDS = 5.0
USB_RECOVER_MAX_SECONDS = 60.0


def frame_rms_db(pcm) -> float:
    arr = np.asarray(pcm, dtype=np.float32).reshape(-1)
    if arr.size == 0:
        return _SILENCE_DB
    rms = float(np.sqrt(np.mean(np.square(arr))))
    return max(_SILENCE_DB, 20.0 * float(np.log10(max(rms, 1e-10))))


class AudioObserver:
    """Polls the meter feed and (when enabled) the USB PCM stream per role."""

    def __init__(self, poll_seconds: float = 0.25):
        self.poll_seconds = poll_seconds
        self._meter_vads: Dict[int, ChannelVAD] = {}
        self._usb_vads: Dict[int, object] = {}
        self._provider: Dict[int, str] = {}
        self._source: Dict[int, str] = {}
        self._task: Optional[asyncio.Task] = None
        self._running = False
        self._usb_active = False
        # Cross-channel bleed suppression state: channel -> (rms_db, frame_t)
        self._levels: Dict[int, Tuple[float, float]] = {}
        self._bleed_suppressed: Dict[int, int] = {}
        # Channels currently without any audio evidence (one event per outage).
        self._unavailable: set = set()
        # Per-role speaking map (published to service_context on change only)
        self.speaking_roles: Dict[str, dict] = {}
        # USB reopen pacing (see _recover_usb).
        self._usb_retry_at = 0.0
        self._usb_retry_delay = USB_RECOVER_INITIAL_SECONDS
        self._usb_reopen_attempts = 0
        self._observing_failed = False

    async def start(self) -> None:
        if self._running:
            return
        self._running = True

        # Best-effort USB capture; failures degrade to the meter feed, loudly.
        if settings.mgx_usb_enabled:
            try:
                from app.audio.usb_capture import usb_capture

                usb_capture.subscribe(self._on_usb_frame)
                self._usb_active = await usb_capture.start()
                if not self._usb_active:
                    self._emit_degraded("usb capture did not start")
            except Exception as e:  # noqa: BLE001 (incl. UsbCaptureError)
                logger.warning("MGX USB capture unavailable; using meter feed", reason=str(e))
                self._emit_degraded(f"usb start failed: {e}")

        self._usb_retry_at = time.monotonic() + self._usb_retry_delay
        self._task = asyncio.create_task(self._run())
        logger.info("Audio observer started", usb_active=self._usb_active)

    async def stop(self) -> None:
        self._running = False
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        if settings.mgx_usb_enabled:
            with contextlib.suppress(Exception):
                from app.audio.usb_capture import usb_capture

                await usb_capture.stop()

    # -- cross-channel bleed suppression ------------------------------------
    def _is_bleed(self, channel: int, rms_db: float, t: float) -> bool:
        """True if this frame is just a quiet copy of a louder co-active channel."""
        if not settings.audio_bleed_suppress_enabled:
            return False
        if rms_db <= settings.speech_active_db:
            return False  # already silence-level; nothing to suppress
        co_active = [
            db
            for other, (db, ts) in self._levels.items()
            if other != channel
            and abs(t - ts) <= BLEED_WINDOW_SECONDS
            and db > settings.speech_active_db
        ]
        return bool(co_active) and rms_db < max(co_active) - settings.audio_bleed_suppress_db

    # -- USB (preferred) path -------------------------------------------------
    def _on_usb_frame(self, role: str, channel: int, pcm, t: float) -> None:
        """Called (on the loop thread) for each resampled per-channel frame."""
        vad = self._usb_vad(channel)
        previous = bool(getattr(vad, "speaking", False))

        arr = np.asarray(pcm, dtype=np.float32).reshape(-1)
        rms_db = frame_rms_db(arr)
        suppressed = self._is_bleed(channel, rms_db, t)
        self._levels[channel] = (rms_db, t)
        if suppressed:
            self._bleed_suppressed[channel] = self._bleed_suppressed.get(channel, 0) + 1
            arr = np.zeros_like(arr)
            rms_db = _SILENCE_DB

        # Silero consumes PCM; the energy fallback needs a scalar RMS (dB).
        if self._provider.get(channel) == "silero":
            state = vad.update(arr)
        else:
            state = vad.update(rms_db)

        self._unavailable.discard(channel)
        self._record(channel, role, state.speaking, previous, source="usb")
        # VAD-gated ASR: silence (incl. suppressed bleed) is never streamed into Whisper.
        multichannel_transcriber.feed(role, channel, arr, state.speaking, t)

    def _usb_vad(self, channel: int):
        vad = self._usb_vads.get(channel)
        if vad is None:
            vad, provider = make_channel_vad(want_silero=resolve_provider(True) == "silero")
            self._usb_vads[channel] = vad
            self._provider[channel] = provider
        return vad

    # -- meter (fallback) path + arbitration ---------------------------------
    async def _run(self) -> None:
        from app.mixer.service import mixer_service

        while self._running:
            try:
                await self._observe_once(mixer_service)
                self._observing_failed = False
            except Exception as e:  # noqa: BLE001 - the loop must outlive one bad pass
                self._observation_failed(e)
            await asyncio.sleep(self.poll_seconds)

    async def _observe_once(self, mixer) -> None:
        await self._recover_usb()
        usb_healthy = self._usb_healthy_fn()
        for role_channel in configured_role_channels():
            channel = role_channel.channel
            on_usb = usb_healthy is not None and usb_healthy(channel)
            self._arbitrate(channel, "usb" if on_usb else "meter")
            if not on_usb:
                self._observe_meter(channel, role_channel.role, mixer.channel_level(channel))

    def _observation_failed(self, error: Exception) -> None:
        """A pass that raised observed nothing: every role channel is unknown
        until a pass succeeds, so the last speech state is not left standing
        as if it were still being heard."""
        if not self._observing_failed:
            self._observing_failed = True
            logger.error("Audio observation failed; speech state unknown", error=type(error).__name__)
        with contextlib.suppress(Exception):
            for role_channel in configured_role_channels():
                self._record_unavailable(role_channel.channel, role_channel.role, source="observer")

    def _observe_meter(self, channel: int, role: str, level: Optional[float]) -> None:
        """One meter reading for a channel on the fallback path. ``level`` is
        None when the meter feed has nothing fresh for it."""
        if level is None:
            self._record_unavailable(channel, role, source="meter")
            return
        self._unavailable.discard(channel)
        vad = self._meter_vads.setdefault(channel, ChannelVAD())
        self._provider[channel] = "energy"
        previous = vad.speaking
        state = vad.update(level)
        self._record(channel, role, state.speaking, previous, source="meter")

    def _record_unavailable(self, channel: int, role: str, source: str) -> None:
        """No audio evidence for this channel: say so once, and say nothing
        about speech. The VAD is dropped, not fed silence, so the hold timer
        cannot turn the outage into "stopped speaking"."""
        self._meter_vads.pop(channel, None)
        observation = AudioObservation(
            channel=channel, speaker_role=role, speaking=False, available=False, confidence=0.0
        )
        service_context.record_audio(observation)
        self._update_speaking_map(role, channel, False, source, available=False)
        if channel in self._unavailable:
            return
        self._unavailable.add(channel)
        logger.warning("No audio for channel; speech state unknown", channel=channel, role=role)
        event_bus.publish(
            {"event": "AUDIO_UNAVAILABLE", "payload": observation.model_dump(mode="json")}
        )

    async def _recover_usb(self) -> None:
        """Reopen the USB device when it never opened or has gone quiet.

        One attempt per wait, and the wait doubles up to a cap, so an
        unplugged desk is not hammered. Channels go back to USB only when
        frames actually arrive again (``usb_capture.healthy``), which is what
        publishes ``PERCEPTION_RESTORED``.
        """
        if not settings.mgx_usb_enabled:
            return
        from app.audio.usb_capture import usb_capture

        if self._usb_active and not usb_capture.stalled:
            if any(usb_capture.healthy(rc.channel) for rc in configured_role_channels()):
                self._usb_retry_delay = USB_RECOVER_INITIAL_SECONDS
                self._usb_reopen_attempts = 0
            return
        now = time.monotonic()
        if now < self._usb_retry_at or not usb_capture.status().get("available"):
            return
        self._usb_retry_at = now + self._usb_retry_delay
        self._usb_retry_delay = min(self._usb_retry_delay * 2, USB_RECOVER_MAX_SECONDS)
        self._usb_reopen_attempts += 1
        try:
            self._usb_active = bool(await usb_capture.restart())
        except Exception as e:  # noqa: BLE001 (incl. UsbCaptureError: device still missing)
            self._usb_active = False
            log = logger.warning if self._usb_reopen_attempts == 1 else logger.debug
            log("MGX USB device not available; will try again", reason=str(e))
            return
        logger.info("MGX USB device reopened; waiting for frames", active=self._usb_active)

    def _usb_healthy_fn(self):
        if not self._usb_active:
            return None
        from app.audio.usb_capture import usb_capture

        return usb_capture.healthy

    def _arbitrate(self, channel: int, desired: str) -> None:
        current = self._source.get(channel)
        if current == desired:
            return
        if current is not None:  # not the first assignment for this channel
            if desired == "meter":
                self._emit_degraded(f"channel {channel} fell back to meter feed", channel=channel)
            else:
                event_bus.publish(
                    {"event": "PERCEPTION_RESTORED", "payload": {"channel": channel, "source": "usb"}}
                )
                logger.info("Perception restored", channel=channel)
        self._source[channel] = desired

    # -- shared record + transition emit -------------------------------------
    def _record(self, channel: int, role: str, speaking: bool, previous: bool, source: str) -> None:
        observation = AudioObservation(
            channel=channel,
            speaker_role=role,
            speaking=speaking,
            confidence=1.0 if speaking else 0.0,
        )
        service_context.record_audio(observation)
        self._update_speaking_map(role, channel, speaking, source)
        if speaking != previous:
            # Payload shape preserved from the pre-WO observer for subscriber
            # compatibility; degradation is signaled by PERCEPTION_* events.
            event_bus.publish(
                {
                    "event": "AUDIO_STARTED" if speaking else "AUDIO_STOPPED",
                    "payload": observation.model_dump(mode="json"),
                }
            )

    def _update_speaking_map(
        self, role: str, channel: int, speaking: bool, source: str, *, available: bool = True
    ) -> None:
        """Maintain speaking_roles[role]; mutate only on a state change."""
        now = time.time()
        entry = self.speaking_roles.get(role)
        if entry is None:
            self.speaking_roles[role] = {
                "speaking": speaking,
                "since": now,
                "last_spoke_at": now if speaking else None,
                "channel": channel,
                "source": source,
                "available": available,
            }
            return
        entry["available"] = available
        if entry["speaking"] == speaking:
            if speaking:
                entry["last_spoke_at"] = now
            if entry.get("source") != source:
                entry["source"] = source
            return
        entry["speaking"] = speaking
        entry["since"] = now
        entry["channel"] = channel
        entry["source"] = source
        if available:
            # A real start or end of speech both count as "spoke"; the audio
            # going away is neither.
            entry["last_spoke_at"] = now

    def _emit_degraded(self, reason: str, channel: Optional[int] = None) -> None:
        logger.warning("Perception degraded", reason=reason, channel=channel)
        event_bus.publish(
            {"event": "PERCEPTION_DEGRADED", "payload": {"reason": reason, "channel": channel}}
        )

    # -- status ---------------------------------------------------------------
    def perception_status(self) -> dict:
        capture = None
        if self._usb_active:
            from app.audio.usb_capture import usb_capture as _uc

            capture = _uc
        roles = {}
        for rc in configured_role_channels():
            source = self._source.get(rc.channel, "meter")
            age = capture.frame_age(rc.channel) if capture is not None else float("inf")
            level = self._levels.get(rc.channel)
            roles[rc.role] = {
                "channel": rc.channel,
                "source": source,
                "vad_provider": self._provider.get(rc.channel, "energy"),
                "asr": source == "usb" and multichannel_transcriber.transcribes(rc.role),
                "last_frame_age": None if age == float("inf") else round(age, 3),
                "rms_db": None if level is None else round(level[0], 1),
                "available": rc.channel not in self._unavailable,
                "bleed_suppressed": self._bleed_suppressed.get(rc.channel, 0),
            }
        status = {
            "usb_enabled": settings.mgx_usb_enabled,
            "usb_active": self._usb_active,
            "usb_reopen_attempts": self._usb_reopen_attempts,
            "channels": roles,
            "speaking_roles": {role: dict(v) for role, v in self.speaking_roles.items()},
        }
        if capture is not None:
            status["capture"] = capture.status()
        return status


# Module-level singleton
audio_observer = AudioObserver()
