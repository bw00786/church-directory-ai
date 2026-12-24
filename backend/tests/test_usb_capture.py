"""Tests for UsbMultichannelCapture (mocked PortAudio) — WO-MGX-USB-1 + hardening."""

import asyncio
import queue
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

import app.audio.usb_capture as uc
from app.audio.usb_capture import (
    StatefulResampler,
    UsbCaptureError,
    UsbMultichannelCapture,
    _resample_to_16k,
)


class FakeSd:
    """Minimal stand-in for the sounddevice module."""

    def __init__(self, devices, max_channels=8, ok_rates=(48000,)):
        self._devices = devices
        self._max = max_channels
        self._ok = ok_rates

    def query_devices(self, index=None):
        if index is None:
            return self._devices
        return self._devices[index]

    def check_input_settings(self, device=None, channels=None, samplerate=None, dtype=None):
        if samplerate not in self._ok:
            raise ValueError("unsupported rate")

    class InputStream:  # noqa: N801
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.time = 1000.0

        def start(self):
            pass

        def stop(self):
            pass

        def close(self):
            pass


def _capture(monkeypatch, fake):
    monkeypatch.setattr(uc, "sd", fake)
    cap = UsbMultichannelCapture()
    cap.enabled = True
    return cap


def _tone(freq: float, sr: int, seconds: float) -> np.ndarray:
    t = np.arange(int(sr * seconds)) / sr
    return np.sin(2 * np.pi * freq * t).astype(np.float32)


def _blocks(x: np.ndarray, n: int):
    return [x[i : i + n] for i in range(0, x.size, n)]


# --- resampler ---------------------------------------------------------------


def test_resample_to_16k_downsamples():
    # sr == target: unchanged.
    same = _resample_to_16k(np.ones(16000, dtype=np.float32), 16000)
    assert same.dtype == np.float32
    assert same.size == 16000
    # 48000 Hz -> 16000 Hz decimates by 3.
    out = _resample_to_16k(np.ones(48000, dtype=np.float32), 48000)
    assert out.size == 16000
    assert out.dtype == np.float32
    out2 = _resample_to_16k(np.ones(9600, dtype=np.float32), 48000)
    assert out2.size == 3200  # 9600 * 16000/48000


def test_resampler_is_continuous_across_block_boundaries():
    """Block-wise output must equal one-shot output: no phase reset per block."""
    sr = 48000
    x = _tone(1000.0, sr, 1.0)
    rs = StatefulResampler(sr, 16000)
    blockwise = np.concatenate([rs.process(b) for b in _blocks(x, 4800)])  # 100 ms blocks
    oneshot = StatefulResampler(sr, 16000).process(x)
    assert blockwise.size == oneshot.size == 16000
    np.testing.assert_allclose(blockwise, oneshot, atol=1e-6)

    # And it is the expected 1 kHz tone (after the constant filter delay).
    delay = rs.group_delay_seconds
    t_out = np.arange(blockwise.size) / 16000.0 - delay
    ideal = np.sin(2 * np.pi * 1000.0 * t_out)
    warm = 200  # skip the zero-history start-up transient
    assert np.max(np.abs(blockwise[warm:] - ideal[warm:])) < 1e-3

    # No discontinuity at a block edge: sample-to-sample steps at the boundary
    # are bounded by the tone's own maximum slope.
    max_step = 2 * np.sin(np.pi * 1000.0 / 16000.0) + 1e-3
    for edge in (1600, 3200, 4800):
        assert abs(blockwise[edge] - blockwise[edge - 1]) <= max_step


def test_resampler_rejects_aliasing_above_nyquist():
    """A 20 kHz tone must not fold into the 16 kHz band (>40 dB attenuation)."""
    sr = 48000
    x = _tone(20000.0, sr, 1.0)
    rs = StatefulResampler(sr, 16000)
    out = np.concatenate([rs.process(b) for b in _blocks(x, 4800)])
    in_rms = np.sqrt(np.mean(np.square(x)))
    out_rms = np.sqrt(np.mean(np.square(out[400:])))
    attenuation_db = 20 * np.log10(max(out_rms, 1e-12) / in_rms)
    assert attenuation_db < -40.0


