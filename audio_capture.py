"""System-audio capture: one small interface, one backend per platform.

Linux    PulseAudio / PipeWire, by running `parec` on the default output's monitor source.
Windows  WASAPI loopback of the default output device, through the `soundcard` package.
         Native to Windows: nothing besides the pip package (bundled in the exe) is needed.

Every capture object has the same three methods, used by bpm_detector.BpmDetector:

    read(nbytes)  -> bytes   Raw little-endian float32 mono samples at the requested rate.
                             Fewer bytes than asked means the stream has ended.
    interrupt()              Wake a blocked read() from ANY thread. Releases nothing.
    close()                  Release everything. Call it from the thread that created the capture.

"Sources" are named outputs: `<sink>.monitor` on Linux, the output device's name on Windows.
"""
import contextlib
import shutil
import subprocess
import threading
import warnings

import numpy as np

from compat import IS_WINDOWS

FLOAT_BYTES = 4


# ---------------------------------------------------------------------------
# Windows: WASAPI loopback (via soundcard)
# ---------------------------------------------------------------------------
_soundcard_module = None


def _soundcard():
    """Import soundcard lazily: it loads platform audio libraries at import time."""
    global _soundcard_module
    if _soundcard_module is None:
        try:
            import soundcard
        except ImportError as e:
            raise RuntimeError("The 'soundcard' package is missing. Install it with: pip install soundcard") from e
        # soundcard warns on every small buffer overrun. They are harmless for tempo detection.
        warnings.filterwarnings("ignore", message="data discontinuity")
        _soundcard_module = soundcard
    return _soundcard_module


@contextlib.contextmanager
def com_apartment():
    """Make sure the calling thread can use COM (needed by WASAPI). No-op outside Windows.

    soundcard initialises COM only in the thread that imports it, but the detector and its
    watcher run in their own threads. Initialising here is cheap and safe to nest. If the
    thread is already a Qt (STA) thread, Windows answers RPC_E_CHANGED_MODE and we leave it alone.
    """
    if not IS_WINDOWS:
        yield
        return
    import ctypes
    hr = ctypes.windll.ole32.CoInitializeEx(None, 0x0)          # COINIT_MULTITHREADED
    initialised = hr in (0, 1)                                  # S_OK or S_FALSE: must be balanced
    try:
        yield
    finally:
        if initialised:
            ctypes.windll.ole32.CoUninitialize()


def _windows_outputs():
    """Names of the active output devices (each one can be captured as a loopback)."""
    with com_apartment():
        sc = _soundcard()
        return [m.name for m in sc.all_microphones(include_loopback=True) if getattr(m, "isloopback", False)]


def _windows_default_output():
    with com_apartment():
        try:
            return _soundcard().default_speaker().name
        except Exception as e:
            raise RuntimeError(f"No audio output device found ({e}).") from e


class WasapiLoopbackCapture:
    """Records what an output device is playing. WASAPI converts to our rate; we average to mono.

    Loopback produces no data at all while nothing is playing. soundcard fills that gap with
    zeros, so read() keeps returning at real-time speed and the tracker's silence logic works.
    """
    CHANNELS = 2

    def __init__(self, source, rate, chunk=None):
        sc = _soundcard()
        matches = [m for m in sc.all_microphones(include_loopback=True)
                   if getattr(m, "isloopback", False) and m.name == source]
        if not matches:
            raise RuntimeError(f"Audio output '{source}' not found.")
        self._interrupted = threading.Event()
        self._closed = False
        self._recorder = matches[0].recorder(samplerate=rate, channels=self.CHANNELS, blocksize=rate // 4)
        self._recorder.__enter__()

    def read(self, nbytes):
        if self._interrupted.is_set():
            return b""
        try:
            frames = self._recorder.record(numframes=nbytes // FLOAT_BYTES)    # (frames, CHANNELS) float32
        except Exception:
            return b""                                  # device removed or changed: end the stream, the caller reconnects
        if self._interrupted.is_set():
            return b""
        return np.ascontiguousarray(frames.mean(axis=1), dtype=np.float32).tobytes()

    def interrupt(self):
        # Only a flag: touching COM objects from another thread while read() is using them could crash.
        # read() returns within one chunk (about 50 ms), and the owning thread then calls close().
        self._interrupted.set()

    def close(self):
        self._interrupted.set()
        if self._closed:
            return
        self._closed = True
        try:
            self._recorder.__exit__(None, None, None)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Linux: PulseAudio / PipeWire (via parec)
# ---------------------------------------------------------------------------
def _pactl(*args):
    try:
        return subprocess.run(["pactl", *args], capture_output=True, text=True, check=True).stdout
    except FileNotFoundError as e:
        raise RuntimeError("pactl/parec not found. Install libpulse (pipewire-pulse provides the server).") from e
    except subprocess.CalledProcessError as e:
        raise RuntimeError(f"pactl failed: {(e.stderr or '').strip() or e}") from e


def _linux_sources():
    return [line.split("\t")[1] for line in _pactl("list", "short", "sources").splitlines() if "\t" in line]


def _linux_default_monitor():
    """Monitor source of the default output device."""
    if not (shutil.which("pactl") and shutil.which("parec")):
        raise RuntimeError("pactl/parec not found. Install libpulse (pipewire-pulse provides the server).")
    monitors = [s for s in _linux_sources() if s.endswith(".monitor")]
    default = _pactl("get-default-sink").strip() + ".monitor"
    if default in monitors:
        return default
    if monitors:
        return monitors[0]
    raise RuntimeError("No .monitor source found. Check `pactl list short sources`.")


class ParecCapture:
    """Runs `parec` as a child process and reads raw float32 mono data from its stdout."""

    def __init__(self, source, rate, chunk=None):
        cmd = ["parec", f"--device={source}", "--format=float32le", f"--rate={rate}", "--channels=1",
               "--latency-msec=100", "--client-name=Beat Sync", "--stream-name=beat-detection"]
        self._proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def read(self, nbytes):
        return self._proc.stdout.read(nbytes)

    def interrupt(self):
        if self._proc.poll() is None:
            self._proc.terminate()                      # the blocked read() sees end-of-file

    def close(self):
        self.interrupt()
        try:
            self._proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            self._proc.wait()
        self._proc.stdout.close()


# ---------------------------------------------------------------------------
# Public API (platform dispatch)
# ---------------------------------------------------------------------------
def list_sources():
    """Every source the platform reports. On Windows these are the output devices."""
    return _windows_outputs() if IS_WINDOWS else _linux_sources()


def list_monitor_sources():
    """Sources that carry "what you hear": the ones that make sense to offer in the UI."""
    if IS_WINDOWS:
        return _windows_outputs()
    return [s for s in _linux_sources() if s.endswith(".monitor")]


def find_monitor_source():
    """The source that follows the default output device."""
    return _windows_default_output() if IS_WINDOWS else _linux_default_monitor()


def open_capture(source, rate, chunk=None):
    """Start capturing `source` as float32 mono at `rate` Hz."""
    return (WasapiLoopbackCapture if IS_WINDOWS else ParecCapture)(source, rate, chunk)
