"""Micify - low-latency Windows microphone and application-audio mixer.

The program captures a physical microphone and a WASAPI loopback endpoint,
mixes them into a virtual playback endpoint (normally VB-CABLE's CABLE Input),
and independently monitors the application audio through headphones.
"""

from __future__ import annotations

import json
import math
import os
import queue
import sys
import threading
import time
import traceback
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

import tkinter as tk
from tkinter import messagebox, ttk


INSTALL_COMMAND = (
    "py -m pip install pyaudiowpatch numpy scipy keyboard pystray Pillow pyinstaller"
)

try:
    import keyboard
    import numpy as np
    import pyaudiowpatch as pyaudio
    import pystray
    from PIL import Image, ImageDraw
    from scipy.signal import resample_poly
except ImportError as exc:  # Give a useful message even in a --noconsole build.
    _missing_root = tk.Tk()
    _missing_root.withdraw()
    messagebox.showerror(
        "Micify - missing dependency",
        f"A required package could not be imported:\n\n{exc}\n\nInstall with:\n{INSTALL_COMMAND}",
    )
    _missing_root.destroy()
    raise SystemExit(1) from exc


APP_NAME = "Micify"
APP_DIR = Path(os.environ.get("APPDATA", Path.home())) / APP_NAME
CONFIG_PATH = APP_DIR / "config.json"
BLOCK_MS = 10
BUFFER_MS = 120

BG = "#0f1117"
PANEL = "#181c25"
PANEL_2 = "#202632"
TEXT = "#edf2f7"
MUTED = "#94a3b8"
GREEN = "#22c55e"
GREEN_DARK = "#15803d"
RED = "#ef4444"
RED_DARK = "#b91c1c"
BLUE = "#38bdf8"
BORDER = "#303849"


DEFAULT_CONFIG: dict[str, Any] = {
    "version": 1,
    "devices": {"mic": "", "music": "", "monitor": "", "virtual": ""},
    "audio": {
        "mic_gain": 1.0,
        "music_volume": 1.0,
        "send_music": True,
        "auto_duck": True,
        "voice_threshold_db": -35.0,
        "duck_level": 0.15,
    },
    "hotkey": "f9",
    "start_minimized": False,
}


def _deep_merge(defaults: dict[str, Any], loaded: Any) -> dict[str, Any]:
    result: dict[str, Any] = {}
    loaded = loaded if isinstance(loaded, dict) else {}
    for key, value in defaults.items():
        if isinstance(value, dict):
            result[key] = _deep_merge(value, loaded.get(key))
        else:
            result[key] = loaded.get(key, value)
    return result