def test_resampler_handles_non_integer_ratio():
    rs = StatefulResampler(44100, 16000)
    assert (rs.L, rs.M) == (160, 441)
    x = _tone(1000.0, 44100, 1.0)
    out = np.concatenate([rs.process(b) for b in _blocks(x, 4410)])
    assert out.size == 16000
    t_out = np.arange(out.size) / 16000.0 - rs.group_delay_seconds
    assert np.max(np.abs(out[2000:] - np.sin(2 * np.pi * 1000.0 * t_out)[2000:])) < 1e-3


def test_resampler_tiny_blocks_accumulate():
    rs = StatefulResampler(48000, 16000)
    x = _tone(500.0, 48000, 0.1)
    out = np.concatenate([rs.process(b) for b in _blocks(x, 1)])  # one sample at a time
    oneshot = StatefulResampler(48000, 16000).process(x)
    np.testing.assert_allclose(out, oneshot, atol=1e-6)


# --- device / channel map ---------------------------------------------------


def test_device_selection_by_name(monkeypatch):
    devices = [
        {"name": "Built-in Mic", "max_input_channels": 2, "default_samplerate": 44100},
        {"name": "MGX16 USB MAIN", "max_input_channels": 22, "default_samplerate": 48000},
    ]
    cap = _capture(monkeypatch, FakeSd(devices))
    cap.device_index = None
    assert cap._resolve_device() == 1


def test_device_selection_by_index(monkeypatch):
    cap = _capture(monkeypatch, FakeSd([{"name": "x", "max_input_channels": 22}]))
    cap.device_index = 0
    assert cap._resolve_device() == 0


def test_channel_map_out_of_range_refuses(monkeypatch):
    # Device exposes fewer channels than the configured max role channel.
    fake = FakeSd([{"name": "MGX", "max_input_channels": 4, "default_samplerate": 48000}])
    cap = _capture(monkeypatch, fake)
    cap.device_index = 0
    cap._max_channel = 8  # e.g. congregation on ch 8

    with pytest.raises(UsbCaptureError):
        asyncio.run(cap.start())


def test_dispatch_extracts_correct_channels(monkeypatch):
    cap = _capture(monkeypatch, FakeSd([{"name": "MGX", "max_input_channels": 22}]))
    cap._sample_rate = 16000
    received = []
    cap.subscribe(lambda role, ch, samples, t: received.append((role, ch, samples.copy())))

    # Block where each column equals its (1-based) channel number.
    block = np.zeros((100, cap._max_channel), dtype=np.float32)
    for col in range(cap._max_channel):
        block[:, col] = col + 1
    cap._dispatch_block(block)

    got = {(role, ch): samples[0] for role, ch, samples in received}
    for rc in cap._role_channels:
        assert got[(rc.role, rc.channel)] == float(rc.channel)


def test_dispatch_resamples_each_channel_statefully(monkeypatch):
    cap = _capture(monkeypatch, FakeSd([{"name": "MGX", "max_input_channels": 22}]))
    cap._sample_rate = 48000
    ch = cap._role_channels[0].channel
    received = []
    cap.subscribe(lambda role, c, samples, t: received.append(samples) if c == ch else None)

    tone = _tone(1000.0, 48000, 0.5)
    for b in _blocks(tone, 4800):
        block = np.zeros((b.size, cap._max_channel), dtype=np.float32)
        block[:, ch - 1] = b
        cap._dispatch_block(block)
    out = np.concatenate(received)
    assert out.size == 8000
    oneshot = StatefulResampler(48000, 16000).process(tone)
    np.testing.assert_allclose(out, oneshot, atol=1e-6)


def test_stall_detection(monkeypatch):
    cap = _capture(monkeypatch, FakeSd([{"name": "MGX", "max_input_channels": 22}]))
    cap.stall_seconds = 2.0
    cap._running = True
    cap._sample_rate = 16000
    ch = cap._role_channels[0].channel
    assert cap.healthy(ch) is False  # no frames yet

    cap._dispatch_block(np.ones((10, cap._max_channel), dtype=np.float32))
    assert cap.healthy(ch) is True
    assert cap.frame_age(ch) < 2.0


# --- timestamps --------------------------------------------------------------


