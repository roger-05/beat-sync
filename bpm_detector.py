import argparse
import math
import shutil
import statistics
import subprocess
import sys
import threading
import time
from collections import deque

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

SR = 22050                  # 解析用サンプルレート（テンポ検出には低めで十分。軽くなる）
N_FFT = 1024                # STFT の窓長（約 46 ms）
HOP = 256                   # フレーム間隔（約 11.6 ms）。細かいほどテンポ精度が上がる
FPS = SR / HOP              # オンセット包絡のフレームレート（約 86 fps）
CHUNK = HOP * 4             # parec から一度に読むサンプル数（約 46 ms）
N_BANDS = 24                # メルバンド数
N_GROUPS = 4                # バンドをこの数のグループ（低域〜高域）に分け、グループごとにリズムを解析する
F_MIN, F_MAX = 40.0, 10000.0
LOG_GAMMA = 100.0           # 対数圧縮の強さ。大きいほど小さい音量の変化にも反応する

BPM_LO, BPM_HI = 80.0, 160.0    # 優先するテンポ範囲（オクターブ折り返しに使う）
RANGE_MARGIN = 0.03             # 範囲の両端に持たせる余裕（3%）。端付近で 2 倍／半分に飛ぶのを防ぐ
CAND_STEP = 0.25                # テンポ候補の刻み幅（BPM）
N_HARMONICS = 4                 # 櫛形スコアで使う自己相関の倍数ラグの数

WIN_MAX_SEC = 8.0           # 解析に使う最大の長さ。長いほど安定、短いほど曲の切り替わりに速く反応
WIN_MIN_SEC = 3.0           # この長さが溜まったら最初の推定を出す（これが「立ち上がりの速さ」）
EST_INTERVAL_SEC = 0.5      # 推定を更新する間隔
MIN_CONFIDENCE = 0.06       # これ未満の推定は採用しない（リズムが不明瞭な区間では前の値を保持）
GROUP_MIN_STD = 0.01        # オンセット強度の変動がこれ未満の帯域グループは「リズム無し」として使わない
MIN_GROUPS = 2              # 使える帯域グループがこれ未満なら判定しない（持続音だけのパッドなどを除外）
RECENCY_TAPER = 0.4         # 解析窓の古い側の重み（新しい側は 1.0）。小さいほど曲の切り替わりに速く反応する

LOST_SECONDS = 20.0         # 確かな推定がこの秒数出なかったら（音は鳴っているがビートが無い）BPM を破棄する
SNAP = 0.04                 # この割合以内の違いなら「同じテンポ」とみなして滑らかに追従
SMOOTH_ALPHA = 0.35         # 追従の速さ（1 に近いほど速い）
JUMP_CONFIRM = 3            # 大きく違う値が何回連続で一致したら乗り換えるか（0.5 秒 × 3 = 1.5 秒）

SILENCE_RMS = 1e-4          # これ未満のチャンクは無音とみなす
SILENCE_HOLD = 2.0          # 無音がこの秒数続いたら「音なし」として状態をリセット


def fold_octave(bpm, lo=BPM_LO, hi=BPM_HI):
    """テンポを 2 倍／半分にして [lo, hi) に収める。例: 75 → 150"""
    if not bpm or bpm <= 0:
        return None
    while bpm < lo:
        bpm *= 2
    while bpm >= hi:
        bpm /= 2
    return bpm


# ---------------------------------------------------------------------------
# オンセット強度（音の立ち上がりの強さ）の計算
# ---------------------------------------------------------------------------
def _mel_filterbank(sr, n_fft, n_bands, fmin, fmax):
    """三角形メルフィルタバンク。形状は (周波数ビン数, バンド数)。各バンドは平均を取る形に正規化。"""
    def hz2mel(f):
        return 2595.0 * np.log10(1.0 + f / 700.0)

    def mel2hz(m):
        return 700.0 * (10.0 ** (m / 2595.0) - 1.0)

    edges = mel2hz(np.linspace(hz2mel(fmin), hz2mel(fmax), n_bands + 2))
    freqs = np.fft.rfftfreq(n_fft, 1.0 / sr)
    fb = np.zeros((len(freqs), n_bands), dtype=np.float32)
    for i in range(n_bands):
        lo, mid, hi = edges[i], edges[i + 1], edges[i + 2]
        tri = np.minimum((freqs - lo) / (mid - lo), (hi - freqs) / (hi - mid))
        fb[:, i] = np.clip(tri, 0.0, None)
    fb /= np.maximum(fb.sum(axis=0, keepdims=True), 1e-9)
    return fb


