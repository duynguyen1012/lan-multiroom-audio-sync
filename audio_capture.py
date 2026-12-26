"""Windows WASAPI Loopback audio capture engine, codecs, Pink Noise, Mic meter & Local Output Delay.

Binary packet layout (Little-Endian, 16-byte header + payload):
    <IdHBB
    - seq (uint32, 4 bytes): monotonic packet sequence number
    - server_ts_ms (float64, 8 bytes): server monotonic timestamp in milliseconds
    - sample_rate (uint16, 2 bytes): output sample rate (e.g. 48000, 44100)
    - channels (uint8, 1 byte): 1 (Mono) or 2 (Stereo)
    - flags (uint8, 1 byte):
        bit 0 (0x01) = Click Test metronome audio
        bit 1 (0x02) = Pink Noise (Auto Leveling calibration)
        bit 2 (0x04) = Payload encoded as Stereo IMA-ADPCM 4-bit (8-byte header + N bytes)
    - payload (offset 16): interleaved int16 PCM, OR self-contained Stereo IMA-ADPCM block
"""

from __future__ import annotations

import asyncio
import collections
import math
import re
import struct
import threading
import time
from typing import Any, Callable

import numpy as np

from ima_adpcm import StereoImaAdpcmEncoder

try:
    import pyaudiowpatch as pyaudio
except ImportError:  # pragma: no cover - surfaced clearly at runtime
    pyaudio = None  # type: ignore[assignment]

HEADER_STRUCT = struct.Struct("<IdHBB")
HEADER_SIZE = HEADER_STRUCT.size  # 16 bytes
FLAG_CLICK_TEST = 0x01
FLAG_PINK_NOISE = 0x02
FLAG_CODEC_ADPCM = 0x04

AUDIO_MODES = ("stereo_pcm", "mono_pcm", "stereo_adpcm")

CHUNK_DURATION_SEC = 0.020  # 20ms per packet
DTX_HOLD_SEC = 1.5  # Pause transmitting all-zero PCM after 1.5s digital silence
DIGITAL_SILENCE_THRESH = 2  # int16 LSB threshold (<= 2/32768 ~ -84 dBFS)
INV_32768 = 1.0 / 32768.0
SERVER_START_PERF = time.perf_counter()

VIRTUAL_DEVICE_RE = re.compile(
    r"(vb-audio|cable|virtual|voicemeeter|blackhole|vac|line 1|hi-fi cable)",
    re.IGNORECASE,
)
NON_MIC_INPUT_RE = re.compile(
    r"(stereo mix|what u hear|wave out mix|loopback)",
    re.IGNORECASE,
)
PHYSICAL_MIC_RE = re.compile(
    r"(microphone|mic|array|headset)",
    re.IGNORECASE,
)


def is_virtual_device_name(name: str) -> bool:
    """Return True if the Windows audio device name looks like a virtual cable."""
    return bool(name and VIRTUAL_DEVICE_RE.search(name))


def select_preferred_input_device(
    inputs: list[dict[str, Any]],
    default_in_idx: int | None,
) -> tuple[list[dict[str, Any]], int | None]:
    """Sort WASAPI inputs prioritizing physical microphones over virtual cables like CABLE Output."""
    if not inputs:
        return [], None

    scored: list[tuple[int, dict[str, Any]]] = []
    for raw in inputs:
        item = dict(raw)
        name = str(item.get("name", ""))
        is_virt = is_virtual_device_name(name) or bool(NON_MIC_INPUT_RE.search(name))
        item["is_virtual"] = is_virt
        item["is_default_windows"] = item.get("index") == default_in_idx

        score = 0
        if is_virt:
            score -= 100
        elif PHYSICAL_MIC_RE.search(name):
            score += 50
        if item.get("index") == default_in_idx and not is_virt:
            score += 30
        scored.append((score, item))

    scored.sort(key=lambda pair: pair[0], reverse=True)
    sorted_inputs = [pair[1] for pair in scored]
    for pos, item in enumerate(sorted_inputs):
        item["is_default"] = (pos == 0 and not item.get("is_virtual", False))
    best_idx = sorted_inputs[0]["index"]
    return sorted_inputs, best_idx


def apply_volume_soft_clip(samples_i16: np.ndarray, volume: float) -> np.ndarray:
    """Apply 0%..200% gain with smooth tanh soft-clipper above knee 0.75 to prevent harsh clipping."""
    vol = max(0.0, min(2.0, float(volume)))
    if vol <= 0.001:
        return np.zeros_like(samples_i16, dtype="<i2")
    if abs(vol - 1.0) < 0.001:
        return np.ascontiguousarray(samples_i16, dtype="<i2")

    x = (samples_i16.astype(np.float32) * INV_32768) * vol
    if vol > 1.0:
        knee = 0.75
        ax = np.abs(x)
        over = ax > knee
        if np.any(over):
            y = x.copy()
            y[over] = np.sign(x[over]) * (
                knee + (1.0 - knee) * np.tanh((ax[over] - knee) / (1.0 - knee))
            )
            x = y
    return np.ascontiguousarray((np.clip(x, -1.0, 1.0) * 32767.0).astype("<i2"))


def _strip_loopback_suffix(name: str) -> str:
    """Strip trailing '[Loopback]' marker added by PyAudioWPatch."""
    return re.sub(r"\s*\[Loopback\]\s*$", "", name or "", flags=re.IGNORECASE).strip()


def server_now_ms() -> float:
    """Return monotonic server timestamp in milliseconds since module import."""
    return (time.perf_counter() - SERVER_START_PERF) * 1000.0


def _compute_decimation(native_sr: int) -> tuple[int, int]:
    """Compute (decimate_factor, output_sample_rate) keeping Wi-Fi & Safari friendly."""
    if native_sr <= 0:
        return 1, 48000
    if native_sr % 48000 == 0 and native_sr > 48000:
        return native_sr // 48000, 48000
    if native_sr % 44100 == 0 and native_sr > 44100:
        return native_sr // 44100, 44100
    if native_sr > 65535:
        factor = max(2, math.ceil(native_sr / 48000))
        return factor, native_sr // factor
    return 1, native_sr


def _build_click_cycles_i16(sample_rate: int) -> tuple[np.ndarray, np.ndarray]:
    """Precompute 1-second mono and stereo contiguous int16 metronome click cycles."""
    cycle_f32 = np.zeros(sample_rate, dtype=np.float32)
    tick_len = min(sample_rate, max(1, int(round(sample_rate * 0.015))))
    t = np.arange(tick_len, dtype=np.float32) / float(sample_rate)
    attack_len = max(1, int(round(sample_rate * 0.001)))
    env = np.exp(-t / 0.0032).astype(np.float32)
    env[:attack_len] *= np.linspace(0.0, 1.0, attack_len, dtype=np.float32)
    wave = (
        np.sin(2.0 * np.pi * 1800.0 * t)
        + 0.35 * np.sin(2.0 * np.pi * 3600.0 * t)
    ) * env * 0.72
    cycle_f32[:tick_len] = wave.astype(np.float32)

    mono_i16 = np.ascontiguousarray(
        (np.clip(cycle_f32, -1.0, 1.0) * 32767.0).astype("<i2")
    )
    stereo_i16 = np.ascontiguousarray(
        np.column_stack((mono_i16, mono_i16)).astype("<i2")
    )
    return mono_i16, stereo_i16


