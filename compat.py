import json
import os
import socket
import sys
from pathlib import Path

APP_NAME = "beat-sync"
APP_DISPLAY_NAME = "Beat Sync"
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
    """GIF フォルダの既定の場所。ソースツリーに gifs/ があればそれを使い（従来どおり）、無ければユーザーデータ領域。"""
    local = Path(source_dir) / "gifs"
    return local if local.is_dir() else data_dir() / "gifs"


def debug(message):
    """環境変数 BEAT_SYNC_DEBUG=1 のときだけ標準出力に出す（ドラッグが効かないときの原因調べ用）。"""
    if os.environ.get("BEAT_SYNC_DEBUG") or os.environ.get("BPM_DANCER_DEBUG"):
        print(f"[{APP_NAME}] {message}", flush=True)


class HyprlandIPC:
    """Hyprland の IPC ソケットを直接たたく小さなクライアント（hyprctl を起動しないので軽い）。

    XWayland 経由のポインタ座標やウィンドウ移動要求は、Hyprland 側で無視されたり古い値になったりすることがある。
    そこでドラッグ中は、カーソル位置の取得もウィンドウの移動も Hyprland 自身に任せる。
    """
    TIMEOUT = 0.5

    def __init__(self, path):
        self.path = path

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

    def window(self, title):
        """タイトルが一致するウィンドウの情報（address, at, size, floating など）。無ければ None。"""
        for client in self.query("clients") or []:
            if client.get("title") == title:
                return client
        return None

    def move_window(self, address, x, y):
        reply = self.request(f"dispatch movewindowpixel exact {int(x)} {int(y)},address:{address}")
        ok = bool(reply) and reply.strip() == "ok"
        if not ok:
            debug(f"movewindowpixel failed: {reply!r}")
        return ok

    def set_floating(self, address):
        """ウィンドウを floating にする（既に floating のときは何もしない）。タイル配置のままだと動かせないため。"""
        reply = self.request(f"dispatch setfloating address:{address}")
        ok = bool(reply) and reply.strip() == "ok"
        if not ok:
            debug(f"setfloating failed: {reply!r}")
        return ok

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
