import json
import os
import re
import shutil
import socket
import sys
from pathlib import Path

APP_NAME = "beat-sync"
APP_DISPLAY_NAME = "Beat Sync"
APP_VERSION = "0.1.0"
APP_ID = "roger05.beat-sync"      # Windows: タスクバーでのグループ化・通知に使う識別子
LEGACY_APP_NAME = "bpm-dancer"
IS_LINUX = sys.platform.startswith("linux")
IS_WINDOWS = sys.platform == "win32"


def configure_qt_platform():
    """Qt のバックエンドを決める。QApplication を作る前（PySide6 の import 前）に呼ぶこと。

    Linux ではネイティブ Wayland だと「常に最前面」と「クリック透過」が効かないため、
    グローバルな QT_QPA_PLATFORM の設定を上書きして xcb（XWayland）で動かす。
    別のバックエンドを使いたいときは環境変数 BEAT_SYNC_QPA で指定する。
    """
    if IS_LINUX:
        os.environ["QT_QPA_PLATFORM"] = os.environ.get(
            "BEAT_SYNC_QPA", os.environ.get("BPM_DANCER_QPA", "xcb"))


def is_frozen():
    """PyInstaller などで固めた実行ファイルとして動いているか。"""
    return bool(getattr(sys, "frozen", False))


def bundle_dir():
    """同梱ファイル（assets など）の場所。固めた実行ファイルでは展開先、ソースからの実行ではこのファイルのあるフォルダ。"""
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))


def set_windows_app_id():
    """Windows のタスクバーに Python ではなくこのアプリとして表示させる。他の OS では何もしない。"""
    if not IS_WINDOWS:
        return
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
    except (AttributeError, OSError):
        pass