class OnsetEnvelope:
    """ストリーミング対応のオンセット強度計算。サンプルを渡すとフレームごと・帯域グループごとの値が返る。"""

    def __init__(self):
        self._win = np.hanning(N_FFT).astype(np.float32)
        self._fb = _mel_filterbank(SR, N_FFT, N_BANDS, F_MIN, F_MAX)
        self.reset()

    def reset(self):
        self._tail = np.zeros(N_FFT - HOP, dtype=np.float32)   # フレームの重なり用に前回の末尾を保持
        self._prev = None                                      # 直前フレームの対数スペクトル
        self._skip = N_FFT // HOP                              # 開始直後は無音からの立ち上がりが偽のオンセットになるので捨てる

    def process(self, samples):
        """samples の長さは HOP の倍数。戻り値は形状 (フレーム数, N_GROUPS) のオンセット強度（開始直後は少なくなる）。"""
        x = np.concatenate((self._tail, samples))
        self._tail = x[-(N_FFT - HOP):].copy()
        frames = sliding_window_view(x, N_FFT)[::HOP]
        mag = np.abs(np.fft.rfft(frames * self._win, axis=1))
        logs = np.log1p(LOG_GAMMA * (mag @ self._fb))            # (フレーム数, バンド数)

        prev = logs[:1] if self._prev is None else self._prev[None, :]
        ref = np.vstack((prev, logs[:-1]))                       # 各フレームの「1 つ前」
        # SuperFlux 風: 前フレームを周波数方向に ±1 バンドで最大値フィルタし、ビブラートによる誤反応を抑える
        padded = np.pad(ref, ((0, 0), (1, 1)), mode="edge")
        ref = np.maximum(np.maximum(padded[:, :-2], padded[:, 1:-1]), padded[:, 2:])
        flux = np.maximum(logs - ref, 0.0)                       # 半波整流
        self._prev = logs[-1].copy()
        if self._skip:
            drop = min(self._skip, len(flux))
            flux, self._skip = flux[drop:], self._skip - drop
        # バンドを低域〜高域の N_GROUPS 個にまとめる。ハイハットなど高域の音がバスドラムを埋もれさせないように、
        # 後段ではグループごとに別々に解析する
        return flux.reshape(len(flux), N_GROUPS, N_BANDS // N_GROUPS).mean(axis=2)


# ---------------------------------------------------------------------------
# テンポ推定（オンセット包絡 → BPM）
# ---------------------------------------------------------------------------
_CAND = np.arange(BPM_LO * (1 - RANGE_MARGIN), BPM_HI * (1 + RANGE_MARGIN), CAND_STEP)
_PERIOD = 60.0 * FPS / _CAND                                     # 各候補の周期（フレーム単位、小数）
# 120 BPM 付近をわずかに優遇する弱い事前分布（σ = 1 オクターブ）。3:2 のような紛らわしい候補の決め手になる
_PRIOR = np.exp(-0.5 * (np.log2(_CAND / 120.0) / 1.0) ** 2)


def estimate_tempo(env):
    """オンセット包絡 (フレーム数, グループ数) から (bpm, 信頼度) を返す。判定できなければ (None, 0)。

    自己相関は拍の周期の整数倍で山になる。そこでテンポ候補 b ごとに、
    周期 P の 1, 2, 3, 4 倍のラグでの自己相関値を平均する（櫛形スコア）。
    倍数を使うことで、小数ラグの誤差が増幅されて分解能が上がる。
    自己相関は帯域グループごとに求めて平均する（どの帯域でも共通して刻まれている周期を重視）。
    """
    env = np.asarray(env, dtype=np.float64)
    n = len(env)
    x = env - env.mean(axis=0)
    sd = x.std(axis=0)
    alive = sd > GROUP_MIN_STD                   # 変動がほぼ無いグループ（持続音や無音）は使わない
    if alive.sum() < MIN_GROUPS:
        return None, 0.0
    x = np.minimum(x[:, alive] / sd[alive], 4.0)     # 突出した 1 発（クラッシュシンバル等）に支配されないように
    if RECENCY_TAPER < 1.0:
        x = x * np.linspace(RECENCY_TAPER, 1.0, n)[:, None]    # 新しいデータほど重く

    nfft = 1 << int(math.ceil(math.log2(2 * n)))
    spec = np.fft.rfft(x, nfft, axis=0)
    ac = np.fft.irfft(spec * np.conj(spec), nfft, axis=0)[: n // 2 + 1]
    ac = (ac / ac[0]).mean(axis=1)               # ラグ 0 を 1 に正規化（biased: 長いラグほど自然に弱くなる）→ グループ平均

    lags = np.arange(len(ac))
    score = np.zeros(len(_CAND))
    weight = np.zeros(len(_CAND))
    for k in range(1, N_HARMONICS + 1):
        lag = k * _PERIOD
        usable = lag <= lags[-1]                 # 窓が短いときは使える倍数だけを使う
        score += np.where(usable, np.interp(lag, lags, ac), 0.0)
        weight += usable
    score = np.where(weight >= 2, score / np.maximum(weight, 1), -1.0)   # 2 個未満しか使えない候補は無効

    biased = score * _PRIOR
    i = int(np.argmax(biased))
    if score[i] <= 0:
        return None, 0.0

    offset = 0.0                                 # 放物線補間でグリッド刻みより細かい位置を求める
    if 0 < i < len(_CAND) - 1:
        y0, y1, y2 = score[i - 1], score[i], score[i + 1]    # 事前分布を掛ける前の値で補間（120 BPM への偏りを避ける）
        denom = y0 - 2 * y1 + y2
        if denom < 0:
            offset = float(np.clip(0.5 * (y0 - y2) / denom, -1.0, 1.0))
    bpm = float(_CAND[i] + offset * CAND_STEP)
    confidence = float(score[i] - np.median(score[score > -1.0]))   # 全候補の中央値からの突出度
    return bpm, confidence


class BpmTracker:
    """純粋なロジック（I/O なし）。音声サンプルを feed() し、.bpm（平滑化済み）を読む。"""

    def __init__(self):
        self._onset = OnsetEnvelope()
        self._max_len = int(WIN_MAX_SEC * FPS)
        self._min_len = int(WIN_MIN_SEC * FPS)
        self._est_every = int(EST_INTERVAL_SEC * FPS)
        self._reset()

    def _reset(self):
        self._onset.reset()
        self._env = np.zeros((0, N_GROUPS), dtype=np.float32)
        self._pending = np.zeros(0, dtype=np.float32)     # HOP の倍数に満たない端数のサンプル
        self._since_est = 0
        self._silent_samples = 0
        self._idle = False                                # 無音が続いて解析を止めている状態
        self._jump = deque(maxlen=JUMP_CONFIRM)           # 大きく違う推定値の候補
        self._lost_frames = 0                             # 確かな推定が出ていない期間（フレーム数）
        self.raw = None                                   # 直近の生の推定値（平滑化前）
        self.confidence = 0.0
        self.bpm = None                                   # 平滑化済みの結果。None = 不明 / 無音
        self.audible = False                              # 音が鳴っているか（ビートが無くても True）。BPM を手動で上書きするときの表示判定に使う

    def feed(self, samples):
        """任意の長さの float32 モノラル音声を渡す。"""
        samples = np.asarray(samples, dtype=np.float32)
        if len(samples) == 0:
            return
        rms = float(np.sqrt(np.mean(samples * samples)))
        if rms < SILENCE_RMS:
            self._silent_samples += len(samples)
            if self._silent_samples > SILENCE_HOLD * SR:
                if not self._idle:                        # 長い無音: 状態を捨てて、以降の解析は一切しない
                    self._reset()
                    self._idle = True
                    self._silent_samples = int(SILENCE_HOLD * SR) + 1
                return
            # 短い無音（ドラムの合間など）は解析に流してタイミングを保つ
        else:
            self._silent_samples = 0
            self._idle = False
            self.audible = True

        if len(self._pending):
            samples = np.concatenate((self._pending, samples))
        usable = len(samples) // HOP * HOP
        self._pending = samples[usable:]
        if usable == 0:
            return
        flux = self._onset.process(samples[:usable])
        self._env = np.concatenate((self._env, flux))[-self._max_len:]   # 直近 WIN_MAX_SEC 秒だけ保持
        self._since_est += len(flux)
        self._lost_frames += len(flux)

        if len(self._env) >= self._min_len and self._since_est >= self._est_every:
            self._since_est = 0
            self._update(*estimate_tempo(self._env))

    # --- 平滑化 -----------------------------------------------------------
    def _match_octave(self, est):
        """現在値と 2 倍／半分の関係にある推定値は、現在値に近い側のオクターブに合わせる。"""
        if not self.bpm:
            return est
        r = math.log2(est / self.bpm)
        n = round(r)
        if n != 0 and abs(r - n) < 0.06:
            adjusted = est / (2.0 ** n)
            if BPM_LO * 0.9 <= adjusted <= BPM_HI * 1.1:
                return adjusted
        return est

    def _update(self, est, conf):
        self.raw, self.confidence = est, conf
        if est is None or conf < MIN_CONFIDENCE:
            # 自信がないときは前の値を保持してふらつきを防ぐ。ただしビートの無い音が長く続くなら破棄する
            if self._lost_frames > LOST_SECONDS * FPS:
                self.bpm = None
                self._jump.clear()
            return
        self._lost_frames = 0
        est = self._match_octave(est)
        if self.bpm is None:
            self.bpm = est                                # 最初の確かな推定はすぐ採用する
            return
        if abs(est / self.bpm - 1.0) <= SNAP:
            self.bpm += SMOOTH_ALPHA * (est - self.bpm)   # 同じテンポ: 滑らかに追従
            self._jump.clear()
            return
        self._jump.append(est)                            # 大きな変化: 同じ値が続いたら曲が変わったとみなす
        if len(self._jump) == JUMP_CONFIRM and max(self._jump) / min(self._jump) < 1 + SNAP:
            self.bpm = statistics.median(self._jump)
            self._jump.clear()


# ---------------------------------------------------------------------------
# 音声キャプチャ（PulseAudio / PipeWire）
# ---------------------------------------------------------------------------
def _pactl(*args):
    return subprocess.run(["pactl", *args], capture_output=True, text=True, check=True).stdout


def list_sources():
    return [line.split("\t")[1] for line in _pactl("list", "short", "sources").splitlines() if "\t" in line]


def find_monitor_source():
    """既定の出力デバイスのモニターソースを探す。"""
    if not (shutil.which("pactl") and shutil.which("parec")):
        raise RuntimeError("pactl/parec not found. Install libpulse (pipewire-pulse provides the server).")
    monitors = [s for s in list_sources() if s.endswith(".monitor")]
    default = _pactl("get-default-sink").strip() + ".monitor"
    if default in monitors:
        return default
    if monitors:
        return monitors[0]
    raise RuntimeError("No .monitor source found. Check `pactl list short sources`.")


class ParecCapture:
    """`parec` を子プロセスとして起動し、float32 モノラルの生データを読む。

    将来 Windows に対応するときは、同じ read() / stop() を持つ WASAPI ループバック版を作って差し替える。
    """

    def __init__(self, source):
        cmd = ["parec", f"--device={source}", "--format=float32le", f"--rate={SR}", "--channels=1",
               "--latency-msec=100", "--client-name=Beat Sync", "--stream-name=beat-detection"]
        self._proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def read(self, nbytes):
        return self._proc.stdout.read(nbytes)

    def stop(self):
        if self._proc.poll() is None:
            self._proc.terminate()
        try:
            self._proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            self._proc.wait()
        self._proc.stdout.close()


class BpmDetector:
    """キャプチャと BpmTracker をバックグラウンドスレッドで回す。.bpm はどのスレッドからでも読める。

    - parec が落ちたら自動で再接続する（短時間に失敗が続いたときだけ error を立てて諦める）
    - 「Automatic」の場合は既定の出力デバイスの変更（Bluetooth 接続など）を監視して自動で追従する
    """

    MAX_QUICK_FAILURES = 5      # この回数だけ連続して即死したら諦める
    WATCH_INTERVAL = 3.0        # 既定デバイスの変更を確認する間隔（秒）

    def __init__(self, source=None):
        self._auto = source is None
        self.source = source or find_monitor_source()
        self.tracker = BpmTracker()
        self.error = None
        self._stop = threading.Event()
        self._cap = None

    @property
    def bpm(self):
        return self.tracker.bpm

    @property
    def audible(self):
        return self.tracker.audible

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()
        if self._auto:
            threading.Thread(target=self._watch_default_sink, daemon=True).start()

    def stop(self):
        self._stop.set()
        cap = self._cap
        if cap:
            cap.stop()

    def _watch_default_sink(self):
        while not self._stop.wait(self.WATCH_INTERVAL):
            try:
                if find_monitor_source() != self.source and self._cap:
                    self._cap.stop()              # 読み取りが終わり、_run が新しいソースで再接続する
            except Exception:
                pass

    def _run(self):
        quick_failures = 0
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                if self._auto:
                    self.source = find_monitor_source()
                self._capture_loop()
            except Exception as e:
                self.error = str(e)
            if self._stop.is_set():
                return
            quick_failures = quick_failures + 1 if time.monotonic() - started < 3.0 else 0
            if quick_failures >= self.MAX_QUICK_FAILURES:
                self.error = self.error or "parec keeps stopping. Check `pactl list short sources`."
                return
            self._stop.wait(1.0)                  # 少し待ってから再接続

    def _capture_loop(self):
        cap = self._cap = ParecCapture(self.source)
        nbytes = CHUNK * 4
        try:
            while True:
                buf = cap.read(nbytes)
                if len(buf) < nbytes:
                    break
                self.error = None                 # データが流れている間はエラーなし
                self.tracker.feed(np.frombuffer(buf, dtype=np.float32))
        finally:
            cap.stop()


def main():
    ap = argparse.ArgumentParser(description="Print the BPM of whatever is playing on this machine.")
    ap.add_argument("--source", help="PulseAudio/PipeWire source name (default: auto-detect monitor)")
    ap.add_argument("--list", action="store_true", help="list audio sources and exit")
    args = ap.parse_args()

    try:
        if args.list:
            print("\n".join(list_sources()))
            return
        det = BpmDetector(args.source)
    except (RuntimeError, subprocess.CalledProcessError) as e:
        sys.exit(f"error: {e}")

    print(f"source : {det.source}\nPlay some music (Ctrl+C to quit)\n")
    det.start()
    try:
        while not det.error:
            time.sleep(1)
            t = det.tracker
            if det.bpm is None:
                print("BPM: ---   (silent or still listening)")
            elif t.raw:
                print(f"BPM: {det.bpm:6.1f}   (raw {t.raw:.1f}, confidence {t.confidence:.2f})")
            else:
                print(f"BPM: {det.bpm:6.1f}")
        print(f"error: {det.error}")
    except KeyboardInterrupt:
        pass
    finally:
        det.stop()


if __name__ == "__main__":
    main()
