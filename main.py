import argparse
import faulthandler
import copy
import json
import os
import shutil
import signal
import sys
import time
from pathlib import Path

from compat import (APP_DISPLAY_NAME, APP_NAME, APP_VERSION, IS_LINUX, config_dir, configure_qt_platform, default_gifs_dir,
                    hyprland_window_floating, seed_gifs, set_windows_app_id)

configure_qt_platform()      # PySide6 を import する前に呼ぶ必要がある

from PySide6.QtCore import QTimer
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from bpm_detector import BpmDetector
from gui import SettingsWindow, thumbnail
from overlay import WINDOW_TITLE, ClipLoader, Overlay

RATE_MIN, RATE_MAX = 0.5, 2.0
POLL_MS = 500
SAVE_DELAY_MS = 400         # 設定の保存をまとめる待ち時間（スライダー操作のたびにファイルへ書かないため）
CONFIG_FILE = config_dir() / "settings.json"

DEFAULTS = {
    "gif": None,            # 選択中の GIF のファイル名
    "custom_bpm": 120,      # 手動で指定する BPM
    "override_bpm": False,  # True のとき、検出した BPM の代わりに custom_bpm を使う
    "overlay_on": True,
    "preview": False,       # 無音のときも（1 倍速で）表示し続ける
    "opacity": 1.0,
    "height": 240,
    "pos": "bottom-right",  # 角の名前、"bounce"（DVD ロゴ風）、または "x,y"（ドラッグで決めた位置）
    "bounce_speed": 160,    # バウンスの速さ (px/秒)
    "screen": None,
    "bypass_wm": False,
    "source": None,         # None = 自動
}

TILED_HINT = ("Hyprland is tiling the overlay, so it can't be moved. Enable \"Bypass window manager\" "
              "or add the window rule from the README.")


class Settings(dict):
    def __init__(self, path=CONFIG_FILE):
        super().__init__(copy.deepcopy(DEFAULTS))
        self.path = path
        try:
            loaded = json.loads(path.read_text())
        except (OSError, ValueError):
            return
        if not isinstance(loaded, dict):
            return
        # 古い GIF ごとのテンポ設定は廃止済み。読み込み時に無視する。
        loaded.pop("gif_bpm", None)
        loaded.pop("native_bpm", None)
        for key, value in loaded.items():
            default = DEFAULTS.get(key)
            # 壊れた設定ファイルで型が合わない値が入っても落ちないようにする
            if key in DEFAULTS and (default is None or isinstance(value, type(default))
                                    or (isinstance(default, float) and isinstance(value, int))):
                self[key] = value

    def save(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self, indent=2))
            os.replace(tmp, self.path)          # 書き込み途中で落ちても設定ファイルが壊れないようにする
        except OSError as e:
            print(f"warning: could not save settings: {e}")


class Entry:
    def __init__(self, path):
        self.path = path
        self.name = path.stem


class FakeDetector:
    error = None
    source = "fake"
    audible = True

    def __init__(self, bpm):
        self.bpm = float(bpm)

    def stop(self):
        pass


