"""Hyprland IPC クライアントのテスト（偽サーバーを使うので Hyprland は不要）。"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from compat import HyprlandIPC, hyprland_window_floating    # noqa: E402
from fake_hyprland import FakeHyprland                      # noqa: E402

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Hyprland only exists on Linux")


def test_queries_and_move():
    hypr = FakeHyprland()
    hypr.use_environment()
    ipc = HyprlandIPC.create()
    assert ipc is not None
    assert ipc.cursor_pos() == (100.0, 100.0)
    info = ipc.window("beat-sync-overlay")
    assert info["address"] == "0xabc" and info["at"] == [50, 60]
    assert ipc.window("nope") is None
    assert ipc.move_window("0xabc", 300, 400) and hypr.windows[0]["at"] == [300, 400]
    assert not ipc.move_window("0xdead", 1, 1)               # 存在しないウィンドウ
    hypr.close()


def test_lua_dispatch_on_hyprland_055():
    hypr = FakeHyprland(version="0.55.0", floating=False)
    hypr.use_environment()
    ipc = HyprlandIPC.create()
    assert ipc is not None
    assert ipc.move_window("0xabc", 300, 400)
    assert hypr.windows[0]["at"] == [300, 400]
    assert hypr.log[-1] == (
        'dispatch hl.dsp.window.move({ x = 300, y = 400, relative = false, window = "address:0xabc" })')
    assert ipc.set_floating("0xabc") and hypr.windows[0]["floating"] is True
    assert ipc.focus_window("0xabc")
    assert ipc.raise_window("0xabc")
    assert not ipc.move_window("0xdead", 1, 1)
    hypr.close()


def test_monitor_area_uses_logical_size_and_reserved_space():
    hypr = FakeHyprland()
    hypr.monitors[0].update(scale=2.0)
    hypr.use_environment()
    ipc = HyprlandIPC.create()
    assert ipc.monitor_area("DP-1") == (0, 30, 1280, 690)     # 2560x1440 / 2、上のバー 30px を除く
    assert ipc.monitor_area("unknown") == (0, 30, 1280, 690)  # 名前が無ければフォーカス中のモニター
    hypr.close()


def test_monitor_chosen_by_window_position_and_set_floating():
    hypr = FakeHyprland(floating=False)
    hypr.monitors.append({"name": "DP-2", "x": 2560, "y": 0, "width": 1920, "height": 1080, "scale": 1.0,
                          "transform": 0, "reserved": [0, 0, 0, 0], "focused": False})
    hypr.use_environment()
    ipc = HyprlandIPC.create()
    assert ipc.monitor_area(None, near=(3000, 500)) == (2560, 0, 1920, 1080)     # ウィンドウがある側のモニター
    assert ipc.monitor_area("DP-1", near=(3000, 500)) == (0, 30, 2560, 1410)     # 名前の指定が優先
    assert ipc.monitor_area(None) == (0, 30, 2560, 1410)                         # 何も無ければフォーカス中
    assert ipc.set_floating("0xabc") and hypr.windows[0]["floating"] is True
    assert not ipc.set_floating("0xdead")
    hypr.close()


def test_floating_detection_and_unavailable():
    hypr = FakeHyprland(floating=False)
    hypr.use_environment()
    assert hyprland_window_floating("beat-sync-overlay") is False
    hypr.windows[0]["floating"] = True
    assert hyprland_window_floating("beat-sync-overlay") is True
    hypr.close()
    os.environ.pop("HYPRLAND_INSTANCE_SIGNATURE")
    assert HyprlandIPC.create() is None and hyprland_window_floating("x") is None


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"ok  {name}")
