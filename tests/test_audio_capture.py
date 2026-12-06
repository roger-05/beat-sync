"""Capture backend tests. No audio hardware needed: soundcard, pactl and parec are faked.

    python -m pytest tests
"""
import contextlib
import os
import stat
import sys
import time
import types

import numpy as np
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

import audio_capture as ac          # noqa: E402
import bpm_detector                 # noqa: E402
from synth import SR, make_track    # noqa: E402


# --- fake soundcard (Windows backend) ---------------------------------------
class FakeRecorder:
    def __init__(self, frames):
        self.frames, self.pos, self.exited = frames, 0, 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.exited += 1

    def record(self, numframes):
        out = self.frames[self.pos:self.pos + numframes]
        self.pos += numframes
        if len(out) < numframes:
            out = np.vstack((out, np.zeros((numframes - len(out), 2), np.float32)))
        return out


class FakeLoopback:
    isloopback = True

    def __init__(self, name, frames):
        self.name, self.frames, self.last_recorder, self.args = name, frames, None, None

    def recorder(self, samplerate, channels, blocksize):
        self.args = (samplerate, channels, blocksize)
        self.last_recorder = FakeRecorder(self.frames)
        return self.last_recorder


class FakeMic:
    isloopback = False
    name = "Microphone (USB)"


@pytest.fixture
def fake_windows(monkeypatch):
    stereo = np.stack((np.full(4096, 0.5, np.float32), np.full(4096, -0.25, np.float32)), axis=1)
    speakers = FakeLoopback("Speakers (Realtek)", stereo)
    headset = FakeLoopback("Headset (Bluetooth)", stereo)
    module = types.SimpleNamespace(
        all_microphones=lambda include_loopback=False: [speakers, headset, FakeMic()] if include_loopback else [FakeMic()],
        default_speaker=lambda: speakers)
    monkeypatch.setattr(ac, "IS_WINDOWS", True)
    monkeypatch.setattr(ac, "_soundcard_module", module)
    monkeypatch.setattr(ac, "com_apartment", contextlib.nullcontext)     # ctypes.windll does not exist here
    return speakers, headset


def test_windows_lists_only_outputs_and_follows_default(fake_windows):
    assert ac.list_monitor_sources() == ["Speakers (Realtek)", "Headset (Bluetooth)"]
    assert ac.list_sources() == ac.list_monitor_sources()
    assert ac.find_monitor_source() == "Speakers (Realtek)"


def test_windows_capture_returns_mono_float32_and_asks_for_our_rate(fake_windows):
    speakers, _ = fake_windows
    cap = ac.open_capture("Speakers (Realtek)", 22050, 1024)
    buf = cap.read(1024 * 4)
    assert len(buf) == 1024 * 4
    assert np.allclose(np.frombuffer(buf, np.float32), 0.125)       # (0.5 + -0.25) / 2
    assert speakers.args[:2] == (22050, 2)
    cap.close()
    cap.close()                                                      # closing twice is harmless
    assert speakers.last_recorder.exited == 1


def test_windows_interrupt_ends_the_stream_without_touching_the_device(fake_windows):
    speakers, _ = fake_windows
    cap = ac.open_capture("Headset (Bluetooth)", 22050, 1024)
    cap.interrupt()
    assert cap.read(4096) == b""
    assert fake_windows[1].last_recorder.exited == 0                 # only close() releases it
    cap.close()
    assert fake_windows[1].last_recorder.exited == 1


def test_windows_unknown_output_is_a_readable_error(fake_windows):
    with pytest.raises(RuntimeError, match="not found"):
        ac.open_capture("Nope", 22050, 1024)


def test_windows_missing_soundcard_package_is_a_readable_error(monkeypatch):
    monkeypatch.setattr(ac, "IS_WINDOWS", True)
    monkeypatch.setattr(ac, "com_apartment", contextlib.nullcontext)
    monkeypatch.setattr(ac, "_soundcard_module", None)
    monkeypatch.setitem(sys.modules, "soundcard", None)             # makes `import soundcard` fail
    with pytest.raises(RuntimeError, match="pip install soundcard"):
        ac.find_monitor_source()


# --- fake pactl / parec (Linux backend) -------------------------------------
linux_only = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX shell scripts")


@pytest.fixture
def fake_pulse(tmp_path, monkeypatch):
    pactl = tmp_path / "pactl"
    pactl.write_text("#!/bin/sh\n"
                     'case "$1 $2" in\n'
                     '  "list short") printf "0\\talsa_input.mic\\tx\\n1\\talsa_output.a.monitor\\tx\\n2\\talsa_output.b.monitor\\tx\\n" ;;\n'
                     '  "get-default-sink "*) echo alsa_output.b ;;\n'
                     "esac\n")
    parec = tmp_path / "parec"
    parec.write_text("#!/bin/sh\n"
                     "exec python3 -c \"import sys,time; sys.stdout.buffer.write(bytes(4096)); sys.stdout.flush(); time.sleep(30)\"\n")
    for f in (pactl, parec):
        f.chmod(f.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(ac, "IS_WINDOWS", False)


@linux_only
def test_linux_sources_and_default_monitor(fake_pulse):
    assert ac.list_sources() == ["alsa_input.mic", "alsa_output.a.monitor", "alsa_output.b.monitor"]
    assert ac.list_monitor_sources() == ["alsa_output.a.monitor", "alsa_output.b.monitor"]
    assert ac.find_monitor_source() == "alsa_output.b.monitor"


@linux_only
def test_linux_parec_read_interrupt_close(fake_pulse):
    cap = ac.open_capture("alsa_output.b.monitor", 22050, 1024)
    assert len(cap.read(4096)) == 4096
    started = time.monotonic()
    cap.interrupt()
    assert cap.read(4096) == b""                                      # blocked reader is released
    cap.close()
    assert time.monotonic() - started < 3


@linux_only
def test_linux_missing_tools_message(monkeypatch):
    monkeypatch.setattr(ac, "IS_WINDOWS", False)
    monkeypatch.setenv("PATH", "/nonexistent")
    with pytest.raises(RuntimeError, match="pactl/parec not found"):
        ac.find_monitor_source()


# --- the detector thread on top of a capture --------------------------------
class ScriptedCapture:
    """Hands out a synthetic track as fast as it is read, then ends the stream."""

    def __init__(self, audio):
        self.data, self.pos, self.closed, self.interrupted = audio.tobytes(), 0, False, False

    def read(self, nbytes):
        out = self.data[self.pos:self.pos + nbytes]
        self.pos += nbytes
        return out

    def interrupt(self):
        self.interrupted = True

    def close(self):
        self.closed = True


def test_detector_thread_finds_the_tempo_and_closes_the_capture(monkeypatch):
    caps = []
    monkeypatch.setattr(bpm_detector, "open_capture", lambda *a: caps.append(ScriptedCapture(make_track(128, 15, seed=5))) or caps[-1])
    det = bpm_detector.BpmDetector("any")
    det.start()
    deadline = time.monotonic() + 10
    while det.bpm is None and time.monotonic() < deadline:
        time.sleep(0.05)
    det.stop()
    assert det.bpm and abs(det.bpm / 128 - 1) < 0.02
    deadline = time.monotonic() + 3
    while not caps[0].closed and time.monotonic() < deadline:
        time.sleep(0.05)
    assert caps[0].closed and caps[0].interrupted
    assert SR == bpm_detector.SR
