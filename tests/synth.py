"""テスト用の合成音源ジェネレーター（キック・スネア・ハイハット・ベース・パッド + 残響）。

実際の音楽ファイルが無くても BPM 検出の挙動を確認できるようにするためのもの。
"""
import numpy as np

SR = 22050


def _kick(n):
    t = np.arange(n) / SR
    freq = 50 + 90 * np.exp(-t * 30)                 # 140 Hz から 50 Hz へ急降下
    return np.sin(2 * np.pi * np.cumsum(freq) / SR) * np.exp(-t * 18)


def _noise_burst(n, decay, rng, hp=True):
    t = np.arange(n) / SR
    x = rng.standard_normal(n) * np.exp(-t * decay)
    if hp:
        x = np.diff(x, prepend=0.0)                  # 簡易ハイパス
    return x


def make_track(bpm, seconds, seed=0, swing=0.0, drift=0.0, level_db=-12.0, reverb=True,
               hats=True, snare=True, pad=True, offbeat_kick=False):
    """bpm でビートを刻む音源を作る。swing は裏拍の遅れ（拍に対する割合）、drift はテンポの揺れの割合。"""
    rng = np.random.default_rng(seed)
    n_total = int(seconds * SR)
    out = np.zeros(n_total + SR)
    kick = _kick(int(0.25 * SR))
    snr = _noise_burst(int(0.18 * SR), 25, rng)
    hat = _noise_burst(int(0.05 * SR), 120, rng)

    t = 0.0
    beat = 0
    while t < seconds:
        period = 60.0 / bpm * (1 + drift * np.sin(2 * np.pi * t / 20.0))
        pos = int(t * SR)
        out[pos:pos + len(kick)] += kick
        if offbeat_kick and beat % 4 == 3:
            p2 = int((t + period * 0.5) * SR)
            out[p2:p2 + len(kick)] += 0.7 * kick
        if snare and beat % 2 == 1:
            out[pos:pos + len(snr)] += 0.5 * snr
        if hats:
            p2 = int((t + period * (0.5 + swing)) * SR)
            out[p2:p2 + len(hat)] += 0.25 * hat
        t += period
        beat += 1

    tt = np.arange(len(out)) / SR
    if pad:                                          # 持続和音（リズム情報を持たない成分）
        for f in (220.0, 277.2, 329.6):
            out += 0.08 * np.sin(2 * np.pi * f * tt * (1 + 0.002 * np.sin(2 * np.pi * 5 * tt)))
    if reverb:
        ir = rng.standard_normal(int(0.25 * SR)) * np.exp(-np.arange(int(0.25 * SR)) / (0.06 * SR))
        ir[0] = 1.0
        spec = np.fft.rfft(out, len(out) + len(ir))
        out = np.fft.irfft(spec * np.fft.rfft(ir, len(out) + len(ir)))[:n_total + SR]
    out = out[:n_total]
    out *= 10 ** (level_db / 20) / (np.sqrt(np.mean(out ** 2)) + 1e-12)
    return out.astype(np.float32)


def run_tracker(tracker, audio, chunk=1024):
    """audio を流し込み、(経過秒, bpm, raw, 信頼度) のリストを返す（0.5 秒ごとの値が変わったときの記録）。"""
    log = []
    last = None
    for i in range(0, len(audio) - chunk + 1, chunk):
        tracker.feed(audio[i:i + chunk])
        key = (tracker.bpm, tracker.raw)
        if key != last:
            log.append(((i + chunk) / SR, tracker.bpm, tracker.raw, tracker.confidence))
            last = key
    return log