def _build_pink_noise_cycles_i16(sample_rate: int) -> tuple[np.ndarray, np.ndarray]:
    """Generate seamless 1-second band-limited Pink Noise (150Hz-8kHz, -3dB/oct) cycles."""
    rng = np.random.default_rng(42)
    white = rng.standard_normal(sample_rate).astype(np.float64)
    spec = np.fft.rfft(white)
    freqs = np.fft.rfftfreq(sample_rate, d=1.0 / float(sample_rate))

    shape = np.zeros_like(freqs)
    band = (freqs >= 150.0) & (freqs <= 8000.0)
    shape[band] = 1.0 / np.sqrt(freqs[band])
    # Gentle roll-off near edges to avoid harshness on small Bluetooth speakers
    lo_edge = (freqs >= 100.0) & (freqs < 150.0)
    shape[lo_edge] = (1.0 / np.sqrt(150.0)) * ((freqs[lo_edge] - 100.0) / 50.0)
    hi_edge = (freqs > 8000.0) & (freqs <= 10000.0)
    shape[hi_edge] = (1.0 / np.sqrt(8000.0)) * ((10000.0 - freqs[hi_edge]) / 2000.0)

    pink = np.fft.irfft(spec * shape, n=sample_rate)
    rms = float(np.sqrt(np.mean(pink * pink)))
    if rms > 1e-9:
        pink = pink * (0.18 / rms)  # ~ -15 dBFS steady RMS
    pink = np.clip(pink, -0.75, 0.75).astype(np.float32)

    mono_i16 = np.ascontiguousarray((pink * 32767.0).astype("<i2"))
    stereo_i16 = np.ascontiguousarray(
        np.column_stack((mono_i16, mono_i16)).astype("<i2")
    )
    return mono_i16, stereo_i16


def compute_segment_timestamp(
    now_ms: float,
    total_frames: int,
    offset_after_seg: int,
    sr: int,
    anchor_ms: float,
    samples_emitted: int,
) -> tuple[float, float, int]:
    """Compute exact capture-aligned timestamp for a drained batch segment.

    Returns (pkt_ts_ms, new_anchor_ms, new_samples_emitted).
    """
    seg_capture_ms = now_ms - ((total_frames - offset_after_seg) / float(sr)) * 1000.0
    expected_ts = anchor_ms + (samples_emitted / float(sr)) * 1000.0
    err = seg_capture_ms - expected_ts
    if samples_emitted == 0 or abs(err) > 150.0:
        return seg_capture_ms, seg_capture_ms, 0
    new_anchor = anchor_ms + err * 0.02
    pkt_ts = new_anchor + (samples_emitted / float(sr)) * 1000.0
    return pkt_ts, new_anchor, samples_emitted


def convert_int16_stereo_fast(
    raw_blob: bytes, stereo: bool
) -> tuple[np.ndarray, int, float, float, float] | None:
    """Fast path for common 2-channel int16 non-decimated WASAPI loopback audio.

    Returns (out_i16_2d, max_abs_i16, l_peak, r_peak, combined_rms) or None if too short.
    """
    frame_bytes = 4  # 2 channels * 2 bytes
    n_frames = len(raw_blob) // frame_bytes
    if n_frames <= 0:
        return None
    usable_bytes = n_frames * frame_bytes
    frames_i16 = np.frombuffer(raw_blob[:usable_bytes], dtype="<i2").reshape(-1, 2)

    left = frames_i16[:, 0]
    right = frames_i16[:, 1]
    l_abs_max = max(-int(left.min()), int(left.max()))
    r_abs_max = max(-int(right.min()), int(right.max()))
    max_abs = l_abs_max if l_abs_max >= r_abs_max else r_abs_max
    l_peak = l_abs_max * INV_32768
    r_peak = r_abs_max * INV_32768

    if max_abs <= DIGITAL_SILENCE_THRESH:
        combined_rms = 0.0
    else:
        lf = left.astype(np.float32) * INV_32768
        rf = right.astype(np.float32) * INV_32768
        l_rms = float(np.sqrt(np.mean(lf * lf)))
        r_rms = float(np.sqrt(np.mean(rf * rf)))
        combined_rms = max(l_rms, r_rms)

    if stereo:
        out_i16 = frames_i16
    else:
        out_i16 = (
            ((left.astype(np.int32) + right.astype(np.int32)) >> 1)
            .astype("<i2")
            .reshape(-1, 1)
        )

    return out_i16, max_abs, l_peak, r_peak, combined_rms


