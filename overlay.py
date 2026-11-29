import argparse
import math
import random
import signal
import sys
import threading
import time

from compat import HyprlandIPC, configure_qt_platform, debug

configure_qt_platform()      # PySide6 を import する前に呼ぶ必要がある

from PIL import Image, ImageSequence
from PySide6.QtCore import QObject, QPoint, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QColor, QImage, QPainter, QPen
from PySide6.QtWidgets import QApplication, QWidget

DEFAULT_BPM = 120
EASE_SECONDS = 1.5      # 再生速度をなめらかに変化させるときの時定数
MIN_DELAY_MS = 20       # これより短い間隔ではタイマーを回さない（足りない分はコマを飛ばして追いつく）
BOUNCE_SPEED = 160      # バウンスの既定の速さ (px/秒)
BOUNCE_TICK_MS = 16     # バウンスの更新間隔（約 60 fps）
BOUNCE_WAIT_MS = 100    # Hyprland がウィンドウを認識するのを待つ間隔
BOUNCE_WAIT_TRIES = 20  # 待つ回数（合計 2 秒）。それでも見つからなければ Qt の move() で動かす
BOUNCE_MAX_FAILS = 5    # IPC での移動がこの回数だけ連続で失敗したら Qt の move() に切り替える
KEEP_VISIBLE = 48       # ドラッグしても最低これだけ(px)は画面内に残す（画面外に消えて見失わないように）
PLACE_RETRY_MS = 80      # Hyprland に配置を依頼してから、実際に動いたか確かめるまでの間隔
PLACE_MAX_TRIES = 10     # 確かめ直す最大回数
PLACE_MAX_FAILS = 3      # IPC のコマンド自体がこの回数失敗したら Qt の move() に切り替える
WINDOW_TITLE = "beat-sync-overlay"    # タイリング WM のルールで特定できるよう、タイトルは固定にしておく


def parse_opacity(value):
    named = {"opaque": 1.0, "translucent": 0.6}
    if str(value).lower() in named:
        return named[str(value).lower()]
    return min(1.0, max(0.1, float(value)))


class Clip:
    def __init__(self, frames, delays):
        self.frames = frames                  # list[QImage]（描画用に拡縮済み・乗算済みアルファ）
        self.delays = delays                  # list[int] 各コマの表示時間 (ms)、GIF 本来のタイミング
        self.size = frames[0].size()
        self.total_ms = sum(delays)


def load_clip(path, height=None):
    """GIF を 1 回だけデコードして、すぐ描画できる QImage の列にする。height=None で元のサイズ。

    QPixmap と違い QImage は GUI スレッド以外でも作れるので、ワーカースレッドから呼んでよい。
    リサイズは乗算済みアルファ（RGBa）のまま行う。こうすると透明部分の色が縁ににじまず、
    縮小時はアルファも滑らかになってギザギザが目立たない。
    """
    frames, delays = [], []
    with Image.open(path) as im:
        for frame in ImageSequence.Iterator(im):
            delay = frame.info.get("duration") or 100
            img = frame.convert("RGBA").convert("RGBa")
            if height and img.height != height:
                width = max(1, round(img.width * height / img.height))
                img = img.resize((width, height), Image.Resampling.LANCZOS)
            qimg = QImage(img.tobytes(), img.width, img.height, img.width * 4,
                          QImage.Format_RGBA8888_Premultiplied)
            # ウィンドウの描画バッファと同じ形式にしておくと描画が単なるコピーで済む。
            # 形式が違うので convertToFormat は新しいメモリへコピーする（元のバイト列は不要になる）
            frames.append(qimg.convertToFormat(QImage.Format_ARGB32_Premultiplied))
            delays.append(max(delay, MIN_DELAY_MS))
    if not frames:
        raise ValueError(f"no frames in {path}")
    return Clip(frames, delays)