class Controller:
    """状態の持ち主。GUI とトレイはここを呼び出す。"""

    def __init__(self, settings, gifs_dir, overlay, fake_bpm=None):
        self.s, self.gifs_dir, self.overlay = settings, Path(gifs_dir), overlay
        self.fake = fake_bpm is not None
        self.entries = []
        self.rescan()
        self.detector = None
        self.error = None             # 検出側のエラー（表示用）
        self.start_error = None       # 検出を開始できなかったときのエラー
        self.clip_error = None        # GIF を読み込めなかったときのエラー
        self.hint = None              # 移動モード中に出す案内（Hyprland でタイル配置のとき等）
        self.unlocked = False         # 移動モード。保存しない（起動時は常にクリック透過）
        self.bpm = None               # 検出された BPM（ステータス表示用）
        self.used_bpm = None          # 実際に再生速度の計算に使っている BPM（上書き中は custom_bpm）
        self.rate = None
        self._requested = None        # (ファイル名, 高さ) 読み込みを要求した（または表示中の）クリップ
        self._save_timer = QTimer()
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(SAVE_DELAY_MS)
        self._save_timer.timeout.connect(self.s.save)
        self._loader = ClipLoader(self._on_clip_ready)
        overlay.moved.connect(self.on_moved)
        if self.fake:
            self.detector = FakeDetector(fake_bpm)
        else:
            self._start_detector(self.s["source"])
        overlay.set_opacity(self.s["opacity"])
        overlay.set_pos(self.s["pos"])
        overlay.set_screen(self.s["screen"])
        overlay.set_bypass_wm(self.s["bypass_wm"])

    # --- GIF ライブラリ ---------------------------------------------------
    def rescan(self):
        self.gifs_dir.mkdir(parents=True, exist_ok=True)
        self.entries = [Entry(p) for p in sorted(self.gifs_dir.iterdir()) if p.suffix.lower() == ".gif"]

    def entry_by_name(self, filename):
        return next((e for e in self.entries if e.path.name == filename), None)

    def current_entry(self):
        return self.entry_by_name(self.s["gif"]) or (self.entries[0] if self.entries else None)

    def set_custom_bpm(self, value):
        self._set("custom_bpm", int(value))
        self.poll()

    def set_override(self, on):
        self._set("override_bpm", on)
        self.poll()

    def select_gif(self, entry):
        self._set("gif", entry.path.name)
        self.poll()

    def add_gif(self, src):
        src = Path(src)
        dest = self.gifs_dir / src.name
        n = 2
        while dest.exists():
            dest = self.gifs_dir / f"{src.stem}_{n}{src.suffix}"
            n += 1
        shutil.copy2(src, dest)
        self.rescan()
        return self.entry_by_name(dest.name)

    # --- 設定 -------------------------------------------------------------
    def _save_later(self):
        self._save_timer.start()      # 呼ぶたびに待ち時間がリセットされ、操作が止まってから 1 回だけ保存される

    def _set(self, key, value):
        self.s[key] = value
        self._save_later()

    def set_overlay_on(self, on):
        self._set("overlay_on", on)
        self.poll()

    def set_preview(self, on):
        self._set("preview", on)
        self.poll()

    def set_unlocked(self, on, move_anchor=None):
        """移動モードの切り替え。オンの間は無音でも表示され、ドラッグで動かせる。"""
        self.unlocked = on
        self.hint = None
        self.overlay.set_draggable(on, move_anchor)
        self.poll()
        if on:
            QTimer.singleShot(600, self._check_tiled)     # ウィンドウが表示されてから Hyprland に問い合わせる

    def _check_tiled(self):
        if self.unlocked and hyprland_window_floating(WINDOW_TITLE) is False:
            self.hint = TILED_HINT

    def on_moved(self, pos):
        self._set("pos", pos)

    def set_opacity(self, value):
        self._set("opacity", value)
        self.overlay.set_opacity(value)

    def set_bounce_speed(self, value):
        self._set("bounce_speed", int(value))
        self.overlay.set_bounce_speed(int(value))

    def set_height(self, value):
        self._set("height", value)
        self.poll()

    def set_pos(self, value):
        self._set("pos", value)
        self.overlay.set_pos(value)

    def set_screen(self, name):
        self._set("screen", name)
        self.overlay.set_screen(name)

    def set_bypass_wm(self, on):
        self._set("bypass_wm", on)
        self.overlay.set_bypass_wm(on)
        self.hint = None
        if self.unlocked:
            QTimer.singleShot(800, self._check_tiled)     # 切り替え後の状態を確認し直す

    def set_source(self, source):
        self._set("source", source)
        if not self.fake:
            self._start_detector(source)

    def _start_detector(self, source):
        if self.detector:
            self.detector.stop()
        self.detector, self.start_error = None, None
        try:
            self.detector = BpmDetector(source)
            self.detector.start()
        except Exception as e:
            self.start_error = str(e)

    # --- メインループ -----------------------------------------------------
    def _request_clip(self, entry):
        """表示したいクリップ（GIF + 高さ）が変わったときだけ、バックグラウンドで読み込みを依頼する。"""
        key = (entry.path.name, self.s["height"])
        if key != self._requested:
            self._requested = key
            self.clip_error = None
            self._loader.request(key, entry.path, self.s["height"] or None)

    def _on_clip_ready(self, key, clip, error):
        if clip is None:
            self.clip_error = f"cannot load {key[0]}: {error}"     # 同じキーは再要求しないので、読み込みを繰り返さない
            return
        self.overlay.set_clip(clip)
        self.poll()

    def poll(self):
        d = self.detector
        self.error = (d.error if d else None) or self.start_error
        self.bpm = d.bpm if d else None
        audible = bool(d.audible) if d else False
        entry = self.current_entry()
        if entry is not None:
            self._request_clip(entry)
        show = self.s["overlay_on"] or self.unlocked
        if not show or entry is None or self.clip_error or not self.overlay.has_clip():
            self.overlay.set_active(False)
            self.used_bpm = self.rate = None
            return
        forced = self.s["preview"] or self.unlocked      # 無音でも表示し続ける設定
        if self.s["override_bpm"]:
            self.used_bpm = self.s["custom_bpm"] if (audible or forced) else None
        else:
            self.used_bpm = self.bpm if (audible or forced) else None
        if self.used_bpm is not None:
            # 120 BPM is 1x; playback follows detected or overridden BPM directly.
            self.rate = min(RATE_MAX, max(RATE_MIN, self.used_bpm / 120.0))
        elif forced:
            self.rate = 1.0
        else:
            self.overlay.set_active(False)     # 無音: 非表示にしてタイマーも止める。何も処理しない
            self.rate = None
            return
        self.overlay.set_target_rate(self.rate)
        self.overlay.set_active(True)

    def status_text(self):
        if self.error or self.clip_error:
            return f"Error: {self.error or self.clip_error}"
        if not self.entries:
            return 'No GIFs yet. Click "Add GIF..."'
        if self.unlocked:
            return self.hint or "Move mode: drag the overlay with the left mouse button."
        if self.s["override_bpm"]:
            detected = f"{self.bpm:.0f}" if self.bpm else "---"
            return f"Custom {self.s['custom_bpm']} BPM (override, detected {detected})  ->  {self.rate or 0:.2f}x speed"
        if self.bpm is None:
            return "Listening... (no music detected)"
        return f"{self.bpm:.0f} BPM  ->  {self.rate or 0:.2f}x speed"

    def shutdown(self):
        if self.detector:
            self.detector.stop()
        if self._save_timer.isActive():        # 保存待ちの設定を取りこぼさない
            self._save_timer.stop()
            self.s.save()


