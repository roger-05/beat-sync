"""BPM 検出のテスト（合成音源を使うので、音楽ファイルも音声デバイスも要らない）。

    python tests/test_bpm_detector.py     # そのまま実行できる
    python -m pytest tests                # pytest でも可
"""
import os
import sys

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from bpm_detector import BpmTracker, fold_octave          # noqa: E402
from synth import SR, make_track, run_tracker             # noqa: E402


def octave_error_percent(est, true):
    """2 倍／半分の違いは無視して、テンポのずれを % で返す。"""
    k = round(np.log2(est / true))
    return 100 * (est / (true * 2 ** k) - 1)


def test_fold_octave():
    assert fold_octave(75) == 150
    assert fold_octave(170) == 85
    assert fold_octave(0) is None


def test_accuracy_across_tempos_and_styles():
    styles = [dict(), dict(swing=0.2), dict(hats=False), dict(level_db=-35), dict(reverb=False, pad=False)]
    for bpm in (68, 83, 99, 116, 128, 141, 157, 171):
        for i, style in enumerate(styles):
            tracker = BpmTracker()
            run_tracker(tracker, make_track(bpm, 15, seed=bpm + i, **style))
            assert tracker.bpm is not None, (bpm, style)
            assert abs(octave_error_percent(tracker.bpm, bpm)) < 1.0, (bpm, style, tracker.bpm)


def test_first_estimate_is_fast():
    tracker = BpmTracker()
    log = run_tracker(tracker, make_track(128, 10, seed=1))
    first = next(t for t, bpm, _, _ in log if bpm)
    assert first <= 3.5, first                     # 音が鳴り始めてから約 3 秒で最初の値が出る


def test_follows_tempo_change():
    audio = np.concatenate([make_track(120, 15, seed=1), make_track(150, 15, seed=2)])
    tracker = BpmTracker()
    log = run_tracker(tracker, audio)
    reached = next(t for t, bpm, _, _ in log if t > 15 and bpm and abs(bpm / 150 - 1) < 0.02)
    assert reached - 15 < 6.0, reached - 15


def test_silence_resets_and_new_song_is_detected():
    audio = np.concatenate([make_track(120, 10, seed=3), np.zeros(4 * SR, np.float32), make_track(138, 10, seed=4)])
    tracker = BpmTracker()
    log = run_tracker(tracker, audio)
    assert any(t > 10 and bpm is None for t, bpm, _, _ in log)      # 無音で BPM が消える
    assert abs(tracker.bpm / 138 - 1) < 0.02


def test_no_beat_means_no_bpm():
    t = np.arange(20 * SR) / SR
    rng = np.random.default_rng(0)
    for name, audio in {
        "white noise": rng.standard_normal(20 * SR) * 0.1,
        "sustained chord": sum(0.1 * np.sin(2 * np.pi * f * t) for f in (220, 277.2, 329.6)),
    }.items():
        tracker = BpmTracker()
        run_tracker(tracker, audio.astype(np.float32))
        assert tracker.bpm is None, name


def test_audible_flag_is_true_for_beatless_sound_and_false_for_silence():
    t = np.arange(12 * SR) / SR
    chord = sum(0.1 * np.sin(2 * np.pi * f * t) for f in (220, 277.2, 329.6)).astype(np.float32)
    tracker = BpmTracker()
    run_tracker(tracker, chord)
    assert tracker.audible and tracker.bpm is None          # 音は鳴っているがビートは無い
    run_tracker(tracker, np.zeros(4 * SR, np.float32))
    assert not tracker.audible


def test_arbitrary_chunk_sizes_give_same_result():
    audio = make_track(110, 12, seed=7)
    results = []
    for chunk in (256, 1000, 4096):
        tracker = BpmTracker()
        run_tracker(tracker, audio, chunk=chunk)
        results.append(tracker.bpm)
    assert max(results) - min(results) < 1.0, results


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"ok  {name}")