class ClipLoader(QObject):
    """GIF のデコードをバックグラウンドで行い、終わったらメインスレッドでコールバックを呼ぶ。

    サイズ変更や GIF の切り替えのたびに UI が固まらないようにするためのもの。
    リクエストが連続した場合は、最後のリクエストの結果だけを採用する。
    """
    _done = Signal(object, object, object)       # (key, Clip または None, エラー文字列または None)

    def __init__(self, on_ready, parent=None):
        super().__init__(parent)
        self._on_ready = on_ready                # on_ready(key, clip, error) をメインスレッドで呼ぶ
        self._latest = None
        self._done.connect(self._deliver)        # QObject のスロットへつなぐのでスレッドをまたいでも安全（キュー経由）

    def request(self, key, path, height):
        self._latest = key
        threading.Thread(target=self._work, args=(key, path, height), daemon=True).start()

    def _work(self, key, path, height):
        try:
            clip, error = load_clip(path, height), None
        except Exception as e:
            clip, error = None, str(e)
        self._done.emit(key, clip, error)

    @Slot(object, object, object)
    def _deliver(self, key, clip, error):
        if key == self._latest:                  # 古いリクエストの結果は捨てる
            self._on_ready(key, clip, error)


class Overlay(QWidget):
    moved = Signal(str)          # 位置が変わった（ドラッグなど）とき "x,y" 形式で通知する

    def __init__(self, opacity=1.0, pos="bottom-right", margin=24, screen=None, bypass_wm=False,
                 bounce_speed=BOUNCE_SPEED):
        super().__init__()
        self.setWindowTitle(WINDOW_TITLE)
        self._bypass_wm = bypass_wm
        self._drag = False        # 移動モード
        self._apply_flags()
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self._opacity = opacity     # 描画時に適用する。ウィンドウ全体の不透明度は一部のバックエンドで使えないため
        self._pos, self._margin, self._screen_name = pos, margin, screen
        self.clip = None
        self.index = 0
        self._acc = 0.0           # 現在のコマの表示開始からの経過時間（GIF 内の時間, ms）
        self.rate = 1.0           # 現在の（なめらかにした）再生速度
        self.target = 1.0         # 速度の目標値
        self.active = False
        self._last_tick = time.monotonic()
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setTimerType(Qt.CoarseTimer)
        self._timer.timeout.connect(self._tick)

        # ドラッグ
        self._grab = None         # Qt でドラッグ中、掴んだ位置とウィンドウ左上とのずれ
        self._hdrag = None        # Hyprland に任せたドラッグ中: (開始時のカーソル位置, 開始時のウィンドウ位置)
        self._ipc = HyprlandIPC.create()      # Hyprland 上でなければ None
        self._ipc_failed = False              # IPC での移動に失敗したら、以降は Qt の move() に切り替える
        self._addr = None                     # Hyprland 上でのこのウィンドウのアドレス
        self._last_ipc_move = 0.0
        self._last_hdrag_cursor = None
        self._drag_timer = QTimer(self)
        self._drag_timer.setTimerType(Qt.PreciseTimer)
        self._drag_timer.setInterval(16)
        self._drag_timer.timeout.connect(self._hypr_drag_step)
        self._ignore_moves_until = 0.0        # 自分で動かした直後の moveEvent は「ユーザーの移動」と見なさない
        self._committed = None
        self._place_gen = 0                   # 配置要求の世代番号。新しい要求が来たら古い確認処理は捨てる
        self._move_anchor = None
        self._commit_timer = QTimer(self)     # 移動が止まってから位置を確定して通知する
        self._commit_timer.setSingleShot(True)
        self._commit_timer.setInterval(250)
        self._commit_timer.timeout.connect(self._commit_position)

        # DVD ロゴ風のバウンス
        self._bounce_speed = bounce_speed
        self._bx = self._by = 0.0
        self._bvx = self._bvy = 0.0
        self._blast = 0.0
        self._area_cache = (0.0, None)
        self._bmode = "qt"            # "hypr": Hyprland の座標と IPC で動かす / "qt": Qt の座標と move() で動かす。実行中は混ぜない
        self._bw = self._bh = 0       # バウンスに使うウィンドウの大きさ（上のモードと同じ座標系）
        self._bgen = 0                # 開始待ちの世代番号。古い待機処理を無効にするため
        self._bstarting = False
        self._bfails = 0
        self._btimer = QTimer(self)
        self._btimer.setTimerType(Qt.PreciseTimer)
        self._btimer.setInterval(BOUNCE_TICK_MS)
        self._btimer.timeout.connect(self._bounce_step)

    def _apply_flags(self):
        flags = Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
        if not self._drag:
            # 通常はクリック透過で、フォーカスも受け取らない。
            # 移動モードではどちらも外す。フォーカスを受け取らない（入力不可の）ウィンドウには、
            # Hyprland がマウス操作を渡さないことがあるため
            flags |= Qt.WindowTransparentForInput | Qt.WindowDoesNotAcceptFocus
        if self._bypass_wm:
            flags |= Qt.X11BypassWindowManagerHint     # override-redirect: タイリング WM に管理されなくなる
        self.setWindowFlags(flags)

    def _reshow_after_flag_change(self):
        visible = self.isVisible()
        self._apply_flags()           # フラグを変えるとウィンドウが隠れる
        self._ignore_moves_until = time.monotonic() + 0.8
        self._addr = None             # ウィンドウが作り直されるので Hyprland 上のアドレスも変わる
        if visible:
            QTimer.singleShot(0, self.show)     # Qt がウィンドウを作り直し終えてから再表示する

    # --- 公開 API ---------------------------------------------------------
    def has_clip(self):
        return self.clip is not None

    def set_clip(self, clip):
        self.clip = clip
        self.index = 0
        self._acc = 0.0
        self.resize(clip.size)
        self._place()
        self.update()
        if self.active:
            self._schedule(reset_clock=True)

    def set_target_rate(self, rate):
        self.target = rate
        if not self.active:
            self.rate = rate      # まだ表示されていないので、なめらかにする対象がない

    def set_active(self, active):
        """active = 表示中でアニメーション中。非アクティブ = 非表示でタイマーも停止。"""
        if active and self.clip is None:
            return
        if active == self.active:
            if active and not self.isVisible():     # 自己修復: ウィンドウフラグ変更の後などに再表示する
                self.show()
            return
        self.active = active
        if active:
            self.rate = self.target
            self.show()
            self._sync_bounce()       # 表示してから開始する（Hyprland がウィンドウを認識するのを待つ必要があるため）
            self._schedule(reset_clock=True)
        else:
            self._timer.stop()
            self._stop_bounce()
            self.hide()

    def set_opacity(self, value):
        self._opacity = value
        self.update()

    def set_pos(self, pos):
        self._pos = pos
        self._ignore_moves_until = time.monotonic() + 0.8
        self._sync_bounce()
        if pos != "bounce":
            self._place()

    def set_screen(self, name):
        self._screen_name = name
        if self._pos != "bounce":
            self._place()
        elif self._btimer.isActive():
            self._bounce_start()      # 別のモニターで最初からやり直す

    def set_bounce_speed(self, speed):
        self._bounce_speed = speed
        norm = math.hypot(self._bvx, self._bvy)
        if norm > 0:                  # 向きは保ったまま速さだけ変える
            self._bvx, self._bvy = self._bvx / norm * speed, self._bvy / norm * speed

    def set_bypass_wm(self, enabled):
        if enabled == self._bypass_wm:
            return
        self._bypass_wm = enabled
        self._reshow_after_flag_change()
        if self._pos != "bounce":
            self._place()

    def set_draggable(self, on, move_anchor=None):
        """移動モード。オンの間はクリック透過とフォーカス拒否を外し、左ドラッグで動かせる（枠線で分かるようにする）。"""
        if on == self._drag:
            return
        self._drag = on
        self._move_anchor = move_anchor if on else None
        self._drag_timer.stop()
        self._grab = self._hdrag = None
        self._last_hdrag_cursor = None
        self._reshow_after_flag_change()
        self.setCursor(Qt.SizeAllCursor if on else Qt.ArrowCursor)
        self._sync_bounce()           # ドラッグ中はバウンスを止める
        self.update()
        if on and self._ipc and not self._ipc_failed:
            QTimer.singleShot(400, lambda: self._grab_focus(0))

    # --- 位置の決定・移動 -------------------------------------------------
    def _screen(self):
        for s in QApplication.screens():
            if s.name() == self._screen_name:
                return s
        return QApplication.primaryScreen()

    def _clamp(self, p):
        """全モニターを合わせた領域から完全に出てしまわないよう、位置を補正する（Qt の座標）。"""
        screens = QApplication.screens()
        if not screens:
            return p
        area = screens[0].geometry()
        for s in screens[1:]:
            area = area.united(s.geometry())
        x = min(max(p.x(), area.left() - self.width() + KEEP_VISIBLE), area.right() - KEEP_VISIBLE)
        y = min(max(p.y(), area.top() - self.height() + KEEP_VISIBLE), area.bottom() - KEEP_VISIBLE)
        return QPoint(x, y)

    def _target(self, w, h, area):
        """設定（角・中央・x,y）から、領域 area=(x, y, 幅, 高さ) の中での左上座標を求める。"""
        ax, ay, aw, ah = area
        m = self._margin
        pos = "bottom-right" if self._pos == "bounce" else self._pos     # バウンス開始前の仮の位置（画面内に出す）
        if "," in pos:                          # ドラッグで決めた絶対座標 "x,y"
            x, y = (int(v) for v in pos.split(","))
        elif pos == "center":
            x, y = ax + (aw - w) // 2, ay + (ah - h) // 2
        else:
            vert, _, horiz = pos.partition("-")
            x = ax + m if horiz == "left" else ax + aw - w - m
            y = ay + m if vert == "top" else ay + ah - h - m
        return x, y

    def _hypr_clamp(self, x, y, w, h):
        """Hyprland の座標で、全モニターの領域から出てしまわないよう補正する。"""
        area = self._ipc.desktop_area()
        if not area:
            return x, y
        ax, ay, aw, ah = area
        return (min(max(x, ax - w + KEEP_VISIBLE), ax + aw - KEEP_VISIBLE),
                min(max(y, ay - h + KEEP_VISIBLE), ay + ah - KEEP_VISIBLE))

    def _place(self):
        """設定された位置へ移動する。

        Hyprland では Qt の move() が無視されたり、Qt が「もうそこにいる」と思い込んで何もしなかったりするため、
        ドラッグやバウンスと同じく IPC で動かし、実際に動いたかを確かめて、動いていなければやり直す。
        """
        if self._grab is not None or self._hdrag is not None:
            return
        if self._move_anchor is not None:
            self._place_gen += 1
            title, geometry = self._move_anchor
            self._move_anchor = None
            self._place_over_window(self._place_gen, title, geometry, 0)
            return
        if self._pos == "bounce" and (self._btimer.isActive() or self._bstarting):
            return                              # バウンス中の位置はバウンス側が決める
        self._place_gen += 1                    # これより前の配置要求の確認処理は無効になる
        self._ignore_moves_until = time.monotonic() + 1.5
        if self._ipc and not self._ipc_failed and self.isVisible():
            self._hypr_place(self._place_gen, 0, 0, False)
        else:
            self._qt_place()                    # 非表示の間は Qt の位置だけ決めておく（表示時に showEvent が改めて配置する）

    def _place_over_window(self, gen, title, geometry, tries):
        if gen != self._place_gen or not self.isVisible():
            return
        if self._ipc and not self._ipc_failed:
            target = self._ipc.window(title)
            overlay = self._hypr_geometry()
            if target and overlay:
                address = overlay["address"]
                if overlay["floating"] is False:
                    self._ipc.set_floating(address)
                else:
                    ax, ay = target["at"]
                    aw, ah = target["size"]
                    ow, oh = overlay["size"]
                    x, y = round(ax + (aw - ow) / 2), round(ay + (ah - oh) / 2)
                    x, y = self._hypr_clamp(x, y, ow, oh)
                    if self._ipc.move_window(address, x, y):
                        self._addr = address
                        self._pos = f"{x},{y}"
                        self._ignore_moves_until = time.monotonic() + 1.0
                        debug(f"move mode: placed overlay over {title!r} at {x},{y}")
                        return
            if tries < PLACE_MAX_TRIES:
                QTimer.singleShot(
                    PLACE_RETRY_MS,
                    lambda: self._place_over_window(gen, title, geometry, tries + 1))
                return
            debug(f"could not place overlay over {title!r} with Hyprland; using Qt geometry")
        x = geometry.center().x() - self.width() // 2
        y = geometry.center().y() - self.height() // 2
        point = self._clamp(QPoint(x, y))
        self._ignore_moves_until = time.monotonic() + 1.0
        self._pos = f"{point.x()},{point.y()}"
        self.move(point)

    def _qt_place(self):
        area = self._screen().availableGeometry()
        x, y = self._target(self.width(), self.height(), (area.left(), area.top(), area.width(), area.height()))
        self._ignore_moves_until = time.monotonic() + 0.8
        self.move(self._clamp(QPoint(x, y)))    # モニターを外した後などに画面外へ行かないように

    def _hypr_place(self, gen, tries, fails, confirmed):
        if gen != self._place_gen or not self.isVisible() or self._grab is not None or self._hdrag is not None:
            return
        if self._pos == "bounce" and (self._btimer.isActive() or self._bstarting):
            return
        retry = lambda f, c: QTimer.singleShot(PLACE_RETRY_MS, lambda: self._hypr_place(gen, tries + 1, f, c))
        geo = self._hypr_geometry()
        if geo is None:                         # 表示した直後は Hyprland の一覧にまだ無いことがある
            if tries < PLACE_MAX_TRIES:
                retry(fails, False)
            else:
                debug("overlay not found in Hyprland; placing with Qt window move")
                self._qt_place()
            return
        addr, (x, y), (w, h) = geo["address"], geo["at"], geo["size"]
        self._addr = addr
        if geo["floating"] is False:            # タイル配置のままだと動かせない
            self._ipc.set_floating(addr)
            if tries < PLACE_MAX_TRIES:
                retry(fails, False)
            return
        area = self._ipc.monitor_area(self._screen_name, (x + w / 2, y + h / 2))
        if area is None:
            self._qt_place()
            return
        tx, ty = self._hypr_clamp(*self._target(w, h, area), w, h)
        self._ignore_moves_until = time.monotonic() + 1.0
        if abs(x - tx) <= 1 and abs(y - ty) <= 1:
            if confirmed:                       # 大きさが変わった直後などに備えて、1 回だけ時間を置いて再確認する
                debug(f"placed {self._pos} at {x},{y}")
                self._ignore_moves_until = time.monotonic() + 0.8
            else:
                QTimer.singleShot(250, lambda: self._hypr_place(gen, tries + 1, fails, True))
            return
        if tries >= PLACE_MAX_TRIES:
            debug(f"could not place overlay: wanted {tx},{ty}, window is at {x},{y}")
            return
        if self._ipc.move_window(addr, tx, ty):
            retry(0, False)
        elif fails + 1 >= PLACE_MAX_FAILS:
            debug("Hyprland keeps rejecting moves; placing with Qt window move")
            self._qt_place()
        else:
            retry(fails + 1, False)

    def _grab_focus(self, tries):
        """移動モードに入ったら、オーバーレイにフォーカスを渡して手前に出す。

        フォーカスの無い XWayland ウィンドウは、他のウィンドウがある状態だとクリックを受け取れないことがあるため。
        """
        if not (self._drag and self._ipc and self.isVisible()):
            return
        geo = self._hypr_geometry()
        if geo is None:
            if tries < PLACE_MAX_TRIES:
                QTimer.singleShot(PLACE_RETRY_MS, lambda: self._grab_focus(tries + 1))
            return
        self._addr = geo["address"]
        debug(f"move mode: focus {self._addr} -> {self._ipc.focus_window(self._addr)}, "
              f"raise -> {self._ipc.raise_window(self._addr)}")

    def _commit_position(self):
        """現在位置を確定して通知する（保存は Controller が行う）。"""
        geo = self._hypr_geometry() if (self._ipc and not self._ipc_failed) else None
        # Hyprland 上では Hyprland の座標を使う（Qt の座標は XWayland 越しで古かったりずれたりする）
        pos = f"{geo['at'][0]},{geo['at'][1]}" if geo else f"{self.x()},{self.y()}"
        if self._drag and pos != self._committed:
            self._committed = pos
            self._pos = pos
            self.moved.emit(pos)

    def _hypr_drag_step(self):
        if self._hdrag is None or self._ipc is None:
            return
        now = time.monotonic()
        if now - self._last_ipc_move < 0.008:
            return
        cursor = self._ipc.cursor_pos()
        if cursor is None or cursor == self._last_hdrag_cursor:
            return
        (cx0, cy0), (wx0, wy0) = self._hdrag
        x, y = round(wx0 + cursor[0] - cx0), round(wy0 + cursor[1] - cy0)
        if self._ipc.move_window(self._addr, x, y):
            self._last_ipc_move = now
            self._last_hdrag_cursor = cursor
            debug(f"hyprland drag moved to {x},{y}")
            return
        debug("hyprland drag failed, falling back to Qt move()")
        self._drag_timer.stop()
        self._ipc_failed = True
        self._hdrag = None

    # --- DVD ロゴ風バウンス -----------------------------------------------
    # Hyprland 上では、位置・大きさ・モニター領域のすべてを Hyprland の座標で扱い、IPC で動かす（"hypr" モード）。
    # それ以外、または Hyprland がウィンドウを認識しないときは、すべて Qt の座標で扱い move() で動かす（"qt" モード）。
    # 実行中に 2 つの座標系を混ぜると、ウィンドウが画面外へ飛んでしまうため、必ずどちらか一方だけを使う。
    def _bouncing(self):
        return self._pos == "bounce" and not self._drag

    def _sync_bounce(self):
        if self.active and self._bouncing():
            if not self._btimer.isActive() and not self._bstarting:
                self._bounce_start()
        else:
            self._stop_bounce()

    def _stop_bounce(self):
        self._bgen += 1               # 待機中の開始処理も無効にする
        self._bstarting = False
        self._btimer.stop()

    def _hypr_geometry(self):
        """Hyprland から見たこのウィンドウの情報。まだ認識されていなければ None。"""
        info = self._ipc.window(WINDOW_TITLE, (self.width(), self.height())) if self._ipc else None
        if not info:
            return None
        return {"address": info["address"], "at": tuple(info["at"]), "size": tuple(info["size"]),
                "floating": info.get("floating")}

    def _bounce_start(self):
        self._stop_bounce()
        self._bstarting = True
        self._bounce_wait(self._bgen, 0)

    def _bounce_wait(self, gen, tries):
        """Hyprland がウィンドウを認識するまで少し待ってから開始する（表示直後は一覧にまだ無いことがある）。"""
        if gen != self._bgen or not (self.active and self._bouncing()):
            return
        geo = self._hypr_geometry() if (self._ipc and not self._ipc_failed) else None
        if self._ipc and not self._ipc_failed and geo is None and tries < BOUNCE_WAIT_TRIES:
            QTimer.singleShot(BOUNCE_WAIT_MS, lambda: self._bounce_wait(gen, tries + 1))
            return
        self._bstarting = False
        self._bounce_launch(geo)

    def _bounce_launch(self, geo):
        if geo:
            self._bmode, self._addr = "hypr", geo["address"]
            x, y = geo["at"]
            self._bw, self._bh = geo["size"]
            if geo["floating"] is False:                 # タイル配置のままだと動かせないので floating にする
                debug("overlay is tiled; asking Hyprland to make it floating")
                self._ipc.set_floating(self._addr)
        else:
            self._bmode = "qt"
            x, y, self._bw, self._bh = self.x(), self.y(), self.width(), self.height()
            if self._ipc:
                debug("overlay not found in Hyprland; bouncing with Qt window moves")
        self._area_cache = (0.0, None)
        debug(f"bounce start: mode={self._bmode} at {x},{y} size {self._bw}x{self._bh}")
        ax, ay, aw, ah = self._bounce_area(x, y)
        self._bx = float(min(max(x, ax), ax + max(0, aw - self._bw)))
        self._by = float(min(max(y, ay), ay + max(0, ah - self._bh)))
        # 斜めの向きをランダムに決める。角度を毎回変えるので、同じ軌道を繰り返さない
        angle = math.radians(random.uniform(25, 65))
        self._bvx = math.cos(angle) * self._bounce_speed * random.choice((-1, 1))
        self._bvy = math.sin(angle) * self._bounce_speed * random.choice((-1, 1))
        self._blast = time.monotonic()
        self._bfails = 0
        self._ignore_moves_until = self._blast + 1e9       # バウンス中の移動はユーザー操作ではない
        self._bounce_move(round(self._bx), round(self._by))
        self._btimer.start()

    def _bounce_area(self, x, y):
        """バウンスさせる範囲 (x, y, 幅, 高さ)。現在のモードの座標系で返す。"""
        if self._bmode == "hypr":
            now = time.monotonic()
            if now - self._area_cache[0] > 2.0:                  # 毎フレーム問い合わせない
                near = (x + self._bw / 2, y + self._bh / 2)       # ウィンドウがあるモニターを選ぶ
                self._area_cache = (now, self._ipc.monitor_area(self._screen_name, near))
            if self._area_cache[1]:
                return self._area_cache[1]
        g = self._screen().availableGeometry()
        return g.left(), g.top(), g.width(), g.height()

    def _bounce_move(self, x, y):
        if self._bmode == "hypr":
            if self._ipc.move_window(self._addr, x, y):
                self._bfails = 0
                return
            self._bfails += 1
            geo = self._hypr_geometry()           # ウィンドウが作り直されてアドレスが変わった場合に備えて取り直す
            if geo:
                self._addr = geo["address"]
            if self._bfails >= BOUNCE_MAX_FAILS:
                debug("Hyprland keeps rejecting moves; switching to Qt window moves")
                self._btimer.stop()
                self._area_cache = (0.0, None)
                self._bounce_launch(None)         # Qt の座標系で最初からやり直す（座標は混ぜない）
            return
        self.move(QPoint(x, y))

    def _bounce_step(self):
        now = time.monotonic()
        dt = min(now - self._blast, 0.1)            # スリープ復帰などで大きく飛ばないように
        self._blast = now
        x0, y0, aw, ah = self._bounce_area(self._bx, self._by)
        x1, y1 = x0 + max(0, aw - self._bw), y0 + max(0, ah - self._bh)
        x, y = self._bx + self._bvx * dt, self._by + self._bvy * dt
        if x < x0:                                  # 壁に当たったら速度の向きを反転し、はみ出した分だけ戻す
            x, self._bvx = x0 + (x0 - x), abs(self._bvx)
        elif x > x1:
            x, self._bvx = x1 - (x - x1), -abs(self._bvx)
        if y < y0:
            y, self._bvy = y0 + (y0 - y), abs(self._bvy)
        elif y > y1:
            y, self._bvy = y1 - (y - y1), -abs(self._bvy)
        self._bx, self._by = min(max(x, x0), x1), min(max(y, y0), y1)
        self._bounce_move(round(self._bx), round(self._by))

    # --- アニメーション ---------------------------------------------------
    def _schedule(self, reset_clock=False):
        """次のコマの切り替わりまでの時間でタイマーをセットする。"""
        if reset_clock:
            self._last_tick = time.monotonic()
        remaining = self.clip.delays[self.index] - self._acc
        self._timer.start(max(MIN_DELAY_MS, int(remaining / max(self.rate, 0.05))))

    def _tick(self):
        # コマごとにタイマーを刻むのではなく、実時間 × 再生速度で GIF 内の時間を進める。
        # タイマーの誤差や最小間隔があっても平均の再生速度がずれず、速すぎるときはコマを飛ばして追いつく
        now = time.monotonic()
        dt = now - self._last_tick
        self._last_tick = now
        self.rate += (self.target - self.rate) * (1 - math.exp(-dt / EASE_SECONDS))
        self._acc = (self._acc + dt * 1000.0 * self.rate) % (self.clip.total_ms * 2)   # スリープ復帰などの長い空白対策
        delays, n, changed = self.clip.delays, len(self.clip.frames), False
        while self._acc >= delays[self.index]:
            self._acc -= delays[self.index]
            self.index = (self.index + 1) % n
            changed = True
        if changed:
            self.update()
        self._schedule()

    # --- ドラッグ移動 -----------------------------------------------------
    # Hyprland ではカーソル位置の取得もウィンドウの移動も Hyprland に任せる（IPC）。
    # それが使えなければ Qt の move() で動かす（他の環境ではこちら）。
    # どちらの場合も、外部から動かされた（Super+ドラッグなど）ときは moveEvent で位置を拾って保存する。
    def mousePressEvent(self, event):
        if not (self._drag and event.button() == Qt.LeftButton):
            event.ignore()
            return
        debug(f"press at {event.globalPosition().toPoint()}")
        event.accept()
        self._place_gen += 1                # Cancel pending placement checks so they cannot undo the drag.
        self._grab = self._hdrag = None
        self._last_hdrag_cursor = None
        self._grab = event.globalPosition().toPoint() - self.pos()
        if self._ipc and not self._ipc_failed:
            info, cursor = self._ipc.window(WINDOW_TITLE, (self.width(), self.height())), self._ipc.cursor_pos()
            if info and cursor:
                self._addr = info["address"]
                self._hdrag = (cursor, tuple(info["at"]))
                self._last_hdrag_cursor = cursor
                self._last_ipc_move = 0.0
                self._drag_timer.start()
                debug(f"hyprland drag: window {self._addr} at {info['at']} floating={info.get('floating')}")
                return

    def mouseMoveEvent(self, event):
        if self._hdrag is not None:
            self._hypr_drag_step()
        if self._hdrag is None and self._grab is not None:
            self.move(self._clamp(event.globalPosition().toPoint() - self._grab))

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and (self._grab is not None or self._hdrag is not None):
            self._drag_timer.stop()
            self._grab = self._hdrag = None
            self._last_hdrag_cursor = None
            self._commit_timer.start()       # 少し待つ。コンポジタ側の移動が反映されてから位置を読むため

    def moveEvent(self, event):
        super().moveEvent(event)
        # 自分以外が動かした（Super+ドラッグなど）場合も、止まってから位置を確定して保存する
        if (self._drag and self._grab is None and self._hdrag is None
                and time.monotonic() > self._ignore_moves_until):
            debug(f"window moved externally to {self.x()},{self.y()}")
            self._commit_timer.start()

    def showEvent(self, event):
        super().showEvent(event)
        # 非表示の間や、ウィンドウが作り直された後（移動モードの切り替えなど）に決めた位置は信用できないので、表示のたびに配置し直す
        QTimer.singleShot(0, self._place)

    def enterEvent(self, event):
        debug("pointer entered overlay")
        super().enterEvent(event)

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setCompositionMode(QPainter.CompositionMode_Source)
        p.fillRect(self.rect(), Qt.transparent)
        if self.clip:
            p.setOpacity(self._opacity)
            p.drawImage(0, 0, self.clip.frames[self.index])
        if self._drag:      # 移動モード: 透明な部分も含めて掴める範囲が分かるように薄い色と破線の枠を重ねる
            p.setCompositionMode(QPainter.CompositionMode_SourceOver)
            p.setOpacity(1.0)
            p.fillRect(self.rect(), QColor(80, 160, 255, 40))
            pen = QPen(QColor(80, 160, 255, 230), 2, Qt.DashLine)
            p.setPen(pen)
            p.drawRect(self.rect().adjusted(1, 1, -2, -2))