class Stats:
    """このプロセスの CPU とメモリ使用量（parec は別プロセスなので含まない）。Linux のみ。"""

    def __init__(self):
        import resource               # Windows には無いのでここで import する
        self._resource = resource
        self._t, self._cpu = time.monotonic(), self._cpu_time()

    def _cpu_time(self):
        r = self._resource.getrusage(self._resource.RUSAGE_SELF)
        return r.ru_utime + r.ru_stime

    def report(self):
        now, cpu = time.monotonic(), self._cpu_time()
        pct = 100 * (cpu - self._cpu) / (now - self._t)
        self._t, self._cpu = now, cpu
        with open("/proc/self/statm") as f:
            rss = int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1e6
        print(f"stats: CPU {pct:4.1f}%  RSS {rss:5.1f} MB")


def make_tray(ctl, window, app):
    entry = ctl.current_entry()
    try:
        pix = thumbnail(entry.path, 64)
    except Exception:
        pix = QPixmap(64, 64)
        pix.fill(QColor(0, 0, 0, 0))
        p = QPainter(pix)
        p.setBrush(QColor("#d33"))
        p.drawEllipse(8, 8, 48, 48)
        p.end()
    tray = QSystemTrayIcon(QIcon(pix))
    tray.setToolTip(APP_DISPLAY_NAME)
    menu = QMenu()
    menu.addAction("Settings", lambda: (window.show(), window.raise_()))

    def linked(label, checkbox):
        """ウィンドウのチェックボックスと双方向に連動するチェック付きメニュー項目を作る。"""
        action = menu.addAction(label)
        action.setCheckable(True)
        action.setChecked(checkbox.isChecked())
        action.toggled.connect(checkbox.setChecked)       # 実際の設定変更はチェックボックス側が Controller に伝える
        checkbox.toggled.connect(action.setChecked)
        return action

    linked("Overlay on", window.on)
    linked("Move overlay", window.unlock)
    menu.addSeparator()
    menu.addAction("Quit", app.quit)
    tray.setContextMenu(menu)
    tray.activated.connect(lambda reason: window.show() if reason == QSystemTrayIcon.Trigger else None)
    tray.show()
    return tray, menu       # 呼び出し側が参照を保持して、GC されないようにする


