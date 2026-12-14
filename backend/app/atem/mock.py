"""Mock ATEM implementation for testing and development."""

import time
from datetime import datetime
from typing import Dict, Any, Optional

from app.logging_config import get_logger

logger = get_logger(__name__)


class MockAtemClient:
    """Simulates an ATEM device for testing."""
    
    def __init__(self):
        """Initialize mock ATEM with default state."""
        self._connected = False
        # Real ATEM Mini SDK input ids: HDMI 1..4 are ids 1..4 (0 is Black).
        # These match ``settings.atem_camera1_input`` / ``atem_camera2_input``.
        self._program_input = 1
        self._preview_input = 2
        self._streaming = False
        self._recording = False
        self._transition_in_progress = False
        # Stream telemetry simulation (see stream_diagnostics / simulate_stream_fault).
        self._stream_started_at: Optional[float] = None
        self._stream_fault = "none"
        self._fault_started_at: Optional[float] = None
        self._stream_key_configured = True
        self._stream_events: list[dict] = []
        # Number of status() polls an AUTO transition stays "in progress".
        self.auto_transition_polls = 1
        self._transition_polls_left = 0
        
        # Default inputs for the church setup (HDMI 1 = PTZOptics, HDMI 2 = EasyWorship laptop).
        self._inputs = [
            {"id": 1, "name": "PTZOptics Camera", "short_name": "PTZ", "type": "HDMI", "connected": True},
            {"id": 2, "name": "EasyWorship Slides", "short_name": "EW", "type": "HDMI", "connected": True},
            {"id": 3, "name": "Camera 3", "short_name": "CAM3", "type": "HDMI", "connected": True},
            {"id": 4, "name": "Camera 4", "short_name": "CAM4", "type": "HDMI", "connected": True},
        ]

        # Mic/audio input channels (Fairlight audio on the real ATEM).
        self._audio_channels = [
            {"id": 1, "name": "Mic 1", "muted": False},
            {"id": 2, "name": "Mic 2", "muted": False},
        ]
    
    async def connect(self, atem_ip: str) -> bool:
        """Simulate connection to ATEM.
        
        Args:
            atem_ip: IP address (ignored in mock).
            
        Returns:
            True (always succeeds in mock).
        """
        self._connected = True
        logger.info("Mock ATEM connected", atem_ip=atem_ip)
        return True
    
    async def disconnect(self) -> bool:
        """Simulate disconnection from ATEM.
        
        Returns:
            True (always succeeds).
        """
        self._connected = False
        logger.info("Mock ATEM disconnected")
        return True
    
    async def status(self) -> Dict[str, Any]:
        """Get current ATEM state.
        
        Returns:
            ATEM state dictionary.
        """
        in_progress = self._transition_in_progress
        if in_progress:
            # Like the real switcher, the flag clears once the transition has run
            # (reported as in-progress for ``auto_transition_polls`` polls).
            self._transition_polls_left -= 1
            if self._transition_polls_left <= 0:
                self._transition_in_progress = False
        return {
            "connected": self._connected,
            "program_input": self._program_input,
            "preview_input": self._preview_input,
            "streaming": self._streaming,
            "recording": self._recording,
            "inputs": [
                {**inp, "program_tally": inp["id"] == self._program_input,
                 "preview_tally": inp["id"] == self._preview_input}
                for inp in self._inputs
            ],
            "audio_channels": self._audio_channels,
            "transition_in_progress": in_progress,
            "capabilities": {"audio_mute": True},
            "timestamp": datetime.now().isoformat(),
        }
    
    async def set_mic_muted(self, mic_id: int, muted: bool) -> Dict[str, Any]:
        """Mute/unmute a mic channel.

        Args:
            mic_id: Audio channel id (see ``self._audio_channels``).
            muted: True to mute, False to unmute.

        Returns:
            Result dictionary.
        """
        if not self._connected:
            return {"ok": False, "error": "Not connected"}

        channel = next((c for c in self._audio_channels if c["id"] == mic_id), None)
        if channel is None:
            return {"ok": False, "error": f"Invalid mic: {mic_id}"}

        channel["muted"] = muted
        logger.info("Mic mute changed", mic_id=mic_id, muted=muted)
        return {"ok": True, "mic_id": mic_id, "muted": muted}
    
    async def set_program(self, input_id: int) -> Dict[str, Any]:
        """Set program input.
        
        Args:
            input_id: Input ID to switch to.
            
        Returns:
            Result dictionary.
        """
        if not self._connected:
            return {"ok": False, "error": "Not connected"}
        
        if not any(inp["id"] == input_id for inp in self._inputs):
            return {"ok": False, "error": f"Invalid input: {input_id}"}
        
        old_program = self._program_input
        self._program_input = input_id
        logger.info("Program switched", from_input=old_program, to_input=input_id)
        
        return {"ok": True, "program_input": input_id}
    
    async def set_preview(self, input_id: int) -> Dict[str, Any]:
        """Set preview input.
        
        Args:
            input_id: Input ID to preview.
            
        Returns:
            Result dictionary.
        """
        if not self._connected:
            return {"ok": False, "error": "Not connected"}
        
        if not any(inp["id"] == input_id for inp in self._inputs):
            return {"ok": False, "error": f"Invalid input: {input_id}"}
        
        old_preview = self._preview_input
        self._preview_input = input_id
        logger.info("Preview switched", from_input=old_preview, to_input=input_id)
        
        return {"ok": True, "preview_input": input_id}
    
    async def cut(self) -> Dict[str, Any]:
        """Perform CUT transition.
        
        Returns:
            Result dictionary.
        """
        if not self._connected:
            return {"ok": False, "error": "Not connected"}
        
        # In a real ATEM, CUT swaps program and preview immediately.
        old_program = self._program_input
        self._program_input, self._preview_input = self._preview_input, old_program
        
        logger.info("Cut transition", from_input=old_program, to_input=self._program_input)
        
        return {"ok": True}
    
    async def auto(self) -> Dict[str, Any]:
        """Perform AUTO transition.
        
        Returns:
            Result dictionary.
        """
        if not self._connected:
            return {"ok": False, "error": "Not connected"}
        
        # In a real ATEM, AUTO performs a timed transition: program and
        # preview swap and ``transition_in_progress`` stays set for a while
        # (here: ``auto_transition_polls`` status() calls).
        old_program = self._program_input
        self._transition_in_progress = self.auto_transition_polls > 0
        self._transition_polls_left = self.auto_transition_polls
        
        self._program_input, self._preview_input = self._preview_input, old_program
        
        logger.info("Auto transition", from_input=old_program, to_input=self._program_input)
        
        return {"ok": True}
    
    async def start_stream(self) -> Dict[str, Any]:
        """Start streaming.
        
        Returns:
            Result dictionary.
        """
        if not self._connected:
            return {"ok": False, "error": "Not connected"}
        
        if self._streaming:
            return {"ok": False, "error": "Already streaming"}
        
        self._streaming = True
        self._stream_started_at = time.monotonic()
        self._record_stream_event("streaming")
        logger.info("Streaming started")
        
        return {"ok": True}
    
    async def stop_stream(self) -> Dict[str, Any]:
        """Stop streaming.
        
        Returns:
            Result dictionary.
        """
        if not self._connected:
            return {"ok": False, "error": "Not connected"}
        
        if not self._streaming:
            return {"ok": False, "error": "Not streaming"}
        
        self._streaming = False
        self._stream_started_at = None
        self._record_stream_event("idle")
        logger.info("Streaming stopped")
        
        return {"ok": True}
    
    async def start_recording(self) -> Dict[str, Any]:
        """Start recording.
        
        Returns:
            Result dictionary.
        """
        if not self._connected:
            return {"ok": False, "error": "Not connected"}
        
        if self._recording:
            return {"ok": False, "error": "Already recording"}
        
        self._recording = True
        logger.info("Recording started")
        
        return {"ok": True}
    
    async def stop_recording(self) -> Dict[str, Any]:
        """Stop recording.
        
        Returns:
            Result dictionary.
        """
        if not self._connected:
            return {"ok": False, "error": "Not connected"}
        
        if not self._recording:
            return {"ok": False, "error": "Not recording"}
        
        self._recording = False
        logger.info("Recording stopped")
        
        return {"ok": True}

    # ------------------------------------------------------------------
    # Stream telemetry (mirrors the bridge's GET /stream/diagnostics)
    # ------------------------------------------------------------------
    STREAM_FAULTS = ("none", "outbound_blocked", "slow_upload", "key_missing")
    FRAME_RATE = 30

    def _record_stream_event(self, state: str, error: str = "none") -> None:
        self._stream_events.append({"timestamp": int(time.time()), "state": state, "error": error})
        del self._stream_events[:-50]

    def simulate_stream_fault(self, fault: str) -> None:
        """Rehearse a livestream failure without hardware.

        ``outbound_blocked`` reproduces the Dec 2026 incident: on air, timer
        frozen, cache climbing to 100%. ``slow_upload``: timer advances but the
        cache builds. ``key_missing``: no stream key configured. ``none`` clears.
        """
        if fault not in self.STREAM_FAULTS:
            raise ValueError(f"unknown stream fault {fault!r}; expected one of {self.STREAM_FAULTS}")
        self._stream_fault = fault
        self._fault_started_at = time.monotonic()
        self._stream_key_configured = fault != "key_missing"
        logger.info("Mock stream fault set", fault=fault)

    async def stream_diagnostics(self) -> Dict[str, Any]:
        now = time.monotonic()
        on_air = self._connected and self._streaming and self._stream_started_at is not None
        fault_age = now - (self._fault_started_at or now)
        cache = 0.02 if on_air else 0.0
        bitrate = 4_000_000 if on_air else 0
        duration = int((now - self._stream_started_at) * self.FRAME_RATE) if on_air else 0
        if on_air and self._stream_fault == "outbound_blocked":
            # Frozen at the moment the fault began; cache fills ~5%/s.
            duration = int(max((self._fault_started_at or now) - self._stream_started_at, 0) * self.FRAME_RATE)
            cache = min(1.0, 0.05 * fault_age)
        elif on_air and self._stream_fault == "slow_upload":
            cache = min(0.95, 0.4 + 0.02 * fault_age)
            bitrate = 1_200_000
        seconds, frames = divmod(duration, self.FRAME_RATE)
        minutes, seconds = divmod(seconds, 60)
        hours, minutes = divmod(minutes, 60)
        return {
            "supported": True,
            "sdk_connected": self._connected,
            "is_streaming": on_air,
            "state": "streaming" if on_air else "idle",
            "error": "none",
            "cache_used": round(cache, 3),
            "encoding_bitrate_bps": bitrate,
            "duration_frames": duration,
            "timecode": f"{hours:02d}:{minutes:02d}:{seconds:02d}:{frames:02d}",
            "service_name": "Restream.io",
            "url_host": "live.restream.io",
            "key_configured": self._stream_key_configured,
            "video_bitrate_low_bps": 3_000_000,
            "video_bitrate_high_bps": 6_000_000,
            "can_stream_rtmps": True,
            "last_status_change": self._stream_events[-1]["timestamp"] if self._stream_events else 0,
            "timestamp": int(time.time()),
            "recent_events": list(self._stream_events),
        }