def _safe_float(value: Any, default: float, minimum: float, maximum: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = default
    if not math.isfinite(number):
        number = default
    return max(minimum, min(maximum, number))


class ConfigStore:
    """Thread-safe JSON settings with atomic replacement."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = threading.RLock()
        self.data = self._load()

    def _load(self) -> dict[str, Any]:
        try:
            with self.path.open("r", encoding="utf-8") as handle:
                return _deep_merge(DEFAULT_CONFIG, json.load(handle))
        except (OSError, ValueError, TypeError):
            return _deep_merge(DEFAULT_CONFIG, {})

    def save(self) -> None:
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(".tmp")
            with temporary.open("w", encoding="utf-8") as handle:
                json.dump(self.data, handle, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)


@dataclass(frozen=True)
class DeviceChoice:
    index: int
    name: str
    host_name: str
    sample_rate: int
    input_channels: int
    output_channels: int
    loopback: bool
    key: str
    label: str


class DeviceCatalog:
    """Fresh snapshot of WASAPI devices and stable keys for saved selection."""

    def __init__(self) -> None:
        self.mics: list[DeviceChoice] = []
        self.loopbacks: list[DeviceChoice] = []
        self.outputs: list[DeviceChoice] = []
        self.default_mic_index: Optional[int] = None
        self.refresh()

    @staticmethod
    def _stable_key(info: dict[str, Any], host: str, direction: str) -> str:
        loopback = "loop" if info.get("isLoopbackDevice", False) else "normal"
        name = " ".join(str(info.get("name", "")).casefold().split())
        return f"{host.casefold()}|{direction}|{loopback}|{name}"

    def refresh(self) -> None:
        pa = pyaudio.PyAudio()
        try:
            try:
                wasapi = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
                wasapi_index = int(wasapi["index"])
                default_input = int(wasapi.get("defaultInputDevice", -1))
            except (OSError, KeyError, TypeError, ValueError) as exc:
                raise RuntimeError("Windows WASAPI is not available on this computer.") from exc

            rows: list[tuple[dict[str, Any], str]] = []
            for raw in pa.get_device_info_generator():
                info = dict(raw)
                if int(info.get("hostApi", -1)) != wasapi_index:
                    continue
                host = str(pa.get_host_api_info_by_index(int(info["hostApi"]))["name"])
                rows.append((info, host))

            name_counts: dict[str, int] = {}
            for info, _host in rows:
                base = str(info.get("name", "Unknown device"))
                name_counts[base] = name_counts.get(base, 0) + 1

            mics: list[DeviceChoice] = []
            loopbacks: list[DeviceChoice] = []
            outputs: list[DeviceChoice] = []
            for info, host in rows:
                name = str(info.get("name", "Unknown device"))
                index = int(info["index"])
                loopback = bool(info.get("isLoopbackDevice", False))
                in_ch = int(info.get("maxInputChannels", 0))
                out_ch = int(info.get("maxOutputChannels", 0))
                rate = max(8000, int(round(float(info.get("defaultSampleRate", 48000)))))
                suffix = f"  •  {rate // 1000 if rate % 1000 == 0 else rate / 1000:g} kHz"
                if name_counts.get(name, 0) > 1:
                    suffix += f"  •  #{index}"
                direction = "loopback" if loopback else ("output" if out_ch else "input")
                choice = DeviceChoice(
                    index=index,
                    name=name,
                    host_name=host,
                    sample_rate=rate,
                    input_channels=in_ch,
                    output_channels=out_ch,
                    loopback=loopback,
                    key=self._stable_key(info, host, direction),
                    label=f"{name}{suffix}",
                )
                if loopback and in_ch > 0:
                    loopbacks.append(choice)
                elif in_ch > 0:
                    mics.append(choice)
                if out_ch > 0 and not loopback:
                    outputs.append(choice)

            self.mics = sorted(mics, key=lambda item: item.name.casefold())
            self.loopbacks = sorted(loopbacks, key=lambda item: item.name.casefold())
            self.outputs = sorted(outputs, key=lambda item: item.name.casefold())
            self.default_mic_index = default_input if default_input >= 0 else None
        finally:
            pa.terminate()

    @staticmethod
    def find_saved(items: list[DeviceChoice], key: str) -> Optional[DeviceChoice]:
        return next((item for item in items if item.key == key), None)

    @staticmethod
    def find_name(items: list[DeviceChoice], *needles: str) -> Optional[DeviceChoice]:
        lowered = tuple(needle.casefold() for needle in needles)
        return next(
            (item for item in items if all(part in item.name.casefold() for part in lowered)),
            None,
        )


class AudioRingBuffer:
    """Bounded stereo float32 FIFO; oldest frames are dropped on overrun."""

    def __init__(self, max_frames: int) -> None:
        self.max_frames = max_frames
        self.blocks: deque[np.ndarray] = deque()
        self.frames = 0
        self.lock = threading.Lock()

    def push(self, data: np.ndarray) -> None:
        if data.size == 0:
            return
        data = np.ascontiguousarray(data, dtype=np.float32)
        with self.lock:
            self.blocks.append(data)
            self.frames += len(data)
            excess = self.frames - self.max_frames
            while excess > 0 and self.blocks:
                first = self.blocks[0]
                if len(first) <= excess:
                    self.blocks.popleft()
                    self.frames -= len(first)
                    excess -= len(first)
                else:
                    self.blocks[0] = first[excess:]
                    self.frames -= excess
                    excess = 0

    def read(self, frame_count: int) -> np.ndarray:
        output = np.zeros((frame_count, 2), dtype=np.float32)
        written = 0
        with self.lock:
            while written < frame_count and self.blocks:
                first = self.blocks[0]
                take = min(frame_count - written, len(first))
                output[written : written + take] = first[:take]
                written += take
                self.frames -= take
                if take == len(first):
                    self.blocks.popleft()
                else:
                    self.blocks[0] = first[take:]
        return output


def _as_stereo(samples: np.ndarray) -> np.ndarray:
    if samples.ndim == 1:
        samples = samples[:, None]
    channels = samples.shape[1]
    if channels == 1:
        return np.repeat(samples, 2, axis=1).astype(np.float32, copy=False)
    if channels == 2:
        return samples.astype(np.float32, copy=False)
    # Preserve all channels without letting multi-channel endpoints clip badly.
    left = np.mean(samples[:, 0::2], axis=1)
    right = np.mean(samples[:, 1::2], axis=1)
    if samples[:, 1::2].shape[1] == 0:
        right = left
    return np.column_stack((left, right)).astype(np.float32, copy=False)


class StreamingResampler:
    """Polyphase resampler with left context and one-block lookahead.

    Calling scipy.signal.resample_poly independently on every audio block can
    introduce tiny boundary clicks. This class keeps filter context between
    calls and consumes source frames on exact polyphase boundaries.
    """

    def __init__(self, source_rate: int, target_rate: int) -> None:
        self.source_rate = source_rate
        self.target_rate = target_rate
        divisor = math.gcd(source_rate, target_rate)
        self.up = target_rate // divisor
        self.down = source_rate // divisor
        # scipy's default FIR has a half-width of roughly
        # 10 * max(up, down) samples at the upsampled rate.
        half_width = math.ceil(10 * max(self.up, self.down) / self.up)
        self.context_frames = max(
            self.down, math.ceil(half_width / self.down) * self.down
        )
        self.context = np.empty((0, 2), dtype=np.float32)
        self.history_frames = 0

    def process(self, samples: np.ndarray) -> np.ndarray:
        samples = np.ascontiguousarray(samples, dtype=np.float32)
        if self.source_rate == self.target_rate or len(samples) == 0:
            return samples
        self.context = np.concatenate((self.context, samples), axis=0)
        available = len(self.context) - self.history_frames
        # One denominator-sized group supplies future filter context and keeps
        # all emitted slices aligned to an exact rational-rate phase.
        consume = ((available - self.context_frames) // self.down) * self.down
        if consume <= 0:
            return np.empty((0, 2), dtype=np.float32)
        converted = resample_poly(
            self.context,
            self.up,
            self.down,
            axis=0,
            padtype="line",
        )
        start = self.history_frames * self.up // self.down
        end = (self.history_frames + consume) * self.up // self.down
        output = np.ascontiguousarray(converted[start:end], dtype=np.float32)

        consumed_end = self.history_frames + consume
        keep_history = min(self.context_frames, consumed_end)
        self.context = self.context[consumed_end - keep_history :].copy()
        self.history_frames = keep_history
        return output


def _endpoint_name(name: str) -> str:
    value = name.casefold()
    for suffix in ("[loopback]", "(loopback)", "loopback"):
        value = value.replace(suffix, "")
    return " ".join(value.split()).strip(" -")


@dataclass
class EngineDevices:
    mic: DeviceChoice
    music: DeviceChoice
    monitor: DeviceChoice
    virtual: DeviceChoice


@dataclass
class OpenStream:
    stream: Any
    sample_format: int
    channels: int
    rate: int
    frames_per_buffer: int


class AudioEngine:
    """Owns PortAudio streams, conversion, mixing, monitoring, and ducking."""

    def __init__(self, event_queue: queue.Queue[tuple[str, Any]]) -> None:
        self.events = event_queue
        self.stop_event = threading.Event()
        self.lifecycle_lock = threading.RLock()
        self.control_lock = threading.Lock()
        self.meter_lock = threading.Lock()
        self.running = False
        self.pa: Optional[Any] = None
        self.streams: list[OpenStream] = []
        self.threads: list[threading.Thread] = []
        self.mic_buffer: Optional[AudioRingBuffer] = None
        self.music_virtual_buffer: Optional[AudioRingBuffer] = None
        self.music_monitor_buffer: Optional[AudioRingBuffer] = None
        self.mic_gain = 1.0
        self.music_volume = 1.0
        self.send_music = True
        self.auto_duck = True
        self.voice_threshold_db = -35.0
        self.duck_level = 0.15
        self.mic_meter = 0.0
        self.music_meter = 0.0
        self.duck_meter = 1.0
        self.failure_reported = threading.Event()

    def configure(
        self,
        mic_gain: float,
        music_volume: float,
        send_music: bool,
        auto_duck: bool,
        voice_threshold_db: float,
        duck_level: float,
    ) -> None:
        with self.control_lock:
            self.mic_gain = max(0.0, min(2.0, mic_gain))
            self.music_volume = max(0.0, min(2.0, music_volume))
            self.send_music = bool(send_music)
            self.auto_duck = bool(auto_duck)
            self.voice_threshold_db = max(-60.0, min(-10.0, voice_threshold_db))
            self.duck_level = max(0.0, min(1.0, duck_level))

    def set_send_music(self, enabled: bool) -> None:
        with self.control_lock:
            self.send_music = enabled

    def meters(self) -> tuple[float, float, float]:
        with self.meter_lock:
            return self.mic_meter, self.music_meter, self.duck_meter

    def _post(self, kind: str, payload: Any) -> None:
        self.events.put((kind, payload))

    @staticmethod
    def _open_with_fallback(
        pa: Any,
        *,
        input_stream: bool,
        device: DeviceChoice,
        channels: int,
        rate: int,
        frames: int,
    ) -> OpenStream:
        last_error: Optional[BaseException] = None
        for sample_format in (pyaudio.paFloat32, pyaudio.paInt16):
            try:
                arguments: dict[str, Any] = {
                    "format": sample_format,
                    "channels": channels,
                    "rate": rate,
                    "frames_per_buffer": frames,
                    "start": False,
                }
                if input_stream:
                    arguments.update(input=True, input_device_index=device.index)
                else:
                    arguments.update(output=True, output_device_index=device.index)
                stream = pa.open(**arguments)
                return OpenStream(stream, sample_format, channels, rate, frames)
            except (OSError, ValueError) as exc:
                last_error = exc
        raise RuntimeError(f"Could not open {device.name} at {rate} Hz: {last_error}")

    def start(self, devices: EngineDevices) -> None:
        with self.lifecycle_lock:
            self.stop()
            if _endpoint_name(devices.music.name) == _endpoint_name(devices.virtual.name):
                raise RuntimeError(
                    "Music/App Source and Virtual Mic Out refer to the same endpoint. "
                    "That creates an audio feedback loop. Route Spotify/Opera to a "
                    "different playback device, then select its loopback source."
                )

            self.stop_event.clear()
            self.failure_reported.clear()
            self.pa = pyaudio.PyAudio()
            try:
                mic_rate = devices.mic.sample_rate
                music_rate = devices.music.sample_rate
                virtual_rate = devices.virtual.sample_rate
                monitor_rate = devices.monitor.sample_rate
                mic_channels = max(1, min(2, devices.mic.input_channels))
                music_channels = max(1, min(8, devices.music.input_channels))
                virtual_channels = max(1, min(2, devices.virtual.output_channels))
                monitor_channels = max(1, min(2, devices.monitor.output_channels))

                mic_stream = self._open_with_fallback(
                    self.pa,
                    input_stream=True,
                    device=devices.mic,
                    channels=mic_channels,
                    rate=mic_rate,
                    frames=max(128, round(mic_rate * BLOCK_MS / 1000)),
                )
                music_stream = self._open_with_fallback(
                    self.pa,
                    input_stream=True,
                    device=devices.music,
                    channels=music_channels,
                    rate=music_rate,
                    frames=max(128, round(music_rate * BLOCK_MS / 1000)),
                )
                virtual_stream = self._open_with_fallback(
                    self.pa,
                    input_stream=False,
                    device=devices.virtual,
                    channels=virtual_channels,
                    rate=virtual_rate,
                    frames=max(128, round(virtual_rate * BLOCK_MS / 1000)),
                )
                monitor_stream = self._open_with_fallback(
                    self.pa,
                    input_stream=False,
                    device=devices.monitor,
                    channels=monitor_channels,
                    rate=monitor_rate,
                    frames=max(128, round(monitor_rate * BLOCK_MS / 1000)),
                )
                self.streams = [mic_stream, music_stream, virtual_stream, monitor_stream]
                self.mic_buffer = AudioRingBuffer(round(virtual_rate * BUFFER_MS / 1000))
                self.music_virtual_buffer = AudioRingBuffer(
                    round(virtual_rate * BUFFER_MS / 1000)
                )
                self.music_monitor_buffer = AudioRingBuffer(
                    round(monitor_rate * BUFFER_MS / 1000)
                )

                self.threads = [
                    threading.Thread(
                        target=self._capture_mic,
                        args=(mic_stream, virtual_rate),
                        name="Micify-MicCapture",
                        daemon=True,
                    ),
                    threading.Thread(
                        target=self._capture_music,
                        args=(music_stream, virtual_rate, monitor_rate),
                        name="Micify-MusicCapture",
                        daemon=True,
                    ),
                    threading.Thread(
                        target=self._write_virtual,
                        args=(virtual_stream,),
                        name="Micify-VirtualOut",
                        daemon=True,
                    ),
                    threading.Thread(
                        target=self._write_monitor,
                        args=(monitor_stream,),
                        name="Micify-MonitorOut",
                        daemon=True,
                    ),
                ]
                for opened in self.streams:
                    opened.stream.start_stream()
                self.running = True
                for thread in self.threads:
                    thread.start()
                self._post(
                    "engine_status",
                    (True, f"Live • {virtual_rate / 1000:g} kHz virtual mix"),
                )
            except BaseException:
                self._close_streams()
                if self.pa is not None:
                    self.pa.terminate()
                    self.pa = None
                raise

    def stop(self) -> None:
        with self.lifecycle_lock:
            self.stop_event.set()
            self.running = False
            for opened in self.streams:
                try:
                    if opened.stream.is_active():
                        opened.stream.stop_stream()
                except OSError:
                    pass
            for thread in self.threads:
                if thread is not threading.current_thread():
                    thread.join(timeout=0.75)
            self.threads.clear()
            self._close_streams()
            if self.pa is not None:
                try:
                    self.pa.terminate()
                except OSError:
                    pass
                self.pa = None
            with self.meter_lock:
                self.mic_meter = 0.0
                self.music_meter = 0.0
                self.duck_meter = 1.0

    def _close_streams(self) -> None:
        for opened in self.streams:
            try:
                opened.stream.close()
            except OSError:
                pass
        self.streams.clear()

    @staticmethod
    def _decode(raw: bytes, sample_format: int, channels: int) -> np.ndarray:
        if sample_format == pyaudio.paFloat32:
            decoded = np.frombuffer(raw, dtype=np.float32)
        else:
            decoded = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        usable = len(decoded) - (len(decoded) % channels)
        return decoded[:usable].reshape(-1, channels)

    @staticmethod
    def _encode(samples: np.ndarray, sample_format: int, channels: int) -> bytes:
        if channels == 1:
            output = np.mean(samples, axis=1, keepdims=True)
        else:
            output = samples[:, :channels]
        output = np.clip(output, -1.0, 1.0)
        if sample_format == pyaudio.paFloat32:
            return np.ascontiguousarray(output, dtype=np.float32).tobytes()
        return np.ascontiguousarray(output * 32767.0, dtype=np.int16).tobytes()

    def _capture_mic(self, source: OpenStream, virtual_rate: int) -> None:
        assert self.mic_buffer is not None
        resampler = StreamingResampler(source.rate, virtual_rate)
        try:
            while not self.stop_event.is_set():
                raw = source.stream.read(
                    source.frames_per_buffer, exception_on_overflow=False
                )
                stereo = _as_stereo(self._decode(raw, source.sample_format, source.channels))
                self.mic_buffer.push(resampler.process(stereo))
        except BaseException as exc:
            if not self.stop_event.is_set():
                self._worker_failed("microphone capture", exc)

    def _capture_music(
        self, source: OpenStream, virtual_rate: int, monitor_rate: int
    ) -> None:
        assert self.music_virtual_buffer is not None
        assert self.music_monitor_buffer is not None
        virtual_resampler = StreamingResampler(source.rate, virtual_rate)
        monitor_resampler = StreamingResampler(source.rate, monitor_rate)
        try:
            while not self.stop_event.is_set():
                raw = source.stream.read(
                    source.frames_per_buffer, exception_on_overflow=False
                )
                stereo = _as_stereo(self._decode(raw, source.sample_format, source.channels))
                self.music_virtual_buffer.push(virtual_resampler.process(stereo))
                self.music_monitor_buffer.push(monitor_resampler.process(stereo))
        except BaseException as exc:
            if not self.stop_event.is_set():
                self._worker_failed("music capture", exc)

    def _write_virtual(self, target: OpenStream) -> None:
        assert self.mic_buffer is not None
        assert self.music_virtual_buffer is not None
        envelope = 1.0
        speech_until = 0.0
        try:
            while not self.stop_event.is_set():
                mic = self.mic_buffer.read(target.frames_per_buffer)
                music = self.music_virtual_buffer.read(target.frames_per_buffer)
                with self.control_lock:
                    mic_gain = self.mic_gain
                    music_gain = self.music_volume
                    send_music = self.send_music
                    auto_duck = self.auto_duck
                    threshold_db = self.voice_threshold_db
                    duck_level = self.duck_level

                mic *= mic_gain
                music *= music_gain
                mic_rms = float(np.sqrt(np.mean(np.square(mic), dtype=np.float64) + 1e-12))
                music_rms = float(
                    np.sqrt(np.mean(np.square(music), dtype=np.float64) + 1e-12)
                )
                mic_db = 20.0 * math.log10(max(mic_rms, 1e-6))
                now = time.monotonic()
                if mic_db >= threshold_db:
                    speech_until = now + 0.5
                target_envelope = duck_level if auto_duck and now < speech_until else 1.0
                duration = target.frames_per_buffer / target.rate
                time_constant = 0.045 if target_envelope < envelope else 0.22
                coefficient = 1.0 - math.exp(-duration / time_constant)
                envelope += (target_envelope - envelope) * coefficient

                if send_music:
                    mixed = mic + music * envelope
                else:
                    mixed = mic
                # A soft limiter prevents wraparound and sounds less harsh than
                # hard clipping when boosted mic and music peaks coincide.
                peak = float(np.max(np.abs(mixed))) if mixed.size else 0.0
                if peak > 0.98:
                    mixed = np.tanh(mixed / 0.98) * 0.98
                target.stream.write(
                    self._encode(mixed, target.sample_format, target.channels),
                    num_frames=target.frames_per_buffer,
                    exception_on_underflow=False,
                )
                with self.meter_lock:
                    self.mic_meter = max(mic_rms, self.mic_meter * 0.82)
                    self.music_meter = max(music_rms, self.music_meter * 0.82)
                    self.duck_meter = envelope
        except BaseException as exc:
            if not self.stop_event.is_set():
                self._worker_failed("virtual output", exc)

    def _write_monitor(self, target: OpenStream) -> None:
        assert self.music_monitor_buffer is not None
        try:
            while not self.stop_event.is_set():
                music = self.music_monitor_buffer.read(target.frames_per_buffer)
                with self.control_lock:
                    gain = self.music_volume
                music *= gain
                target.stream.write(
                    self._encode(music, target.sample_format, target.channels),
                    num_frames=target.frames_per_buffer,
                    exception_on_underflow=False,
                )
        except BaseException as exc:
            if not self.stop_event.is_set():
                self._worker_failed("headphone monitor", exc)

    def _worker_failed(self, component: str, exc: BaseException) -> None:
        if self.failure_reported.is_set():
            return
        self.failure_reported.set()
        self.stop_event.set()
        self.running = False
        detail = f"{component} stopped: {exc}"
        self._post("engine_failed", detail)


class LevelMeter(tk.Canvas):
    def __init__(self, master: tk.Misc, **kwargs: Any) -> None:
        super().__init__(
            master,
            height=12,
            bg="#0b0d12",
            highlightthickness=1,
            highlightbackground=BORDER,
            **kwargs,
        )
        self.bar = self.create_rectangle(0, 0, 0, 12, fill=GREEN, width=0)

    def set_level(self, rms: float) -> None:
        db = 20.0 * math.log10(max(rms, 1e-5))
        fraction = max(0.0, min(1.0, (db + 60.0) / 60.0))
        width = max(1, self.winfo_width() - 2)
        self.coords(self.bar, 1, 1, 1 + width * fraction, max(2, self.winfo_height() - 1))
        self.itemconfigure(self.bar, fill=RED if db > -3.0 else GREEN)


class MicifyApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.config = ConfigStore(CONFIG_PATH)
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.engine = AudioEngine(self.events)
        self.catalog: Optional[DeviceCatalog] = None
        self.selected: dict[str, Optional[DeviceChoice]] = {
            "mic": None,
            "music": None,
            "monitor": None,
            "virtual": None,
        }
        self.choice_maps: dict[str, dict[str, DeviceChoice]] = {}
        self.hotkey_handle: Any = None
        self.tray_icon: Optional[pystray.Icon] = None
        self.restart_busy = False
        self.restart_pending = False
        self.restart_after_id: Optional[str] = None
        self.save_after_id: Optional[str] = None
        self.shutting_down = False

        self._configure_root()
        self._configure_styles()
        self._build_ui()
        self._create_tray()
        self._load_audio_controls()
        self._refresh_devices(initial=True)
        self._install_hotkey(str(self.config.data["hotkey"]), show_error=False)
        self.root.after(50, self._poll_events)
        self.root.after(50, self._update_meters)
        if bool(self.config.data.get("start_minimized", False)):
            self.root.after(0, self._hide_window)

    def _configure_root(self) -> None:
        self.root.title(APP_NAME)
        self.root.geometry("900x780")
        self.root.minsize(780, 700)
        self.root.configure(bg=BG)
        self.root.protocol("WM_DELETE_WINDOW", self._hide_window)

    def _configure_styles(self) -> None:
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure("TFrame", background=BG)
        style.configure("Panel.TFrame", background=PANEL)
        style.configure("TLabel", background=BG, foreground=TEXT, font=("Segoe UI", 10))
        style.configure("Panel.TLabel", background=PANEL, foreground=TEXT)
        style.configure("Muted.TLabel", background=PANEL, foreground=MUTED, font=("Segoe UI", 9))
        style.configure("Title.TLabel", background=BG, foreground=TEXT, font=("Segoe UI Semibold", 24))
        style.configure("Subtitle.TLabel", background=BG, foreground=MUTED, font=("Segoe UI", 10))
        style.configure("Section.TLabel", background=PANEL, foreground=BLUE, font=("Segoe UI Semibold", 11))
        style.configure(
            "TCombobox",
            fieldbackground=PANEL_2,
            background=PANEL_2,
            foreground=TEXT,
            arrowcolor=TEXT,
            bordercolor=BORDER,
            lightcolor=BORDER,
            darkcolor=BORDER,
            padding=6,
        )
        style.map("TCombobox", fieldbackground=[("readonly", PANEL_2)], foreground=[("readonly", TEXT)])
        style.configure(
            "TButton", background=PANEL_2, foreground=TEXT, padding=(12, 7), borderwidth=0
        )
        style.map("TButton", background=[("active", "#2c3442")])
        style.configure("TCheckbutton", background=PANEL, foreground=TEXT)
        style.map("TCheckbutton", background=[("active", PANEL)], foreground=[("active", TEXT)])
        style.configure(
            "Horizontal.TScale",
            background=PANEL,
            troughcolor="#0b0d12",
            bordercolor=PANEL,
            lightcolor=PANEL,
            darkcolor=PANEL,
        )

    def _build_ui(self) -> None:
        outer = ttk.Frame(self.root, padding=(24, 18))
        outer.pack(fill="both", expand=True)

        heading = ttk.Frame(outer)
        heading.pack(fill="x", pady=(0, 14))
        ttk.Label(heading, text="Micify", style="Title.TLabel").pack(side="left")
        ttk.Label(
            heading,
            text="Physical mic + private app audio → VB-CABLE",
            style="Subtitle.TLabel",
        ).pack(side="left", padx=(14, 0), pady=(10, 0))
        ttk.Button(heading, text="Refresh Devices", command=self._refresh_devices).pack(side="right")

        devices_panel = ttk.Frame(outer, style="Panel.TFrame", padding=16)
        devices_panel.pack(fill="x", pady=(0, 12))
        ttk.Label(devices_panel, text="AUDIO ROUTING", style="Section.TLabel").grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 10)
        )
        devices_panel.columnconfigure(1, weight=1)
        labels = {
            "mic": "Physical Mic",
            "music": "Music / App Source",
            "monitor": "My Headphones (Monitor Out)",
            "virtual": "Virtual Mic Out",
        }
        self.device_vars: dict[str, tk.StringVar] = {}
        self.device_boxes: dict[str, ttk.Combobox] = {}
        for row, (kind, label) in enumerate(labels.items(), start=1):
            ttk.Label(devices_panel, text=label, style="Panel.TLabel").grid(
                row=row, column=0, sticky="w", padx=(0, 14), pady=5
            )
            variable = tk.StringVar()
            box = ttk.Combobox(devices_panel, textvariable=variable, state="readonly")
            box.grid(row=row, column=1, sticky="ew", pady=5)
            box.bind("<<ComboboxSelected>>", lambda _event, key=kind: self._device_selected(key))
            self.device_vars[kind] = variable
            self.device_boxes[kind] = box
        ttk.Label(
            devices_panel,
            text=(
                "Tip: route only Spotify/Opera to the selected source in Windows Volume Mixer. "
                "In Fortnite, choose CABLE Output as the microphone."
            ),
            style="Muted.TLabel",
            wraplength=790,
        ).grid(row=5, column=0, columnspan=2, sticky="w", pady=(10, 0))

        controls = ttk.Frame(outer)
        controls.pack(fill="both", expand=True)
        controls.columnconfigure(0, weight=1)
        controls.columnconfigure(1, weight=1)

        levels_panel = ttk.Frame(controls, style="Panel.TFrame", padding=16)
        levels_panel.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        levels_panel.columnconfigure(0, weight=1)
        ttk.Label(levels_panel, text="LEVELS", style="Section.TLabel").grid(
            row=0, column=0, sticky="w", pady=(0, 10)
        )
        self.mic_gain_var = tk.DoubleVar(value=100)
        self.music_volume_var = tk.DoubleVar(value=100)
        self.mic_value_label = ttk.Label(levels_panel, style="Muted.TLabel")
        self.music_value_label = ttk.Label(levels_panel, style="Muted.TLabel")
        self._add_level_control(
            levels_panel, 1, "Mic Gain", self.mic_gain_var, self.mic_value_label, "mic"
        )
        self.mic_meter = LevelMeter(levels_panel)
        self.mic_meter.grid(row=3, column=0, sticky="ew", pady=(2, 16))
        self._add_level_control(
            levels_panel,
            4,
            "Music Volume",
            self.music_volume_var,
            self.music_value_label,
            "music",
        )
        self.music_meter = LevelMeter(levels_panel)
        self.music_meter.grid(row=6, column=0, sticky="ew", pady=(2, 6))

        duck_panel = ttk.Frame(controls, style="Panel.TFrame", padding=16)
        duck_panel.grid(row=0, column=1, sticky="nsew", padx=(6, 0))
        duck_panel.columnconfigure(0, weight=1)
        top = ttk.Frame(duck_panel, style="Panel.TFrame")
        top.grid(row=0, column=0, sticky="ew", pady=(0, 7))
        ttk.Label(top, text="AUTO-DUCKING", style="Section.TLabel").pack(side="left")
        self.auto_duck_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            top,
            text="Enabled",
            variable=self.auto_duck_var,
            command=self._controls_changed,
        ).pack(side="right")
        self.threshold_var = tk.DoubleVar(value=-35)
        self.duck_level_var = tk.DoubleVar(value=15)
        self.threshold_label = ttk.Label(duck_panel, style="Muted.TLabel")
        self.duck_label = ttk.Label(duck_panel, style="Muted.TLabel")
        self._add_duck_control(
            duck_panel,
            1,
            "Voice Threshold",
            self.threshold_var,
            self.threshold_label,
            -60,
            -10,
        )
        self._add_duck_control(
            duck_panel,
            4,
            "Duck Level",
            self.duck_level_var,
            self.duck_label,
            0,
            100,
        )
        self.duck_state_label = ttk.Label(
            duck_panel, text="Music send level: 100%", style="Muted.TLabel"
        )
        self.duck_state_label.grid(row=7, column=0, sticky="w", pady=(8, 0))

        actions = ttk.Frame(outer, style="Panel.TFrame", padding=16)
        actions.pack(fill="x", pady=(12, 0))
        actions.columnconfigure(0, weight=1)
        actions.columnconfigure(1, weight=1)
        self.send_button = tk.Button(
            actions,
            command=self._toggle_music,
            font=("Segoe UI Semibold", 14),
            foreground="white",
            activeforeground="white",
            relief="flat",
            cursor="hand2",
            padx=18,
            pady=12,
        )
        self.send_button.grid(row=0, column=0, rowspan=2, sticky="nsew", padx=(0, 16))

        hotkey_row = ttk.Frame(actions, style="Panel.TFrame")
        hotkey_row.grid(row=0, column=1, sticky="ew")
        hotkey_row.columnconfigure(1, weight=1)
        ttk.Label(hotkey_row, text="Global Hotkey", style="Panel.TLabel").grid(
            row=0, column=0, padx=(0, 10)
        )
        self.hotkey_var = tk.StringVar(value="F9")
        self.hotkey_entry = tk.Entry(
            hotkey_row,
            textvariable=self.hotkey_var,
            bg=PANEL_2,
            fg=TEXT,
            insertbackground=TEXT,
            relief="flat",
            font=("Segoe UI", 10),
        )
        self.hotkey_entry.grid(row=0, column=1, sticky="ew", ipady=7)
        ttk.Button(hotkey_row, text="Set Hotkey", command=self._set_hotkey_clicked).grid(
            row=0, column=2, padx=(8, 0)
        )

        utility_row = ttk.Frame(actions, style="Panel.TFrame")
        utility_row.grid(row=1, column=1, sticky="ew", pady=(12, 0))
        self.start_minimized_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            utility_row,
            text="Start minimized",
            variable=self.start_minimized_var,
            command=self._start_minimized_changed,
        ).pack(side="left")
        ttk.Button(utility_row, text="Minimize to Tray", command=self._hide_window).pack(
            side="right", padx=(8, 0)
        )
        ttk.Button(utility_row, text="Exit", command=self.shutdown).pack(side="right")

        status_frame = ttk.Frame(outer)
        status_frame.pack(fill="x", pady=(10, 0))
        self.status_dot = tk.Canvas(status_frame, width=10, height=10, bg=BG, highlightthickness=0)
        self.status_dot.pack(side="left", padx=(0, 7))
        self.status_dot_id = self.status_dot.create_oval(1, 1, 9, 9, fill=MUTED, width=0)
        self.status_var = tk.StringVar(value="Discovering WASAPI devices…")
        ttk.Label(status_frame, textvariable=self.status_var, style="Subtitle.TLabel").pack(
            side="left", fill="x", expand=True
        )
        ttk.Label(
            status_frame,
            text=f"Settings: {CONFIG_PATH}",
            style="Subtitle.TLabel",
        ).pack(side="right")

    def _add_level_control(
        self,
        panel: ttk.Frame,
        row: int,
        title: str,
        variable: tk.DoubleVar,
        value_label: ttk.Label,
        kind: str,
    ) -> None:
        header = ttk.Frame(panel, style="Panel.TFrame")
        header.grid(row=row, column=0, sticky="ew")
        ttk.Label(header, text=title, style="Panel.TLabel").pack(side="left")
        value_label.pack(in_=header, side="right")
        ttk.Scale(
            panel,
            from_=0,
            to=200,
            variable=variable,
            command=lambda _value, key=kind: self._slider_changed(key),
        ).grid(row=row + 1, column=0, sticky="ew", pady=(5, 2))

    def _add_duck_control(
        self,
        panel: ttk.Frame,
        row: int,
        title: str,
        variable: tk.DoubleVar,
        value_label: ttk.Label,
        minimum: float,
        maximum: float,
    ) -> None:
        header = ttk.Frame(panel, style="Panel.TFrame")
        header.grid(row=row, column=0, sticky="ew")
        ttk.Label(header, text=title, style="Panel.TLabel").pack(side="left")
        value_label.pack(in_=header, side="right")
        ttk.Scale(
            panel,
            from_=minimum,
            to=maximum,
            variable=variable,
            command=lambda _value: self._controls_changed(),
        ).grid(row=row + 1, column=0, sticky="ew", pady=(5, 12))

    def _load_audio_controls(self) -> None:
        audio = self.config.data["audio"]
        self.mic_gain_var.set(_safe_float(audio["mic_gain"], 1.0, 0.0, 2.0) * 100)
        self.music_volume_var.set(
            _safe_float(audio["music_volume"], 1.0, 0.0, 2.0) * 100
        )
        self.auto_duck_var.set(bool(audio["auto_duck"]))
        self.threshold_var.set(
            _safe_float(audio["voice_threshold_db"], -35.0, -60.0, -10.0)
        )
        self.duck_level_var.set(
            _safe_float(audio["duck_level"], 0.15, 0.0, 1.0) * 100
        )
        self.start_minimized_var.set(bool(self.config.data["start_minimized"]))
        self.hotkey_var.set(str(self.config.data["hotkey"]).upper())
        self._update_control_labels()
        self._update_send_button(bool(audio["send_music"]))
        self._apply_engine_controls()

    def _refresh_devices(self, initial: bool = False) -> None:
        self.status_var.set("Refreshing WASAPI devices…")
        self.status_dot.itemconfigure(self.status_dot_id, fill=MUTED)

        def work() -> None:
            try:
                catalog = DeviceCatalog()
                self.events.put(("catalog", (catalog, initial)))
            except BaseException as exc:
                self.events.put(("catalog_error", str(exc)))

        threading.Thread(target=work, name="Micify-DeviceScan", daemon=True).start()

    def _apply_catalog(self, catalog: DeviceCatalog, initial: bool) -> None:
        self.catalog = catalog
        device_config = self.config.data["devices"]
        groups = {
            "mic": catalog.mics,
            "music": catalog.loopbacks,
            "monitor": catalog.outputs,
            "virtual": catalog.outputs,
        }
        for kind, items in groups.items():
            mapping = {item.label: item for item in items}
            self.choice_maps[kind] = mapping
            box = self.device_boxes[kind]
            box["values"] = list(mapping)
            selected = catalog.find_saved(items, str(device_config.get(kind, "")))
            if selected is None:
                if kind == "mic":
                    selected = next(
                        (item for item in items if item.index == catalog.default_mic_index),
                        None,
                    )
                elif kind == "monitor":
                    selected = catalog.find_name(items, "g06-bt")
                elif kind == "virtual":
                    selected = catalog.find_name(items, "cable input")
                elif kind == "music":
                    # Prefer a virtual/app endpoint, but avoid auto-selecting the
                    # VB-CABLE target because using it as source and target feeds back.
                    selected = next(
                        (
                            item
                            for item in items
                            if any(
                                word in item.name.casefold()
                                for word in ("voicemeeter", "aux", "virtual", "spotify")
                            )
                            and "cable input" not in item.name.casefold()
                        ),
                        None,
                    )
                selected = selected or (items[0] if items else None)
            self.selected[kind] = selected
            self.device_vars[kind].set(selected.label if selected else "No compatible device found")
            box.configure(state="readonly" if items else "disabled")
            if selected:
                device_config[kind] = selected.key

        self._schedule_save()
        missing = [kind for kind, value in self.selected.items() if value is None]
        if missing:
            self._set_status(
                False,
                "Missing compatible WASAPI device(s): " + ", ".join(missing),
            )
            return
        if initial:
            self._request_restart(immediate=True)
        else:
            self._request_restart()

    def _device_selected(self, kind: str) -> None:
        label = self.device_vars[kind].get()
        choice = self.choice_maps.get(kind, {}).get(label)
        if choice is None:
            return
        self.selected[kind] = choice
        self.config.data["devices"][kind] = choice.key
        self._schedule_save()
        self._request_restart()

    def _request_restart(self, immediate: bool = False) -> None:
        if self.restart_after_id:
            self.root.after_cancel(self.restart_after_id)
        delay = 0 if immediate else 350
        self.restart_after_id = self.root.after(delay, self._begin_restart)

    def _begin_restart(self) -> None:
        self.restart_after_id = None
        if self.restart_busy:
            self.restart_pending = True
            return
        if not all(self.selected.values()):
            return
        devices = EngineDevices(
            mic=self.selected["mic"],  # type: ignore[arg-type]
            music=self.selected["music"],  # type: ignore[arg-type]
            monitor=self.selected["monitor"],  # type: ignore[arg-type]
            virtual=self.selected["virtual"],  # type: ignore[arg-type]
        )
        self.restart_busy = True
        self._set_status(True, "Starting low-latency audio engine…", pending=True)

        def work() -> None:
            try:
                self.engine.start(devices)
                self.events.put(("restart_done", None))
            except BaseException as exc:
                self.events.put(("restart_error", str(exc)))

        threading.Thread(target=work, name="Micify-EngineStart", daemon=True).start()

    def _slider_changed(self, _kind: str) -> None:
        self._controls_changed()

    def _controls_changed(self) -> None:
        self._update_control_labels()
        self._apply_engine_controls()
        self._schedule_save()

    def _update_control_labels(self) -> None:
        self.mic_value_label.configure(text=f"{self.mic_gain_var.get():.0f}%")
        self.music_value_label.configure(text=f"{self.music_volume_var.get():.0f}%")
        self.threshold_label.configure(text=f"{self.threshold_var.get():.0f} dB")
        self.duck_label.configure(text=f"{self.duck_level_var.get():.0f}%")

    def _apply_engine_controls(self) -> None:
        self.engine.configure(
            self.mic_gain_var.get() / 100.0,
            self.music_volume_var.get() / 100.0,
            bool(self.config.data["audio"]["send_music"]),
            self.auto_duck_var.get(),
            self.threshold_var.get(),
            self.duck_level_var.get() / 100.0,
        )

    def _toggle_music(self) -> None:
        enabled = not bool(self.config.data["audio"]["send_music"])
        self.config.data["audio"]["send_music"] = enabled
        self.engine.set_send_music(enabled)
        self._update_send_button(enabled)
        self._schedule_save()

    def _update_send_button(self, enabled: bool) -> None:
        if enabled:
            self.send_button.configure(
                text="SEND MUSIC TO MIC  •  ON",
                bg=GREEN_DARK,
                activebackground=GREEN,
            )
        else:
            self.send_button.configure(
                text="SEND MUSIC TO MIC  •  OFF",
                bg=RED_DARK,
                activebackground=RED,
            )

    def _schedule_save(self) -> None:
        audio = self.config.data["audio"]
        if hasattr(self, "mic_gain_var"):
            audio["mic_gain"] = round(self.mic_gain_var.get() / 100.0, 3)
            audio["music_volume"] = round(self.music_volume_var.get() / 100.0, 3)
            audio["auto_duck"] = self.auto_duck_var.get()
            audio["voice_threshold_db"] = round(self.threshold_var.get(), 1)
            audio["duck_level"] = round(self.duck_level_var.get() / 100.0, 3)
        if self.save_after_id:
            self.root.after_cancel(self.save_after_id)
        self.save_after_id = self.root.after(350, self._save_now)

    def _save_now(self) -> None:
        self.save_after_id = None
        try:
            self.config.save()
        except OSError as exc:
            self._set_status(False, f"Could not save settings: {exc}")

    def _set_hotkey_clicked(self) -> None:
        self._install_hotkey(self.hotkey_var.get().strip(), show_error=True)

    def _install_hotkey(self, value: str, show_error: bool) -> None:
        value = value.strip().casefold()
        if not value:
            if show_error:
                messagebox.showerror("Invalid hotkey", "Enter a hotkey such as F9 or Ctrl+Shift+M.")
            return
        try:
            new_handle = keyboard.add_hotkey(
                value,
                lambda: self.events.put(("hotkey", None)),
                suppress=False,
                trigger_on_release=True,
            )
        except (ValueError, KeyError, RuntimeError, OSError) as exc:
            if show_error:
                messagebox.showerror("Invalid hotkey", f"Micify could not register '{value}':\n\n{exc}")
            return
        if self.hotkey_handle is not None:
            try:
                keyboard.remove_hotkey(self.hotkey_handle)
            except (KeyError, ValueError):
                pass
        self.hotkey_handle = new_handle
        self.hotkey_var.set(value.upper())
        self.config.data["hotkey"] = value
        self._schedule_save()

    def _start_minimized_changed(self) -> None:
        self.config.data["start_minimized"] = self.start_minimized_var.get()
        self._schedule_save()

    def _create_tray(self) -> None:
        image = Image.new("RGBA", (64, 64), (15, 17, 23, 255))
        draw = ImageDraw.Draw(image)
        draw.rounded_rectangle((20, 8, 44, 40), radius=12, fill=(34, 197, 94, 255))
        draw.arc((13, 20, 51, 53), 0, 180, fill=(237, 242, 247, 255), width=5)
        draw.line((32, 49, 32, 57), fill=(237, 242, 247, 255), width=5)
        draw.line((23, 57, 41, 57), fill=(237, 242, 247, 255), width=5)
        menu = pystray.Menu(
            pystray.MenuItem("Open Micify", lambda _icon, _item: self.events.put(("show", None)), default=True),
            pystray.MenuItem(
                "Toggle Music to Mic",
                lambda _icon, _item: self.events.put(("hotkey", None)),
            ),
            pystray.MenuItem("Exit", lambda _icon, _item: self.events.put(("quit", None))),
        )
        self.tray_icon = pystray.Icon(APP_NAME, image, APP_NAME, menu)
        self.tray_icon.run_detached()

    def _hide_window(self) -> None:
        self.root.withdraw()

    def _show_window(self) -> None:
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def _set_status(self, ok: bool, text: str, pending: bool = False) -> None:
        color = MUTED if pending else (GREEN if ok else RED)
        self.status_dot.itemconfigure(self.status_dot_id, fill=color)
        self.status_var.set(text)

    def _poll_events(self) -> None:
        if self.shutting_down:
            return
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "catalog":
                    catalog, initial = payload
                    self._apply_catalog(catalog, initial)
                elif kind == "catalog_error":
                    self._set_status(False, payload)
                elif kind == "engine_status":
                    ok, text = payload
                    self._set_status(ok, text)
                elif kind == "engine_failed":
                    self._set_status(False, payload)
                    threading.Thread(
                        target=self.engine.stop,
                        name="Micify-FailureCleanup",
                        daemon=True,
                    ).start()
                elif kind == "restart_done":
                    self.restart_busy = False
                    if self.restart_pending:
                        self.restart_pending = False
                        self._begin_restart()
                elif kind == "restart_error":
                    self.restart_busy = False
                    self._set_status(False, payload)
                    if self.restart_pending:
                        self.restart_pending = False
                        self._begin_restart()
                elif kind == "hotkey":
                    self._toggle_music()
                elif kind == "show":
                    self._show_window()
                elif kind == "quit":
                    self.shutdown()
                    return
        except queue.Empty:
            pass
        self.root.after(50, self._poll_events)

    def _update_meters(self) -> None:
        if self.shutting_down:
            return
        mic, music, duck = self.engine.meters()
        self.mic_meter.set_level(mic)
        self.music_meter.set_level(music)
        self.duck_state_label.configure(text=f"Music send level: {duck * 100:.0f}%")
        self.root.after(50, self._update_meters)

    def shutdown(self) -> None:
        if self.shutting_down:
            return
        self.shutting_down = True
        try:
            if self.save_after_id:
                self.root.after_cancel(self.save_after_id)
            self._save_now()
            if self.hotkey_handle is not None:
                keyboard.remove_hotkey(self.hotkey_handle)
            keyboard.unhook_all_hotkeys()
        except (OSError, KeyError, ValueError):
            pass
        if self.tray_icon is not None:
            self.tray_icon.stop()

        def finish() -> None:
            try:
                self.engine.stop()
            finally:
                self.events.put(("destroy", None))

        def wait_for_finish() -> None:
            try:
                kind, _payload = self.events.get_nowait()
                if kind == "destroy":
                    self.root.destroy()
                    return
            except queue.Empty:
                pass
            self.root.after(40, wait_for_finish)

        threading.Thread(target=finish, name="Micify-Shutdown", daemon=True).start()
        wait_for_finish()


def main() -> None:
    if sys.platform != "win32":
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror("Micify", "Micify requires Windows 10 or Windows 11 with WASAPI.")
        root.destroy()
        return
    root = tk.Tk()
    try:
        MicifyApp(root)
        root.mainloop()
    except BaseException as exc:
        details = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        try:
            messagebox.showerror("Micify - fatal error", f"{exc}\n\n{details[-1800:]}")
        finally:
            try:
                root.destroy()
            except tk.TclError:
                pass


if __name__ == "__main__":
    main()