def main():
    ap = argparse.ArgumentParser(description="Show a GIF overlay at a fixed playback rate (for testing).")
    ap.add_argument("gif")
    ap.add_argument("--rate", type=float, default=1.0, help="playback rate, 1.0 = native speed")
    ap.add_argument("--height", type=int, default=240, help="scale to this height in px (0 = native)")
    ap.add_argument("--opacity", default="opaque", help="opaque, translucent, or a number 0.1-1.0")
    ap.add_argument("--pos", default="bottom-right",
                    help="top-left, top-right, bottom-left, bottom-right, center, bounce, or x,y")
    ap.add_argument("--drag", action="store_true", help="start in move mode (drag with the left mouse button)")
    args = ap.parse_args()

    app = QApplication(sys.argv)
    signal.signal(signal.SIGINT, lambda *_: app.quit())
    heartbeat = QTimer()                      # Python 側が Ctrl+C を受け取れるように定期的に起こす
    heartbeat.start(500)
    heartbeat.timeout.connect(lambda: None)

    overlay = Overlay(parse_opacity(args.opacity), args.pos)
    overlay.moved.connect(lambda pos: print(f"moved to {pos}"))
    overlay.set_clip(load_clip(args.gif, args.height or None))
    overlay.set_target_rate(args.rate)
    overlay.set_active(True)
    if args.drag:
        overlay.set_draggable(True)
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