def main():
    for stream in ("stdout", "stderr"):
        if getattr(sys, stream) is None:         # コンソール無しの exe では None。print や argparse が落ちないように捨て先を用意する
            setattr(sys, stream, open(os.devnull, "w"))
    try:                                         # ネイティブ層のクラッシュ（segfault）でも、どの Python 行で落ちたかを残す
        config_dir().mkdir(parents=True, exist_ok=True)
        faulthandler.enable(open(config_dir() / "crash.log", "a"))
    except OSError:
        pass
    ap = argparse.ArgumentParser(description="Dancing GIF overlay that follows the BPM of your music.")
    ap.add_argument("--gifs-dir", default=str(default_gifs_dir(Path(__file__).resolve().parent)))
    ap.add_argument("--minimized", action="store_true", help="start in the tray without the settings window")
    ap.add_argument("--fake-bpm", type=float, help="skip audio capture and pretend this BPM is playing")
    ap.add_argument("--stats", action="store_true", help="print CPU and memory use every 5 s (Linux only)")
    ap.add_argument("--version", action="version", version=f"{APP_DISPLAY_NAME} {APP_VERSION}")
    args = ap.parse_args()
    seed_gifs(args.gifs_dir)

    set_windows_app_id()
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationDisplayName(APP_DISPLAY_NAME)
    if IS_LINUX and app.platformName() != "xcb":
        print(f"warning: Qt platform is '{app.platformName()}', expected 'xcb'; "
              "always-on-top, click-through and dragging may not work")
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    signal.signal(signal.SIGINT, lambda *_: app.quit())

    settings = Settings()
    overlay = Overlay(settings["opacity"], settings["pos"], bounce_speed=settings["bounce_speed"])
    ctl = Controller(settings, args.gifs_dir, overlay, args.fake_bpm)

    tray_ok = QSystemTrayIcon.isSystemTrayAvailable()
    window = SettingsWindow(ctl, hide_on_close=tray_ok)
    keep = make_tray(ctl, window, app) if tray_ok else None
    if not tray_ok:
        print("note: no system tray found; closing the settings window will quit the program")
    if not (args.minimized and tray_ok):
        window.show()

    poll = QTimer()
    poll.timeout.connect(ctl.poll)
    poll.start(POLL_MS)                    # Python 側が Ctrl+C を受け取れるようにもなる
    ctl.poll()                             # 起動直後に GIF の読み込みを始める
    if args.stats:
        if IS_LINUX:
            stats = Stats()
            report = QTimer()
            report.timeout.connect(stats.report)
            report.start(5000)
        else:
            print("note: --stats is only supported on Linux")

    app.aboutToQuit.connect(ctl.shutdown)
    code = app.exec()
    del keep
    sys.exit(code)


if __name__ == "__main__":
    main()