def test_adc_timestamp_mapped_to_monotonic_domain(monkeypatch):
    cap = _capture(monkeypatch, FakeSd([{"name": "MGX", "max_input_channels": 22}]))
    cap._stream = FakeSd.InputStream()
    cap._stream.time = 1000.0  # stream clock "now"

    before = time.monotonic()
    ts = cap._block_timestamp(SimpleNamespace(inputBufferAdcTime=999.9))  # block hit ADC 100 ms ago
    after = time.monotonic()
    assert cap._clock_source == "adc"
    assert before - 0.1 - 0.01 <= ts <= after - 0.1 + 0.01

    # Offset is measured once; later blocks use it even as the stream clock advances.
    offset = cap._clock_offset
    cap._stream.time = 1005.0
    ts2 = cap._block_timestamp(SimpleNamespace(inputBufferAdcTime=1001.0))
    assert cap._clock_offset == offset
    assert ts2 == pytest.approx(1001.0 + offset)
    assert cap.status()["clock_source"] == "adc"


def test_timestamp_falls_back_to_monotonic_without_adc_time(monkeypatch):
    cap = _capture(monkeypatch, FakeSd([{"name": "MGX", "max_input_channels": 22}]))
    cap._stream = FakeSd.InputStream()
    before = time.monotonic()
    ts = cap._block_timestamp(SimpleNamespace(inputBufferAdcTime=0.0))
    assert before <= ts <= time.monotonic()
    assert cap._clock_source == "monotonic"
    ts_none = cap._block_timestamp(None)
    assert ts_none >= before


def test_callback_timestamp_propagates_to_subscribers(monkeypatch):
    cap = _capture(monkeypatch, FakeSd([{"name": "MGX", "max_input_channels": 22}]))
    cap._sample_rate = 16000
    cap._stream = FakeSd.InputStream()
    cap._on_audio(np.ones((16, cap._max_channel), dtype=np.float32), 16, SimpleNamespace(inputBufferAdcTime=999.5), None)
    block, ts = cap._queue.get_nowait()
    assert ts == pytest.approx(999.5 + cap._clock_offset)


# --- drops ---------------------------------------------------------------------


def test_queue_overflow_is_counted_not_swallowed(monkeypatch):
    cap = _capture(monkeypatch, FakeSd([{"name": "MGX", "max_input_channels": 22}]))
    cap._queue = queue.Queue(maxsize=1)
    block = np.zeros((16, cap._max_channel), dtype=np.float32)
    cap._on_audio(block, 16, None, None)
    cap._on_audio(block, 16, None, None)
    cap._on_audio(block, 16, None, None)
    assert cap.dropped_blocks == 2
    status = cap.status()
    assert status["dropped_blocks"] == 2
    assert status["blocks_received"] == 3
    assert status["queue_depth"] == 1


# --- drain thread ----------------------------------------------------------------


async def test_single_drain_thread_posts_frames_to_loop(monkeypatch):
    cap = _capture(monkeypatch, FakeSd([{"name": "MGX", "max_input_channels": 22}]))
    cap._sample_rate = 16000
    cap._loop = asyncio.get_running_loop()
    cap._running = True
    received = []
    threads = set()

    def on_frame(role, ch, samples, t):
        threads.add(threading.current_thread().name)
        received.append((ch, t))

    cap.subscribe(on_frame)
    thread = threading.Thread(target=cap._drain_loop, daemon=True)
    thread.start()
    try:
        for i in range(3):
            cap._queue.put((np.ones((160, cap._max_channel), dtype=np.float32), 100.0 + i))
        deadline = time.monotonic() + 2.0
        while len(received) < 3 * len(cap._role_channels) and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
    finally:
        cap._running = False
        thread.join(2.0)

    assert len(received) == 3 * len(cap._role_channels)
    assert sorted({t for _, t in received}) == [100.0, 101.0, 102.0]
    # Subscribers run on the loop thread, not on the drain thread.
    assert threads == {threading.current_thread().name}
    assert cap.status()["blocks_dispatched"] == 3


# --- M03: the USB device is missing, wrong, or comes back ----------------------


class HostApiSd(FakeSd):
    """FakeSd whose devices belong to named host APIs, as on Windows."""

    HOST_APIS = ["MME", "Windows WASAPI", "ASIO"]

    def query_hostapis(self, index):
        return {"name": self.HOST_APIS[index]}


def _desk(name="Yamaha MGX16", inputs=16, hostapi=1):
    return {"name": name, "max_input_channels": inputs, "hostapi": hostapi, "default_samplerate": 48000}


LAPTOP_MIC = {"name": "Microphone Array (Realtek)", "max_input_channels": 2, "hostapi": 0}
SPEAKERS = {"name": "Yamaha MGX16 Out", "max_input_channels": 0, "hostapi": 1}


def _warnings(monkeypatch):
    lines = []
    monkeypatch.setattr(uc.logger, "warning", lambda message, **fields: lines.append((message, fields)))
    return lines