class LocalDelayedOutput:
    """Thread-safe circular ring buffer with continuous read cursor for glitch-free delayed output."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stream: Any = None
        self._out_sr: int = 48000
        self._out_ch: int = 2
        self._ring_frames: int = 57600  # 1.2s circular buffer @ 48kHz
        self._ring = np.zeros((57600, 2), dtype="<i2")
        self._write_pos: int = 0
        self._read_pos: int = 0
        self._primed: bool = False
        self._need_fade_in: bool = True
        self._delay_ms: int = 100
        self._volume: float = 0.8  # 0.0 .. 2.0 (with soft-clipper above 1.0)
        self._muted: bool = False
        self._last_write_perf: float = 0.0
        self.active: bool = False
        self.device_index: int | None = None
        self.device_name: str = ""

    def start(
        self,
        pa: Any,
        device_index: int,
        delay_ms: int,
        volume: float,
        muted: bool = False,
    ) -> None:
        self.stop()
        dev = pa.get_device_info_by_index(int(device_index))
        out_sr = max(8000, int(round(float(dev.get("defaultSampleRate", 48000)))))
        out_ch = max(1, min(2, int(dev.get("maxOutputChannels", 2))))
        ring_frames = int(out_sr * 1.2)  # 1.2s capacity (> 600ms + 200ms buffer)

        with self._lock:
            self._out_sr = out_sr
            self._out_ch = out_ch
            self._ring_frames = ring_frames
            self._ring = np.zeros((ring_frames, 2), dtype="<i2")
            self._write_pos = 0
            self._read_pos = 0
            self._primed = False
            self._need_fade_in = True
            self._delay_ms = max(0, min(900, int(delay_ms)))
            self._volume = max(0.0, min(2.0, float(volume)))
            self._muted = bool(muted)
            self._last_write_perf = 0.0

        frames_per_buffer = max(64, int(round(out_sr * 0.010)))
        stream = pa.open(
            format=pyaudio.paInt16,
            channels=out_ch,
            rate=out_sr,
            output=True,
            output_device_index=int(device_index),
            frames_per_buffer=frames_per_buffer,
            stream_callback=self._output_callback,
        )
        stream.start_stream()

        with self._lock:
            self._stream = stream
            self.active = True
            self.device_index = int(device_index)
            self.device_name = str(dev.get("name", f"Output #{device_index}"))

    def set_delay_ms(self, total_delay_ms: int) -> None:
        with self._lock:
            self._delay_ms = max(0, min(900, int(total_delay_ms)))

    def set_volume(self, volume: float) -> None:
        with self._lock:
            self._volume = max(0.0, min(2.0, float(volume)))

    def set_muted(self, muted: bool) -> None:
        with self._lock:
            self._muted = bool(muted)
            if not self._muted:
                self._need_fade_in = True

    def flush(self) -> None:
        """Clear buffered audio immediately so resume/Auto Leveling never replays stale samples."""
        with self._lock:
            self._ring.fill(0)
            self._write_pos = 0
            self._read_pos = 0
            self._primed = False
            self._need_fade_in = True
            self._last_write_perf = 0.0

    def push_frames(self, seg_i16: np.ndarray, src_sr: int) -> None:
        """Write int16 frames (N, 1) or (N, 2) into the circular delay buffer."""
        if not self.active or seg_i16.size == 0:
            return
        if seg_i16.ndim == 1:
            stereo = np.column_stack((seg_i16, seg_i16))
        elif seg_i16.shape[1] == 1:
            stereo = np.column_stack((seg_i16[:, 0], seg_i16[:, 0]))
        else:
            stereo = seg_i16[:, :2]

        with self._lock:
            if not self.active:
                return
            out_sr = self._out_sr
            if src_sr != out_sr and stereo.shape[0] > 1:
                n_in = stereo.shape[0]
                n_out = max(1, int(round(n_in * (out_sr / float(src_sr)))))
                idx_f = np.linspace(0, n_in - 1, n_out, dtype=np.float32)
                idx0 = idx_f.astype(np.int32)
                frac = (idx_f - idx0)[:, None]
                idx1 = np.minimum(idx0 + 1, n_in - 1)
                stereo = (
                    stereo[idx0].astype(np.float32) * (1.0 - frac)
                    + stereo[idx1].astype(np.float32) * frac
                ).astype("<i2")

            n = stereo.shape[0]
            ring_len = self._ring_frames
            if n >= ring_len:
                stereo = stereo[-ring_len:]
                n = ring_len
            wp = self._write_pos

            if not self._primed:
                # Zero stale samples from before silence/DTX/flush so resume never replays old audio
                self._ring.fill(0)
                wp = 0
                target_delay = max(
                    0, min(ring_len - max(n, 2048), int(round(self._delay_ms * out_sr / 1000.0)))
                )
                self._read_pos = (-target_delay) % ring_len
                self._primed = True
                self._need_fade_in = True

            first = min(n, ring_len - wp)
            self._ring[wp : wp + first] = stereo[:first]
            rem = n - first
            if rem > 0:
                self._ring[:rem] = stereo[first:]
            self._write_pos = (wp + n) % ring_len
            self._last_write_perf = time.perf_counter()

    def read_next_block(self, frame_count: int) -> np.ndarray:
        """Advance continuous read cursor by `frame_count` stereo frames (zero repeats/skips)."""
        with self._lock:
            now = time.perf_counter()
            if self._last_write_perf > 0.0 and (now - self._last_write_perf) > 0.25:
                self._primed = False
                self._need_fade_in = True
                return np.zeros((frame_count, 2), dtype="<i2")
            if not self._primed:
                return np.zeros((frame_count, 2), dtype="<i2")

            ring_len = self._ring_frames
            target_delay = max(
                frame_count,
                min(ring_len - frame_count * 2, int(round(self._delay_ms * self._out_sr / 1000.0))),
            )
            backlog = (self._write_pos - self._read_pos) % ring_len
            drift = backlog - target_delay

            # Capture writes arrive in 20ms (960-sample @ 48kHz) bursts, so allow normal sawtooth
            # jitter before trimming clock drift (±25ms) or hard snapping (±60ms).
            drift_thresh = max(960, int(self._out_sr * 0.025))
            snap_thresh = max(frame_count * 4, int(self._out_sr * 0.060))
            if abs(drift) > snap_thresh or backlog < frame_count:
                self._read_pos = (self._write_pos - target_delay) % ring_len
                self._need_fade_in = True
            elif drift > drift_thresh:
                self._read_pos = (self._read_pos + 1) % ring_len
            elif drift < -drift_thresh and backlog > frame_count + 1:
                self._read_pos = (self._read_pos - 1) % ring_len

            rp = self._read_pos
            if rp + frame_count <= ring_len:
                chunk = self._ring[rp : rp + frame_count].copy()
            else:
                first = ring_len - rp
                chunk = np.vstack((self._ring[rp:], self._ring[: frame_count - first]))
            # Always advance cursor even while muted so unmuting stays perfectly in sync
            self._read_pos = (rp + frame_count) % ring_len

            vol = self._volume
            if self._muted or vol <= 0.001:
                return np.zeros((frame_count, 2), dtype="<i2")

            chunk = apply_volume_soft_clip(chunk, vol)
            if self._need_fade_in:
                ramp_len = min(frame_count, max(1, int(self._out_sr * 0.003)))
                ramp = np.linspace(0.0, 1.0, ramp_len, dtype=np.float32)[:, None]
                chunk[:ramp_len] = (chunk[:ramp_len].astype(np.float32) * ramp).astype("<i2")
                self._need_fade_in = False

            return np.ascontiguousarray(chunk, dtype="<i2")

    def read_delayed(self, frame_count: int) -> np.ndarray:
        """Read next contiguous delayed stereo block."""
        return self.read_next_block(frame_count)

    def _output_callback(
        self,
        in_data: bytes | None,
        frame_count: int,
        time_info: dict[str, Any],
        status_flags: int,
    ) -> tuple[bytes, int]:
        chunk = self.read_next_block(frame_count)
        if self._out_ch == 1:
            mono = ((chunk[:, 0].astype(np.int32) + chunk[:, 1].astype(np.int32)) >> 1).astype("<i2")
            return (mono.tobytes(), pyaudio.paContinue)
        return (chunk.tobytes(), pyaudio.paContinue)

    def stop(self) -> None:
        with self._lock:
            stream = self._stream
            self._stream = None
            self.active = False
            self._primed = False
            self._need_fade_in = True
        if stream is not None:
            try:
                if stream.is_active():
                    stream.stop_stream()
            except Exception:
                pass
            try:
                stream.close()
            except Exception:
                pass


class AudioCaptureEngine:
    """Thread-safe WASAPI Loopback capture engine with event-driven wakeup, ADPCM, DTX & Local Output."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._queue_lock = threading.Lock()
        self._raw_queue: collections.deque[bytes] = collections.deque(maxlen=64)

        self._pa: Any = None
        self._stream: Any = None
        self._running = False
        self._local_output = LocalDelayedOutput()

        # Event-driven wakeup bridge from PortAudio C thread -> asyncio loop
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake_event: asyncio.Event | None = None
        self._wake_pending: bool = False

        # Public configuration / state
        self.audio_mode: str = "stereo_pcm"  # "stereo_pcm" | "mono_pcm" | "stereo_adpcm"
        self.stereo: bool = True
        self.click_test: bool = False
        self.pink_noise: bool = False
        self.suppress_local_output: bool = False  # True during Auto Leveling mic measurement
        self.base_buffer_ms: int = 100

        self.selected_device_index: int | None = None
        self.selected_device_name: str = ""
        self.native_sample_rate: int = 48000
        self.output_sample_rate: int = 48000
        self.native_channels: int = 2
        self.decimate_factor: int = 1
        self.sample_format: str = "int16"  # "int16" or "float32"

        self.local_output_enabled: bool = False
        self.local_output_device_index: int | None = None
        self.local_output_device_name: str = ""
        self.local_output_delay_ms: int = 0
        self.local_output_volume: float = 0.8
        self.local_output_muted: bool = False
        self.local_output_error: str | None = None

        self.status: str = "idle"  # "idle" | "capturing" | "click_test" | "pink_noise" | "error"
        self.error_message: str | None = None

        self.vu_left: float = 0.0
        self.vu_right: float = 0.0
        self.vu_db: float = -60.0
        self.is_silent: bool = True
        self.dtx_paused: bool = False
        self.beat_seq: int = 0
        self._seq: int = 0

        self._cached_devices: list[dict[str, Any]] = []
        self._cached_default_index: int | None = None
        self._cached_inputs: list[dict[str, Any]] = []
        self._cached_default_input: int | None = None
        self._cached_outputs: list[dict[str, Any]] = []
        self._cached_default_output: int | None = None

    def _signal_wake(self) -> None:
        self._wake_pending = False
        ev = self._wake_event
        if ev is not None:
            ev.set()

    def _trigger_wake_threadsafe(self) -> None:
        loop = self._loop
        ev = self._wake_event
        if loop is None or ev is None or self._wake_pending:
            return
        self._wake_pending = True
        try:
            loop.call_soon_threadsafe(self._signal_wake)
        except RuntimeError:
            self._wake_pending = False

    def _ensure_pa(self) -> Any:
        if pyaudio is None:
            raise RuntimeError(
                "Chưa cài thư viện pyaudiowpatch. Hãy chạy: pip install -r requirements.txt"
            )
        if self._pa is None:
            self._pa = pyaudio.PyAudio()
        return self._pa

    def _close_stream_locked(self) -> None:
        stream = self._stream
        self._stream = None
        if stream is not None:
            try:
                if stream.is_active():
                    stream.stop_stream()
            except Exception:
                pass
            try:
                stream.close()
            except Exception:
                pass
        self._clear_raw_queue()

    def _clear_raw_queue(self) -> None:
        with self._queue_lock:
            self._raw_queue.clear()

    def _audio_callback(
        self,
        in_data: bytes | None,
        frame_count: int,
        time_info: dict[str, Any],
        status_flags: int,
    ) -> tuple[None, int]:
        if in_data:
            with self._queue_lock:
                self._raw_queue.append(bytes(in_data))
                should_wake = (
                    self._loop is not None
                    and self._wake_event is not None
                    and not self._wake_pending
                )
                if should_wake:
                    self._wake_pending = True
            if should_wake and self._loop is not None:
                try:
                    self._loop.call_soon_threadsafe(self._signal_wake)
                except RuntimeError:
                    self._wake_pending = False
        return (None, pyaudio.paContinue)

    def _enumerate_all_devices_locked(self) -> None:
        p = self._ensure_pa()
        wasapi_idx: int | None = None
        default_in_idx: int | None = None
        default_out_idx: int | None = None
        default_loopback_idx: int | None = None
        default_output_name = ""

        try:
            wasapi_info = p.get_host_api_info_by_type(pyaudio.paWASAPI)
            wasapi_idx = int(wasapi_info["index"])
            di = int(wasapi_info.get("defaultInputDevice", -1))
            do = int(wasapi_info.get("defaultOutputDevice", -1))
            default_in_idx = di if di >= 0 else None
            default_out_idx = do if do >= 0 else None
            if default_out_idx is not None:
                default_output_name = str(p.get_device_info_by_index(default_out_idx).get("name", ""))
        except Exception:
            pass

        try:
            default_lb = p.get_default_wasapi_loopback()
            if default_lb:
                default_loopback_idx = int(default_lb["index"])
        except Exception:
            default_loopback_idx = None

        # Loopback devices
        lb_devices: list[dict[str, Any]] = []
        try:
            for info in p.get_loopback_device_info_generator():
                idx = int(info["index"])
                name = str(info.get("name", f"Loopback #{idx}"))
                max_ch = max(1, int(info.get("maxInputChannels", 2)))
                sr = int(round(float(info.get("defaultSampleRate", 48000))))
                is_default = (
                    (idx == default_loopback_idx)
                    if default_loopback_idx is not None
                    else bool(default_output_name and default_output_name in name)
                )
                if is_default and default_loopback_idx is None:
                    default_loopback_idx = idx
                lb_devices.append(
                    {
                        "index": idx,
                        "name": name,
                        "max_input_channels": max_ch,
                        "default_sample_rate": sr,
                        "is_default": is_default,
                        "is_virtual": is_virtual_device_name(name),
                    }
                )
        except Exception as exc:
            self.error_message = f"Không thể liệt kê thiết bị WASAPI Loopback: {exc}"
            self.status = "error"

        if lb_devices and default_loopback_idx is None:
            default_loopback_idx = lb_devices[0]["index"]
            lb_devices[0]["is_default"] = True

        # Non-loopback WASAPI input (mic) and output (speaker) devices
        inputs: list[dict[str, Any]] = []
        outputs: list[dict[str, Any]] = []
        try:
            for i in range(p.get_device_count()):
                info = p.get_device_info_by_index(i)
                if wasapi_idx is not None and int(info.get("hostApi", -1)) != wasapi_idx:
                    continue
                if info.get("isLoopbackDevice", False):
                    continue
                name = str(info.get("name", f"Device #{i}"))
                sr = int(round(float(info.get("defaultSampleRate", 48000))))
                max_in = int(info.get("maxInputChannels", 0))
                max_out = int(info.get("maxOutputChannels", 0))
                if max_in > 0:
                    inputs.append(
                        {
                            "index": i,
                            "name": name,
                            "max_input_channels": max_in,
                            "default_sample_rate": sr,
                            "is_default": (i == default_in_idx),
                        }
                    )
                if max_out > 0:
                    outputs.append(
                        {
                            "index": i,
                            "name": name,
                            "max_output_channels": max_out,
                            "default_sample_rate": sr,
                            "is_default": (i == default_out_idx),
                            "is_virtual": is_virtual_device_name(name),
                        }
                    )
        except Exception:
            pass

        sorted_inputs, best_input_idx = select_preferred_input_device(inputs, default_in_idx)
        self._cached_devices = lb_devices
        self._cached_default_index = default_loopback_idx
        self._cached_inputs = sorted_inputs
        self._cached_default_input = best_input_idx
        self._cached_outputs = outputs
        self._cached_default_output = default_out_idx if default_out_idx is not None else (
            outputs[0]["index"] if outputs else None
        )

    def list_loopback_devices(self) -> tuple[list[dict[str, Any]], int | None]:
        with self._lock:
            try:
                self._enumerate_all_devices_locked()
                return list(self._cached_devices), self._cached_default_index
            except Exception as exc:
                self.error_message = str(exc)
                self.status = "error"
                return [], None

    def list_input_devices(self) -> tuple[list[dict[str, Any]], int | None]:
        with self._lock:
            if not self._cached_inputs:
                try:
                    self._enumerate_all_devices_locked()
                except Exception:
                    return [], None
            return list(self._cached_inputs), self._cached_default_input

    def list_output_devices(self) -> tuple[list[dict[str, Any]], int | None]:
        with self._lock:
            if not self._cached_outputs:
                try:
                    self._enumerate_all_devices_locked()
                except Exception:
                    return [], None
            return list(self._cached_outputs), self._cached_default_output

    def refresh_devices(self) -> tuple[list[dict[str, Any]], int | None, dict[str, Any]]:
        """Rebuild PyAudio instance cleanly to detect newly plugged/Bluetooth/virtual devices."""
        with self._lock:
            prev_name = self.selected_device_name
            prev_out_name = self.local_output_device_name
            was_local_on = self.local_output_enabled
            self._local_output.stop()
            self._close_stream_locked()
            if self._pa is not None:
                try:
                    self._pa.terminate()
                except Exception:
                    pass
                self._pa = None

            try:
                self._enumerate_all_devices_locked()
            except Exception as exc:
                self.error_message = str(exc)
                self.status = "error"
                return [], None, self._build_status_locked()

            target_idx = self._cached_default_index
            if prev_name:
                for dev in self._cached_devices:
                    if dev["name"] == prev_name:
                        target_idx = dev["index"]
                        break

            self._start_device_locked(target_idx)

            if was_local_on and prev_out_name:
                matched_out = next(
                    (d for d in self._cached_outputs if d["name"] == prev_out_name), None
                )
                if matched_out:
                    self._configure_local_output_locked(
                        enabled=True,
                        device_index=matched_out["index"],
                        delay_ms=self.local_output_delay_ms,
                        volume=self.local_output_volume,
                        muted=self.local_output_muted,
                    )
                else:
                    self.local_output_enabled = False
                    self.local_output_error = "Thiết bị Local Output cũ đã bị ngắt."

            devices = list(self._cached_devices)
            default_idx = self._cached_default_index
            status = self._build_status_locked()
        self._trigger_wake_threadsafe()
        return devices, default_idx, status

    def _start_device_locked(self, device_index: int | None = None) -> dict[str, Any]:
        self._close_stream_locked()
        self.error_message = None
        self.dtx_paused = False

        try:
            if not self._cached_devices:
                self._enumerate_all_devices_locked()
            devices = self._cached_devices
            default_idx = self._cached_default_index
            if not devices:
                self.status = "error"
                self.error_message = (
                    "Không tìm thấy thiết bị đầu ra WASAPI Loopback nào trên Windows."
                )
                return self._build_status_locked()

            target_idx = default_idx if device_index is None else int(device_index)
            if target_idx is None:
                target_idx = devices[0]["index"]

            p = self._ensure_pa()
            dev = p.get_device_info_by_index(target_idx)
            if not dev.get("isLoopbackDevice", False):
                matched = next((d for d in devices if d["index"] == target_idx), None)
                if matched is None:
                    raise RuntimeError(f"Thiết bị #{target_idx} không phải WASAPI Loopback.")

            native_sr = int(round(float(dev.get("defaultSampleRate", 48000))))
            native_ch = max(1, int(dev.get("maxInputChannels", 2)))
            decimate_factor, output_sr = _compute_decimation(native_sr)
            frames_per_buffer = max(64, int(round(native_sr * 0.010)))

            stream = None
            chosen_fmt = "int16"
            last_exc: Exception | None = None

            for fmt_name, pa_fmt in (("int16", pyaudio.paInt16), ("float32", pyaudio.paFloat32)):
                try:
                    stream = p.open(
                        format=pa_fmt,
                        channels=native_ch,
                        rate=native_sr,
                        input=True,
                        input_device_index=target_idx,
                        frames_per_buffer=frames_per_buffer,
                        stream_callback=self._audio_callback,
                    )
                    chosen_fmt = fmt_name
                    break
                except (OSError, ValueError) as exc:
                    last_exc = exc
                    stream = None

            if stream is None:
                raise RuntimeError(
                    f"Không mở được luồng WASAPI Loopback ({native_sr}Hz, {native_ch}ch): {last_exc}"
                )

            stream.start_stream()
            self._stream = stream
            self.selected_device_index = target_idx
            self.selected_device_name = str(dev.get("name", f"Loopback #{target_idx}"))
            self.native_sample_rate = native_sr
            self.output_sample_rate = output_sr
            self.native_channels = native_ch
            self.decimate_factor = decimate_factor
            self.sample_format = chosen_fmt
            self.status = self._effective_status_locked()
            self.error_message = None

            # Safety guard: if user switched capture onto the active Local Output device, auto-disable local output
            if (
                self.local_output_enabled
                and self.local_output_device_name
                and _strip_loopback_suffix(self.selected_device_name).lower()
                == self.local_output_device_name.strip().lower()
            ):
                self._local_output.stop()
                self.local_output_enabled = False
                self.local_output_error = (
                    "Đã tự tắt Local Output để tránh vòng lặp tiếng vì trùng thiết bị thu Loopback."
                )
        except Exception as exc:
            self._stream = None
            self.status = self._effective_status_locked(fallback_error=True)
            self.error_message = str(exc)

        return self._build_status_locked()

    def _effective_status_locked(self, fallback_error: bool = False) -> str:
        if self.pink_noise:
            return "pink_noise"
        if self.click_test:
            return "click_test"
        if fallback_error or self._stream is None:
            return "error" if self.error_message else "idle"
        return "capturing"

    def start_device(self, device_index: int | None = None) -> dict[str, Any]:
        with self._lock:
            status = self._start_device_locked(device_index)
        self._trigger_wake_threadsafe()
        return status

    def set_audio_mode(self, mode: str) -> dict[str, Any]:
        if mode not in AUDIO_MODES:
            mode = "stereo_pcm"
        with self._lock:
            self.audio_mode = mode
            self.stereo = mode != "mono_pcm"
            status = self._build_status_locked()
        self._trigger_wake_threadsafe()
        return status

    def set_stereo(self, stereo: bool) -> dict[str, Any]:
        return self.set_audio_mode("stereo_pcm" if stereo else "mono_pcm")

    def set_click_test(self, enabled: bool) -> dict[str, Any]:
        with self._lock:
            self.click_test = bool(enabled)
            if self.click_test:
                self.dtx_paused = False
                self._clear_raw_queue()
            self.status = self._effective_status_locked()
            status = self._build_status_locked()
        self._trigger_wake_threadsafe()
        return status

    def set_pink_noise(self, enabled: bool) -> dict[str, Any]:
        with self._lock:
            self.pink_noise = bool(enabled)
            if self.pink_noise:
                self.dtx_paused = False
                self._clear_raw_queue()
            self.status = self._effective_status_locked()
            status = self._build_status_locked()
        self._trigger_wake_threadsafe()
        return status

    def set_base_buffer_ms(self, buffer_ms: int) -> None:
        with self._lock:
            self.base_buffer_ms = max(60, min(200, int(buffer_ms)))
            self._local_output.set_delay_ms(self.base_buffer_ms + self.local_output_delay_ms)

    def set_suppress_local_output(self, suppressed: bool) -> None:
        """Temporarily suppress & immediately flush Local Output (e.g., during Auto Leveling)."""
        with self._lock:
            self.suppress_local_output = bool(suppressed)
        if suppressed:
            self._local_output.flush()

    def _configure_local_output_locked(
        self,
        enabled: bool,
        device_index: int | None = None,
        delay_ms: int | None = None,
        volume: float | None = None,
        muted: bool | None = None,
    ) -> dict[str, Any]:
        if delay_ms is not None:
            self.local_output_delay_ms = max(0, min(600, int(round(delay_ms / 5.0) * 5)))
        if volume is not None:
            self.local_output_volume = max(0.0, min(2.0, round(float(volume), 3)))
        if muted is not None:
            self.local_output_muted = bool(muted)

        total_delay = self.base_buffer_ms + self.local_output_delay_ms

        if not enabled:
            self._local_output.stop()
            self.local_output_enabled = False
            self.local_output_error = None
            return self._build_local_output_status_locked()

        if not self._cached_outputs:
            self._enumerate_all_devices_locked()

        target_idx = (
            self.local_output_device_index
            if device_index is None
            else int(device_index)
        )
        if target_idx is None:
            target_idx = self._cached_default_output
        if target_idx is None:
            self.local_output_enabled = False
            self.local_output_error = "Không tìm thấy loa đầu ra Windows nào."
            return self._build_local_output_status_locked()

        out_info = next((d for d in self._cached_outputs if d["index"] == target_idx), None)
        out_name = out_info["name"] if out_info else ""
        if not out_name:
            try:
                out_name = str(self._ensure_pa().get_device_info_by_index(target_idx).get("name", ""))
            except Exception as exc:
                self.local_output_enabled = False
                self.local_output_error = f"Không đọc được thiết bị đầu ra: {exc}"
                return self._build_local_output_status_locked()

        # HARD FEEDBACK SAFETY GUARD: refuse emitting to same physical device being loopback-captured
        cap_base = _strip_loopback_suffix(self.selected_device_name).lower()
        out_base = _strip_loopback_suffix(out_name).lower()
        if cap_base and out_base and cap_base == out_base:
            self._local_output.stop()
            self.local_output_enabled = False
            self.local_output_error = (
                "Không thể phát Local Output ra cùng thiết bị đang thu Loopback (sẽ gây hú/vòng lặp). "
                "Hãy dùng cáp âm thanh ảo như VB-Cable làm nguồn thu!"
            )
            return self._build_local_output_status_locked()

        # Update smoothly if already running on same device
        if self._local_output.active and self._local_output.device_index == target_idx:
            self._local_output.set_delay_ms(total_delay)
            self._local_output.set_volume(self.local_output_volume)
            self._local_output.set_muted(self.local_output_muted)
            self.local_output_enabled = True
            self.local_output_device_index = target_idx
            self.local_output_device_name = out_name
            self.local_output_error = None
            return self._build_local_output_status_locked()

        try:
            self._local_output.start(
                pa=self._ensure_pa(),
                device_index=target_idx,
                delay_ms=total_delay,
                volume=self.local_output_volume,
                muted=self.local_output_muted,
            )
            self.local_output_enabled = True
            self.local_output_device_index = target_idx
            self.local_output_device_name = out_name
            self.local_output_error = None
        except Exception as exc:
            self._local_output.stop()
            self.local_output_enabled = False
            self.local_output_error = f"Không mở được thiết bị Local Output: {exc}"

        return self._build_local_output_status_locked()

    def configure_local_output(
        self,
        enabled: bool,
        device_index: int | None = None,
        delay_ms: int | None = None,
        volume: float | None = None,
        muted: bool | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            return self._configure_local_output_locked(
                enabled=enabled,
                device_index=device_index,
                delay_ms=delay_ms,
                volume=volume,
                muted=muted,
            )

    def _build_local_output_status_locked(self) -> dict[str, Any]:
        return {
            "enabled": bool(self.local_output_enabled),
            "active": bool(self._local_output.active and not self.suppress_local_output),
            "device_index": self.local_output_device_index,
            "device_name": self.local_output_device_name,
            "delay_ms": int(self.local_output_delay_ms),
            "volume": round(float(self.local_output_volume), 3),
            "muted": bool(self.local_output_muted),
            "error": self.local_output_error,
        }

    def measure_mic_db(
        self,
        device_index: int | None,
        duration_sec: float,
        cancel_event: threading.Event,
        progress_cb: Callable[[float], None] | None = None,
    ) -> float:
        """Read microphone energy for `duration_sec` and return average dBFS level."""
        if pyaudio is None:
            raise RuntimeError("Thiếu thư viện pyaudiowpatch.")

        with self._lock:
            if not self._cached_inputs:
                self._enumerate_all_devices_locked()
            target_idx = (
                self._cached_default_input if device_index is None else int(device_index)
            )
            if target_idx is None:
                raise RuntimeError("Không tìm thấy micro nào trên máy tính.")

        # Use a dedicated short-lived PyAudio instance? Reuse self._pa safely via lock on open/close only.
        with self._lock:
            pa = self._ensure_pa()
            dev = pa.get_device_info_by_index(target_idx)
            sr = max(8000, int(round(float(dev.get("defaultSampleRate", 48000)))))
            ch = max(1, min(2, int(dev.get("maxInputChannels", 1))))
            frames_per_read = max(256, int(round(sr * 0.050)))  # 50ms reads

            mic_stream = None
            is_float = False
            last_exc: Exception | None = None
            for fmt_float, pa_fmt in ((False, pyaudio.paInt16), (True, pyaudio.paFloat32)):
                try:
                    mic_stream = pa.open(
                        format=pa_fmt,
                        channels=ch,
                        rate=sr,
                        input=True,
                        input_device_index=target_idx,
                        frames_per_buffer=frames_per_read,
                    )
                    is_float = fmt_float
                    break
                except (OSError, ValueError) as exc:
                    last_exc = exc
                    mic_stream = None

            if mic_stream is None:
                raise RuntimeError(f"Không mở được micro ({dev.get('name', target_idx)}): {last_exc}")

        sum_sq = 0.0
        total_samples = 0
        start_t = time.perf_counter()
        skip_sec = min(0.10, duration_sec * 0.15)
        try:
            while (time.perf_counter() - start_t) < duration_sec:
                if cancel_event.is_set():
                    break
                raw = mic_stream.read(frames_per_read, exception_on_overflow=False)
                if not raw:
                    continue
                if is_float:
                    arr = np.frombuffer(raw, dtype="<f4")
                else:
                    arr = np.frombuffer(raw, dtype="<i2").astype(np.float32) * INV_32768
                if arr.size == 0:
                    continue
                block_ms = float(np.mean(arr * arr))
                inst_db = max(-80.0, 20.0 * math.log10(max(math.sqrt(block_ms), 1e-4)))
                if progress_cb is not None:
                    try:
                        progress_cb(round(inst_db, 1))
                    except Exception:
                        pass
                if (time.perf_counter() - start_t) >= skip_sec:
                    sum_sq += block_ms * arr.size
                    total_samples += arr.size
        finally:
            try:
                if mic_stream.is_active():
                    mic_stream.stop_stream()
            except Exception:
                pass
            try:
                mic_stream.close()
            except Exception:
                pass

        if total_samples == 0:
            return -80.0
        rms = math.sqrt(sum_sq / float(total_samples))
        return round(max(-80.0, 20.0 * math.log10(max(rms, 1e-4))), 2)

    def _build_status_locked(self) -> dict[str, Any]:
        mode = self.audio_mode
        channels = 1 if mode == "mono_pcm" else 2
        sr = int(self.output_sample_rate or 48000)
        if mode == "stereo_adpcm":
            # 2ch * 4bit/sample + 8-byte state header every 20ms (50 pkt/s)
            bitrate_kbps = round((sr * 8 + 8 * 8 * 50) / 1000.0, 1)
        else:
            bitrate_kbps = round((sr * channels * 16) / 1000.0, 1)
        return {
            "status": self._effective_status_locked(),
            "error_message": self.error_message,
            "device_index": self.selected_device_index,
            "device_name": self.selected_device_name,
            "is_virtual_capture": is_virtual_device_name(self.selected_device_name),
            "native_sample_rate": self.native_sample_rate,
            "sample_rate": sr,
            "channels": channels,
            "stereo": mode != "mono_pcm",
            "audio_mode": mode,
            "click_test": self.click_test,
            "pink_noise": self.pink_noise,
            "sample_format": self.sample_format,
            "vu_left": round(float(self.vu_left), 4),
            "vu_right": round(float(self.vu_right), 4),
            "vu_db": round(float(self.vu_db), 1),
            "is_silent": bool(self.is_silent),
            "dtx_paused": bool(self.dtx_paused),
            "beat_seq": int(self.beat_seq),
            "bitrate_kbps": bitrate_kbps,
            "local_output": self._build_local_output_status_locked(),
        }

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return self._build_status_locked()

    def _next_seq(self) -> int:
        self._seq = (self._seq + 1) & 0xFFFFFFFF
        return self._seq

    def _update_vu_metrics(
        self, l_peak: float, r_peak: float, combined_rms: float, is_silent: bool
    ) -> None:
        self.vu_left = min(1.0, max(l_peak * 0.78, self.vu_left * 0.72))
        self.vu_right = min(1.0, max(r_peak * 0.78, self.vu_right * 0.72))
        self.vu_db = max(-60.0, 20.0 * math.log10(max(combined_rms, 1e-3)))
        self.is_silent = is_silent

    def _update_vu_from_lr(self, left: np.ndarray, right: np.ndarray) -> float:
        l_peak = float(np.max(np.abs(left))) if left.size else 0.0
        r_peak = float(np.max(np.abs(right))) if right.size else 0.0
        l_rms = float(np.sqrt(np.mean(left * left))) if left.size else 0.0
        r_rms = float(np.sqrt(np.mean(right * right))) if right.size else 0.0
        max_peak = max(l_peak, r_peak)
        self._update_vu_metrics(l_peak, r_peak, max(l_rms, r_rms), max_peak < 0.001)
        return max_peak

    def _decay_vu(self) -> None:
        self.vu_left *= 0.78
        self.vu_right *= 0.78
        if self.vu_left < 0.002:
            self.vu_left = 0.0
        if self.vu_right < 0.002:
            self.vu_right = 0.0
        level = max(self.vu_left, self.vu_right)
        self.vu_db = -60.0 if level <= 0.001 else max(-60.0, 20.0 * math.log10(level))
        self.is_silent = True

    def _check_stream_health_locked(self) -> None:
        if self.click_test or self.pink_noise or self._stream is None:
            return
        try:
            active = bool(self._stream.is_active())
        except Exception:
            active = False
        if not active:
            self._close_stream_locked()
            self.status = "error"
            self.error_message = (
                "Thiết bị âm thanh Windows vừa bị ngắt. Hãy bấm 'Làm mới' để kết nối lại."
            )

    def _drain_raw_chunks(self) -> list[bytes]:
        with self._queue_lock:
            if not self._raw_queue:
                return []
            chunks = list(self._raw_queue)
            self._raw_queue.clear()
            return chunks

    def _pack_audio_packet(
        self,
        seg_i16: np.ndarray,
        pkt_ts_ms: float,
        sr: int,
        audio_mode: str,
        flags: int,
        adpcm_enc: StereoImaAdpcmEncoder,
    ) -> bytes:
        seq = self._next_seq()
        if audio_mode == "stereo_adpcm":
            payload = adpcm_enc.encode_stereo_i16(seg_i16)
            header = HEADER_STRUCT.pack(seq, pkt_ts_ms, sr, 2, flags | FLAG_CODEC_ADPCM)
            return header + payload
        channels = 1 if audio_mode == "mono_pcm" else 2
        payload = np.ascontiguousarray(seg_i16, dtype="<i2").tobytes()
        header = HEADER_STRUCT.pack(seq, pkt_ts_ms, sr, channels, flags)
        return header + payload

    async def run_pump(self, on_packet: Callable[[bytes], None]) -> None:
        """Async loop pumping loopback PCM/ADPCM, Click Test, or Pink Noise packets."""
        self._running = True
        self._loop = asyncio.get_running_loop()
        self._wake_event = asyncio.Event()
        self._wake_pending = False

        adpcm_enc = StereoImaAdpcmEncoder()

        # Precomputed synthetic test cycles
        synth_mode = ""  # "", "click", or "pink"
        synth_sr = 0
        click_mono_i16 = np.zeros(1, dtype="<i2")
        click_stereo_i16 = np.zeros((1, 2), dtype="<i2")
        pink_mono_i16 = np.zeros(1, dtype="<i2")
        pink_stereo_i16 = np.zeros((1, 2), dtype="<i2")
        synth_cursor = 0
        synth_anchor_ms = 0.0
        synth_chunks_emitted = 0

        # Loopback processing state
        residual_raw: np.ndarray | None = None
        residual_out: np.ndarray | None = None
        last_stream_cfg: tuple[int, int, int, str, str] | None = None
        last_data_perf = time.perf_counter()
        silent_since_perf: float | None = None
        anchor_ms = 0.0
        samples_emitted = 0

        try:
            while self._running:
                with self._lock:
                    is_pink = self.pink_noise
                    is_click = self.click_test
                    audio_mode = self.audio_mode
                    stereo = audio_mode != "mono_pcm"
                    sr = int(self.output_sample_rate or 48000)
                    native_ch = int(self.native_channels or 2)
                    decimate = int(self.decimate_factor or 1)
                    fmt = self.sample_format
                    local_out_on = self.local_output_enabled and not self.suppress_local_output

                if is_pink or is_click:
                    desired_synth = "pink" if is_pink else "click"
                    self._drain_raw_chunks()
                    residual_raw = None
                    residual_out = None
                    last_stream_cfg = None
                    silent_since_perf = None
                    samples_emitted = 0

                    if synth_mode != desired_synth or synth_sr != sr:
                        synth_mode = desired_synth
                        synth_sr = sr
                        if desired_synth == "click":
                            click_mono_i16, click_stereo_i16 = _build_click_cycles_i16(sr)
                        else:
                            pink_mono_i16, pink_stereo_i16 = _build_pink_noise_cycles_i16(sr)
                        synth_cursor = 0
                        synth_anchor_ms = server_now_ms()
                        synth_chunks_emitted = 0
                        adpcm_enc.reset()

                    chunk_frames = max(1, int(round(sr * CHUNK_DURATION_SEC)))
                    chunk_dur_ms = (chunk_frames / float(sr)) * 1000.0
                    target_ms = synth_anchor_ms + (synth_chunks_emitted * chunk_dur_ms)
                    wait_ms = target_ms - server_now_ms()
                    if wait_ms > 1.0:
                        await asyncio.sleep(wait_ms / 1000.0)
                    elif wait_ms < -200.0:
                        synth_anchor_ms = server_now_ms()
                        synth_chunks_emitted = 0
                        target_ms = synth_anchor_ms

                    with self._lock:
                        now_synth = "pink" if self.pink_noise else ("click" if self.click_test else "")
                        if now_synth != desired_synth:
                            continue
                        audio_mode = self.audio_mode
                        stereo = audio_mode != "mono_pcm"
                        local_out_on = self.local_output_enabled and not self.suppress_local_output

                    end_cursor = synth_cursor + chunk_frames
                    tick_started = synth_cursor == 0 or end_cursor > sr
                    if desired_synth == "click":
                        cycle = click_stereo_i16 if stereo else click_mono_i16
                        flag = FLAG_CLICK_TEST
                    else:
                        cycle = pink_stereo_i16 if stereo else pink_mono_i16
                        flag = FLAG_PINK_NOISE

                    if end_cursor <= sr:
                        seg = cycle[synth_cursor:end_cursor]
                        synth_cursor = end_cursor % sr
                    else:
                        rem = end_cursor - sr
                        seg = np.concatenate((cycle[synth_cursor:], cycle[:rem]), axis=0)
                        synth_cursor = rem % sr

                    if seg.ndim == 1:
                        seg_2d = seg.reshape(-1, 1)
                    else:
                        seg_2d = seg

                    if desired_synth == "click":
                        if tick_started:
                            with self._lock:
                                self.beat_seq += 1
                                self.vu_left = 0.92
                                self.vu_right = 0.92
                                self.vu_db = -1.0
                                self.is_silent = False
                                self.dtx_paused = False
                        else:
                            with self._lock:
                                self.vu_left *= 0.80
                                self.vu_right *= 0.80
                                level = max(self.vu_left, self.vu_right)
                                self.vu_db = (
                                    -60.0 if level <= 0.001 else max(-60.0, 20.0 * math.log10(level))
                                )
                                self.is_silent = level < 0.005
                    else:
                        with self._lock:
                            self.vu_left = 0.42
                            self.vu_right = 0.42
                            self.vu_db = -15.0
                            self.is_silent = False
                            self.dtx_paused = False

                    if local_out_on:
                        self._local_output.push_frames(seg_2d, sr)

                    pkt = self._pack_audio_packet(seg_2d, target_ms, sr, audio_mode, flag, adpcm_enc)
                    on_packet(pkt)
                    synth_chunks_emitted += 1
                    continue

                # Switching back from Click Test / Pink Noise -> normal loopback
                if synth_mode:
                    synth_mode = ""
                    self._drain_raw_chunks()
                    residual_raw = None
                    residual_out = None
                    silent_since_perf = None
                    samples_emitted = 0
                    anchor_ms = server_now_ms()
                    adpcm_enc.reset()

                cfg = (sr, native_ch, decimate, fmt, audio_mode)
                if cfg != last_stream_cfg:
                    residual_raw = None
                    residual_out = None
                    silent_since_perf = None
                    samples_emitted = 0
                    anchor_ms = server_now_ms()
                    adpcm_enc.reset()
                    last_stream_cfg = cfg

                raw_chunks = self._drain_raw_chunks()
                if not raw_chunks:
                    self._wake_event.clear()
                    raw_chunks = self._drain_raw_chunks()
                    if not raw_chunks:
                        try:
                            await asyncio.wait_for(self._wake_event.wait(), timeout=0.075)
                        except asyncio.TimeoutError:
                            if (time.perf_counter() - last_data_perf) > 0.080:
                                residual_raw = None
                                residual_out = None
                                samples_emitted = 0
                                with self._lock:
                                    self._decay_vu()
                                    self._check_stream_health_locked()
                        continue

                last_data_perf = time.perf_counter()
                blob = b"".join(raw_chunks)
                channels = 2 if stereo else 1
                now_ms = server_now_ms()

                # Fast path: common 2ch int16 non-decimated WASAPI stream
                if fmt == "int16" and decimate == 1 and native_ch == 2:
                    fast_res = convert_int16_stereo_fast(blob, stereo=stereo)
                    if fast_res is None:
                        continue
                    out_i16, max_abs_i16, l_peak, r_peak, combined_rms = fast_res
                    with self._lock:
                        self._update_vu_metrics(
                            l_peak, r_peak, combined_rms, max_abs_i16 < 33
                        )
                    is_digital_silence = max_abs_i16 <= DIGITAL_SILENCE_THRESH
                else:
                    if fmt == "float32":
                        sample_count = len(blob) // 4
                        if sample_count < native_ch:
                            continue
                        arr = np.frombuffer(
                            blob[: (sample_count // native_ch) * native_ch * 4], dtype="<f4"
                        )
                        frames = arr.reshape(-1, native_ch).copy()
                    else:
                        sample_count = len(blob) // 2
                        if sample_count < native_ch:
                            continue
                        arr = np.frombuffer(
                            blob[: (sample_count // native_ch) * native_ch * 2], dtype="<i2"
                        )
                        frames = (arr.reshape(-1, native_ch).astype(np.float32)) * INV_32768

                    if decimate > 1:
                        if residual_raw is not None and residual_raw.shape[1] == native_ch:
                            frames = np.vstack((residual_raw, frames))
                        usable = (frames.shape[0] // decimate) * decimate
                        if usable == 0:
                            residual_raw = frames
                            continue
                        residual_raw = frames[usable:] if usable < frames.shape[0] else None
                        frames = frames[:usable].reshape(-1, decimate, native_ch).mean(axis=1)

                    if native_ch == 1:
                        left = frames[:, 0]
                        right = frames[:, 0]
                    elif native_ch == 2:
                        left = frames[:, 0]
                        right = frames[:, 1]
                    else:
                        center = frames[:, 2] * 0.707 if native_ch >= 3 else 0.0
                        left = frames[:, 0] + center
                        right = frames[:, 1] + center
                        if native_ch >= 6:
                            left = left + frames[:, 4] * 0.35
                            right = right + frames[:, 5] * 0.35
                        left = np.clip(left, -1.0, 1.0)
                        right = np.clip(right, -1.0, 1.0)

                    with self._lock:
                        max_peak = self._update_vu_from_lr(left, right)
                    is_digital_silence = max_peak <= (DIGITAL_SILENCE_THRESH * INV_32768)

                    if channels == 2:
                        out_f32 = np.column_stack((left, right))
                    else:
                        out_f32 = ((left + right) * 0.5).reshape(-1, 1)
                    out_i16 = (np.clip(out_f32, -1.0, 1.0) * 32767.0).astype("<i2")

                # Smart Silence Gate (DTX): save Wi-Fi & mobile battery after 1.5s digital silence
                if is_digital_silence:
                    if silent_since_perf is None:
                        silent_since_perf = last_data_perf
                    if (last_data_perf - silent_since_perf) >= DTX_HOLD_SEC:
                        residual_out = None
                        samples_emitted = 0
                        adpcm_enc.reset()
                        with self._lock:
                            self.dtx_paused = True
                        continue
                else:
                    silent_since_perf = None
                    with self._lock:
                        if self.dtx_paused:
                            self.dtx_paused = False
                            adpcm_enc.reset()

                if residual_out is not None and residual_out.shape[1] == channels:
                    out_i16 = np.vstack((residual_out, out_i16))

                chunk_frames = max(1, int(round(sr * CHUNK_DURATION_SEC)))
                total_frames = out_i16.shape[0]
                offset = 0

                while (total_frames - offset) >= chunk_frames:
                    seg = out_i16[offset : offset + chunk_frames]
                    offset += chunk_frames

                    pkt_ts, anchor_ms, samples_emitted = compute_segment_timestamp(
                        now_ms=now_ms,
                        total_frames=total_frames,
                        offset_after_seg=offset,
                        sr=sr,
                        anchor_ms=anchor_ms,
                        samples_emitted=samples_emitted,
                    )
                    samples_emitted += chunk_frames

                    if local_out_on:
                        self._local_output.push_frames(seg, sr)

                    pkt = self._pack_audio_packet(seg, pkt_ts, sr, audio_mode, 0, adpcm_enc)
                    on_packet(pkt)

                residual_out = out_i16[offset:].copy() if offset < total_frames else None
        except asyncio.CancelledError:
            raise
        finally:
            self._running = False
            self._loop = None
            self._wake_event = None
            self._wake_pending = False

    def shutdown(self) -> None:
        """Stop capture/output streams and release PortAudio resources cleanly."""
        self._running = False
        self._trigger_wake_threadsafe()
        self._local_output.stop()
        with self._lock:
            self._close_stream_locked()
            if self._pa is not None:
                try:
                    self._pa.terminate()
                except Exception:
                    pass
                self._pa = None