def is_hyprland():
    return bool(os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"))


def config_dir():
    """設定ファイルの置き場所（Linux は XDG に従う）。"""
    if IS_WINDOWS:
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    elif IS_LINUX:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    else:
        base = Path.home() / "Library" / "Application Support"
    current, legacy = base / APP_NAME, base / LEGACY_APP_NAME
    return current if current.exists() or not legacy.exists() else legacy


def data_dir():
    """GIF などのユーザーデータの置き場所。パッケージ化してもインストール先に書き込まずに済む。"""
    if IS_WINDOWS:
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif IS_LINUX:
        base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    else:
        base = Path.home() / "Library" / "Application Support"
    current, legacy = base / APP_NAME, base / LEGACY_APP_NAME
    return current if current.exists() or not legacy.exists() else legacy


def default_gifs_dir(source_dir):
    """GIF フォルダの既定の場所。

    ソースから実行していて、書き込める gifs/ がソースツリーにあればそれを使う（従来どおり）。
    それ以外（固めた実行ファイル、/usr にインストールされた状態）ではユーザーデータ領域。
    インストール先は読み取り専用だったり、起動のたびに作り直されたりするため、GIF を置かない。
    """
    local = Path(source_dir) / "gifs"
    if not is_frozen() and local.is_dir() and os.access(local, os.W_OK):
        return local
    return data_dir() / "gifs"


def seed_gifs(dest):
    """dest に GIF が 1 つも無ければ、同梱の gifs/ があるときだけ中身をコピーする（初回起動用）。"""
    dest, bundled = Path(dest), bundle_dir() / "gifs"
    if dest.resolve() == bundled.resolve() or not bundled.is_dir():
        return
    if dest.is_dir() and any(p.suffix.lower() == ".gif" for p in dest.iterdir()):
        return
    dest.mkdir(parents=True, exist_ok=True)
    for gif in sorted(bundled.glob("*.gif")):
        shutil.copy2(gif, dest / gif.name)


def debug(message):
    """環境変数 BEAT_SYNC_DEBUG=1 のときだけ標準出力に出す（ドラッグが効かないときの原因調べ用）。"""
    if os.environ.get("BEAT_SYNC_DEBUG") or os.environ.get("BPM_DANCER_DEBUG"):
        print(f"[{APP_NAME}] {message}", flush=True)


_dumped = False


class HyprlandIPC:
    """Hyprland の IPC ソケットを直接たたく小さなクライアント（hyprctl を起動しないので軽い）。

    XWayland 経由のポインタ座標やウィンドウ移動要求は、Hyprland 側で無視されたり古い値になったりすることがある。
    そこでドラッグ中は、カーソル位置の取得もウィンドウの移動も Hyprland 自身に任せる。
    """
    TIMEOUT = 0.5

    def __init__(self, path):
        self.path = path
        self._lua_dispatch = None

    @staticmethod
    def create():
        """Hyprland 上で動いていればインスタンスを返す。それ以外は None。"""
        sig = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
        if not sig:
            return None
        runtime = os.environ.get("XDG_RUNTIME_DIR")
        bases = ([Path(runtime) / "hypr"] if runtime else []) + [Path("/tmp/hypr")]
        for base in bases:
            path = base / sig / ".socket.sock"
            if path.exists():
                return HyprlandIPC(str(path))
        return None

    def request(self, command):
        """コマンドを送って返事の文字列を返す。失敗したら None。"""
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(self.TIMEOUT)
                s.connect(self.path)
                s.sendall(command.encode())
                chunks = []
                while True:
                    data = s.recv(65536)
                    if not data:
                        break
                    chunks.append(data)
            return b"".join(chunks).decode(errors="replace")
        except OSError as e:
            debug(f"hyprland ipc error: {e}")
            return None

    def query(self, what):
        reply = self.request(f"j/{what}")
        try:
            return json.loads(reply) if reply else None
        except ValueError:
            return None

    def cursor_pos(self):
        """カーソルの位置 (x, y)。Hyprland のレイアウト座標。"""
        d = self.query("cursorpos")
        try:
            return float(d["x"]), float(d["y"])
        except (TypeError, KeyError, ValueError):
            return None

    def _uses_lua_dispatch(self):
        if self._lua_dispatch is None:
            version = self.query("version")
            value = version.get("version") if isinstance(version, dict) else None
            match = re.match(r"v?(\d+)\.(\d+)", value if isinstance(value, str) else "")
            self._lua_dispatch = bool(match and tuple(map(int, match.groups())) >= (0, 55))
        return self._lua_dispatch

    def _dispatch(self, legacy, lua):
        command = lua if self._uses_lua_dispatch() else legacy
        reply = self.request(command)
        return bool(reply) and reply.strip() == "ok", reply

    def window(self, title, size=None):
        """タイトルが一致するウィンドウの情報（address, at, size, floating など）。無ければ None。"""
        clients = self.query("clients") or []
        matches = [c for c in clients if c.get("title") == title or c.get("initialTitle") == title]
        if not matches and size:
            # タイトルが一致しない（空など）ときは、大きさと「それらしいクラス名」で探す
            def near(c):
                try:
                    return abs(c["size"][0] - size[0]) <= 2 and abs(c["size"][1] - size[1]) <= 2
                except (KeyError, TypeError, IndexError):
                    return False
            hints = ("beat", "python", "main.py", "overlay")
            matches = [c for c in clients if near(c) and c.get("xwayland", True)
                       and (not c.get("title") or any(h in (c.get("class") or "").lower() for h in hints))]
            if matches:
                debug(f"overlay matched by size, not title: {matches[-1].get('title')!r} class={matches[-1].get('class')!r}")
        if not matches:
            global _dumped
            if not _dumped:
                _dumped = True
                debug("Hyprland clients (title / class / size / xwayland): " + "; ".join(
                    f"{c.get('title')!r} / {c.get('class')!r} / {c.get('size')} / {c.get('xwayland')}" for c in clients))
        live = [c for c in matches if c.get("mapped", True) and not c.get("hidden", False)]
        return (live or matches or [None])[-1]       # ウィンドウが作り直された直後は古い同名のものが残ることがある

    def move_window(self, address, x, y):
        x, y = int(x), int(y)
        selector = f"address:{address}"
        ok, reply = self._dispatch(
            f"dispatch movewindowpixel exact {x} {y},{selector}",
            f"dispatch hl.dsp.window.move({{ x = {x}, y = {y}, relative = false, window = {json.dumps(selector)} }})")
        if not ok:
            debug(f"movewindowpixel failed: {reply!r}")
        return ok

    def set_floating(self, address):
        """ウィンドウを floating にする（既に floating のときは何もしない）。タイル配置のままだと動かせないため。"""
        selector = f"address:{address}"
        ok, reply = self._dispatch(
            f"dispatch setfloating {selector}",
            f"dispatch hl.dsp.window.float({{ action = \"set\", window = {json.dumps(selector)} }})")
        if not ok:
            debug(f"setfloating failed: {reply!r}")
        return ok

    def focus_window(self, address):
        """ウィンドウにフォーカスを移す。フォーカスの無い XWayland ウィンドウはクリックを受け取れないことがあるため。"""
        selector = f"address:{address}"
        ok, _ = self._dispatch(
            f"dispatch focuswindow {selector}",
            f"dispatch hl.dsp.focus({{ window = {json.dumps(selector)} }})")
        return ok

    def raise_window(self, address):
        """ウィンドウを一番手前に出す。"""
        selector = f"address:{address}"
        ok, _ = self._dispatch(
            f"dispatch alterzorder top,{selector}",
            f"dispatch hl.dsp.window.alter_zorder({{ mode = \"top\", window = {json.dumps(selector)} }})")
        return ok

    def desktop_area(self):
        """全モニターを合わせた領域 (x, y, 幅, 高さ)。論理座標。取得できなければ None。"""
        rects = []
        for m in self.query("monitors") or []:
            try:
                scale = float(m.get("scale") or 1.0)
                w, h = m["width"] / scale, m["height"] / scale
                if int(m.get("transform", 0)) % 2 == 1:
                    w, h = h, w
                rects.append((m["x"], m["y"], m["x"] + w, m["y"] + h))
            except (KeyError, TypeError, ValueError):
                continue
        if not rects:
            return None
        x0, y0 = min(r[0] for r in rects), min(r[1] for r in rects)
        x1, y1 = max(r[2] for r in rects), max(r[3] for r in rects)
        return int(x0), int(y0), int(x1 - x0), int(y1 - y0)

    def monitor_area(self, name=None, near=None):
        """モニターの使える領域 (x, y, 幅, 高さ)。論理座標で、バーなどの予約領域は除く。

        name が一致するモニターを優先し、無ければ near=(x, y) を含むモニター、それも無ければフォーカス中のモニター。
        """
        monitors = self.query("monitors") or []

        def contains(m):
            try:
                scale = float(m.get("scale") or 1.0)
                w, h = m["width"] / scale, m["height"] / scale
                if int(m.get("transform", 0)) % 2 == 1:
                    w, h = h, w
                return m["x"] <= near[0] < m["x"] + w and m["y"] <= near[1] < m["y"] + h
            except (KeyError, TypeError, ValueError):
                return False

        chosen = (next((m for m in monitors if name and m.get("name") == name), None)
                  or (next((m for m in monitors if near and contains(m)), None))
                  or next((m for m in monitors if m.get("focused")), None) or (monitors[0] if monitors else None))
        if not chosen:
            return None
        try:
            scale = float(chosen.get("scale") or 1.0)
            w, h = chosen["width"] / scale, chosen["height"] / scale
            if int(chosen.get("transform", 0)) % 2 == 1:      # 90 度回転しているモニターは縦横を入れ替える
                w, h = h, w
            left, top, right, bottom = chosen.get("reserved", [0, 0, 0, 0])
            return (int(chosen["x"] + left), int(chosen["y"] + top),
                    int(w - left - right), int(h - top - bottom))
        except (KeyError, TypeError, ValueError):
            return None


def hyprland_window_floating(title):
    """Hyprland 上で、指定タイトルのウィンドウが floating なら True、タイル配置なら False、判定できなければ None。

    ドラッグで動かせるのは floating（またはウィンドウマネージャ非管理）のウィンドウだけなので、
    動かせない理由をユーザーに伝えるために使う。
    """
    ipc = HyprlandIPC.create()
    info = ipc.window(title) if ipc else None
    return bool(info.get("floating")) if info else None