def test_m03_missing_desk_is_an_error_not_the_default_microphone(monkeypatch):
    cap = _capture(monkeypatch, HostApiSd([LAPTOP_MIC]))
    cap.device_name, cap.device_index = "MGX", None
    with pytest.raises(UsbCaptureError, match="no input device matching name 'MGX'"):
        cap._resolve_device()


def test_m03_empty_device_name_never_matches_everything(monkeypatch):
    """'' is a substring of every name: it used to select the first input device."""
    cap = _capture(monkeypatch, HostApiSd([LAPTOP_MIC, _desk()]))
    cap.device_name, cap.device_index = "", None
    with pytest.raises(UsbCaptureError, match="default microphone is never used"):
        cap._resolve_device()


def test_m03_index_that_does_not_exist_is_refused(monkeypatch):
    cap = _capture(monkeypatch, HostApiSd([LAPTOP_MIC]))
    cap.device_index = 7
    with pytest.raises(UsbCaptureError, match="no audio device at MGX_USB_DEVICE_INDEX=7"):
        cap._resolve_device()


def test_m03_output_only_device_is_refused(monkeypatch):
    cap = _capture(monkeypatch, HostApiSd([SPEAKERS, _desk()]))
    cap.device_index = 0
    with pytest.raises(UsbCaptureError, match="has no inputs"):
        cap._resolve_device()
    cap.device_index, cap.device_name = None, "MGX"
    assert cap._resolve_device() == 1, "the name match skips the output-only twin"


def test_m03_index_pointing_at_another_device_is_flagged(monkeypatch):
    lines = _warnings(monkeypatch)
    cap = _capture(monkeypatch, HostApiSd([LAPTOP_MIC, _desk()]))
    cap.device_name, cap.device_index = "MGX", 0  # indexes moved after a replug
    assert cap._resolve_device() == 0, "the explicit index is still the operator's choice"
    assert len(lines) == 1 and lines[0][1]["device"] == LAPTOP_MIC["name"]


def test_m03_duplicate_names_pick_the_one_that_carries_the_channel_map(monkeypatch):
    lines = _warnings(monkeypatch)
    devices = [_desk(inputs=2, hostapi=0), _desk(inputs=16, hostapi=1), _desk(inputs=16, hostapi=2)]
    cap = _capture(monkeypatch, HostApiSd(devices))
    cap.device_name, cap.device_index = "MGX", None
    cap._max_channel = 8

    assert cap._resolve_device() == 1, "not the 2-channel MME entry that is listed first"
    listed = lines[0][1]["candidates"]
    assert [c["host_api"] for c in listed] == ["MME", "Windows WASAPI", "ASIO"]
    assert lines[0][1]["chosen"] == 1


def test_m03_host_api_setting_pins_one_of_the_duplicates(monkeypatch):
    lines = _warnings(monkeypatch)
    devices = [_desk(inputs=2, hostapi=0), _desk(inputs=16, hostapi=1), _desk(inputs=16, hostapi=2)]
    cap = _capture(monkeypatch, HostApiSd(devices))
    cap.device_name, cap.device_index, cap.host_api = "MGX", None, "asio"
    assert cap._resolve_device() == 2
    assert lines == [], "one match: nothing ambiguous to report"

    cap.host_api = "CoreAudio"
    with pytest.raises(UsbCaptureError, match="on host API 'CoreAudio'"):
        cap._resolve_device()


def test_m03_sample_rate_the_device_refuses_is_an_error(monkeypatch):
    cap = _capture(monkeypatch, HostApiSd([_desk()], ok_rates=(44100,)))
    cap.configured_rate = 96000
    with pytest.raises(UsbCaptureError, match="no usable sample rate"):
        cap._negotiate_rate(0, {"default_samplerate": 48000})


async def test_m03_unplugged_device_is_stalled_and_restart_reopens_it(monkeypatch):
    fake = HostApiSd([_desk()])
    refreshed = []
    fake._terminate = lambda: refreshed.append("terminate")
    fake._initialize = lambda: refreshed.append("initialize")
    cap = _capture(monkeypatch, fake)
    cap.device_name, cap.device_index, cap.stall_seconds = "MGX", None, 0.05

    assert await cap.start() is True
    assert cap.stalled is False, "it has only just started"
    await asyncio.sleep(0.08)
    assert cap.stalled is True, "no frame on any role channel: the device has gone"
    assert cap.status()["stalled"] is True

    assert await cap.restart() is True
    assert refreshed == [], "a device that is still listed is simply reopened"
    assert cap.stalled is False
    assert cap.status()["device_opened"] == "Yamaha MGX16"

    fake._devices = [LAPTOP_MIC]  # still unplugged at the next attempt
    with pytest.raises(UsbCaptureError):
        await cap.restart()
    assert refreshed == ["terminate", "initialize"], "not listed: PortAudio re-reads its devices"
    assert cap.running is False
    await cap.stop()


