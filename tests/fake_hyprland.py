"""テスト用の偽 Hyprland IPC サーバー（UNIX ソケット）。カーソル位置とウィンドウ一覧を持ち、移動コマンドに応える。"""
import json
import os
import re
import socketserver
import tempfile
import threading


class FakeHyprland:
    def __init__(self, title="beat-sync-overlay", floating=True, accept_moves=True, version="0.54.3"):
        self.cursor = (100.0, 100.0)
        self.windows = [{"address": "0xabc", "title": title, "at": [50, 60], "size": [200, 240], "floating": floating}]
        self.monitors = [{"name": "DP-1", "x": 0, "y": 0, "width": 2560, "height": 1440, "scale": 1.0,
                          "transform": 0, "reserved": [0, 30, 0, 0], "focused": True}]
        self.accept_moves = accept_moves
        self.version = version
        self.log = []
        self._dir = tempfile.mkdtemp()
        self.signature = "testsig"
        sock_dir = os.path.join(self._dir, "hypr", self.signature)
        os.makedirs(sock_dir)
        self.path = os.path.join(sock_dir, ".socket.sock")
        fake = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                cmd = self.request.recv(4096).decode()
                fake.log.append(cmd)
                self.request.sendall(fake.reply(cmd).encode())

        self._server = socketserver.ThreadingUnixStreamServer(self.path, Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def reply(self, cmd):
        if cmd == "j/cursorpos":
            return json.dumps({"x": self.cursor[0], "y": self.cursor[1]})
        if cmd == "j/clients":
            return json.dumps(self.windows)
        if cmd == "j/monitors":
            return json.dumps(self.monitors)
        if cmd == "j/version":
            return json.dumps({"version": self.version})
        if cmd.startswith("dispatch movewindowpixel exact "):
            args, _, selector = cmd[len("dispatch movewindowpixel exact "):].partition(",")
            x, y = (int(v) for v in args.split())
            window = next((w for w in self.windows if selector == f"address:{w['address']}"), None)
            if not window:
                return "Window not found"
            if not self.accept_moves:
                return "Invalid dispatcher"
            window["at"] = [x, y]
            return "ok"
        if cmd.startswith("dispatch hl.dsp.window.move({"):
            match = re.fullmatch(
                r'dispatch hl\.dsp\.window\.move\(\{ x = (-?\d+), y = (-?\d+), relative = false, window = "address:(.+)" \}\)',
                cmd)
            if not match:
                return "Invalid Lua dispatcher"
            x, y, address = match.groups()
            window = next((w for w in self.windows if w["address"] == address), None)
            if not window:
                return "Window not found"
            if not self.accept_moves:
                return "Invalid dispatcher"
            window["at"] = [int(x), int(y)]
            return "ok"
        if cmd.startswith("dispatch setfloating address:"):
            window = next((w for w in self.windows if cmd.endswith(w["address"])), None)
            if not window:
                return "Window not found"
            window["floating"] = True
            return "ok"
        if cmd.startswith("dispatch hl.dsp.window.float({"):
            address = cmd.split('window = "address:', 1)[-1].split('"', 1)[0]
            window = next((w for w in self.windows if w["address"] == address), None)
            if not window:
                return "Window not found"
            window["floating"] = True
            return "ok"
        if cmd.startswith("dispatch hl.dsp.focus({") or cmd.startswith("dispatch hl.dsp.window.alter_zorder({"):
            address = cmd.split('window = "address:', 1)[-1].split('"', 1)[0]
            return "ok" if any(w["address"] == address for w in self.windows) else "Window not found"
        return "unknown request"

    def use_environment(self):
        os.environ["HYPRLAND_INSTANCE_SIGNATURE"] = self.signature
        os.environ["XDG_RUNTIME_DIR"] = self._dir

    def close(self):
        self._server.shutdown()
        self._server.server_close()