async def test_m03_a_desk_plugged_in_after_startup_is_found_by_relisting(monkeypatch):
    fake = HostApiSd([LAPTOP_MIC])
    fake._terminate = lambda: None
    fake._initialize = lambda: setattr(fake, "_devices", [_desk()])  # now it is listed
    cap = _capture(monkeypatch, fake)
    cap.device_name, cap.device_index = "MGX", None

    assert await cap.restart() is True
    assert cap.status()["device_opened"] == "Yamaha MGX16"
    await cap.stop()


@pytest.mark.parametrize("holder", ["identity", "headset"])
async def test_m03_the_device_list_is_not_reread_under_another_stream(monkeypatch, holder):
    """Re-reading the list closes every PortAudio stream in the process: it
    would cut identity capture, or a prompt in the operator's headset."""
    import sys

    fake = HostApiSd([LAPTOP_MIC])
    refreshed = []
    fake._terminate = lambda: refreshed.append("terminate")
    fake._initialize = lambda: refreshed.append("initialize")
    cap = _capture(monkeypatch, fake)
    cap.device_name, cap.device_index = "MGX", None
    identity = SimpleNamespace(audio_capture_service=SimpleNamespace(running=holder == "identity"))
    playback = SimpleNamespace(stream=object() if holder == "headset" else None)
    monkeypatch.setitem(sys.modules, "app.identity.audio_capture", identity)
    monkeypatch.setitem(
        sys.modules, "app.voice.service", SimpleNamespace(_service=SimpleNamespace(playback=playback))
    )

    for _ in range(2):
        with pytest.raises(UsbCaptureError):
            await cap.restart()

    assert refreshed == []
    assert cap.running is False


async def test_m03_observer_reopens_with_a_growing_delay(monkeypatch):
    import app.audio.audio_observer as ao

    clock = {"t": 100.0}
    monkeypatch.setattr(ao.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(ao.settings, "mgx_usb_enabled", True)
    attempts = []

    async def restart():
        attempts.append(clock["t"])
        raise UsbCaptureError("no input device matching name 'MGX'")

    capture = SimpleNamespace(
        stalled=True, restart=restart, healthy=lambda channel: False, status=lambda: {"available": True}
    )
    monkeypatch.setattr(uc, "usb_capture", capture)
    observer = ao.AudioObserver()
    observer._usb_active = True

    for _ in range(400):  # 100 s of 0.25 s polls
        await observer._recover_usb()
        clock["t"] += 0.25

    assert [round(t - 100.0) for t in attempts] == [0, 5, 15, 35, 75], "5, 10, 20, 40 s apart"
    assert observer._usb_active is False
    assert observer.perception_status()["usb_reopen_attempts"] == 5

    async def reopened():
        return True

    capture.restart = reopened
    clock["t"] += 60.0
    await observer._recover_usb()
    assert observer._usb_active is True
    capture.stalled, capture.healthy = False, lambda channel: True
    await observer._recover_usb()
    assert observer._usb_retry_delay == ao.USB_RECOVER_INITIAL_SECONDS, "frames again: start over"


async def test_m03_identity_capture_never_opens_the_default_microphone(monkeypatch):
    import app.identity.audio_capture as capture_module

    opened = []

    class Sd:
        class InputStream:  # noqa: N801
            def __init__(self, **kwargs):
                opened.append(kwargs)

            def start(self):
                pass

            def stop(self):
                pass

            def close(self):
                pass

    monkeypatch.setattr(capture_module, "sd", Sd)
    service = capture_module.AudioCaptureService()
    service.enabled = True
    for unset in (None, "", "  "):
        service.device = unset
        await service.start()
        assert service.running is False
    assert opened == [], "no device named: nothing is opened"

    service.device = "Yamaha MGX16"
    await service.start()
    assert service.running is True and opened[0]["device"] == "Yamaha MGX16"
    await service.stop()
