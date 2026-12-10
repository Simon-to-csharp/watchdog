# -*- coding: utf-8 -*-
# 管什么：托盘图标（pystray）—— 显示主窗口 / 退出；把菜单动作放进队列交给 Tk 主线程处理。
# 不管什么：不碰业务、不直接操作 Tk 控件。
"""托盘：Tk 不是线程安全的，托盘回调只往队列里塞动作。"""

from __future__ import annotations

import os
import queue
import sys
import threading

from . import logx

try:
    import pystray
    from PIL import Image
    HAS_TRAY = True
except Exception:  # noqa: BLE001 - 打包缺库时降级为「只能最小化」
    pystray = None
    Image = None
    HAS_TRAY = False


def _patch_pystray() -> None:
    """pystray 在部分 Windows 上 ChangeWindowMessageFilterEx 报 WinError 5，直接抛。
    这个调用失败只影响跨完整性级别消息，托盘本身不受影响，静默吃掉。"""
    try:
        import pystray._util.win32 as _uw
        _orig = _uw.ChangeWindowMessageFilterEx

        def _safe(hwnd, msg, action, opts=None):
            try:
                return _orig(hwnd, msg, action, opts)
            except OSError as e:  # noqa: BLE001
                logx.log("tray.patch", "ChangeWindowMessageFilterEx 被拒（已忽略）", err=str(e))
                return 0

        _uw.ChangeWindowMessageFilterEx = _safe
    except Exception as e:  # noqa: BLE001
        logx.log("tray.patch", "托盘补丁打不上（不影响其他功能）", err=str(e))


class TrayController:
    def __init__(self, app_name: str, icon_path: str, actions: "queue.Queue"):
        self.app_name = app_name
        self.icon_path = icon_path
        self.actions = actions
        self.icon = None
        self.ok = False
        self.err = ""

    def _image(self):
        try:
            img = Image.open(self.icon_path)
            img.size = (64, 64)
            img.load()
            return img
        except Exception:  # noqa: BLE001 - 没图标也要能用
            return Image.new("RGB", (64, 64), "#1e3a5f")

    def start(self) -> bool:
        if not HAS_TRAY:
            self.err = "缺少 pystray/Pillow"
            return False
        _patch_pystray()
        menu = pystray.Menu(
            pystray.MenuItem("显示主窗口", lambda: self.actions.put(("show", None)), default=True),
            pystray.MenuItem("重新连接状态", lambda: self.actions.put(("refresh", None))),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出", lambda: self.actions.put(("quit", None))),
        )
        self.icon = pystray.Icon("dsh_watchdog_v2", self._image(), self.app_name, menu)

        def _ready(icon):
            try:
                icon.visible = True
            except Exception as e:  # noqa: BLE001
                logx.log("tray.ready", "托盘可见设置失败", err=str(e))
                return
            self.ok = True
            logx.log("tray.ready", "托盘就绪，可以缩到托盘")

        def _loop():
            try:
                self.icon.run(setup=_ready)
            except Exception as e:  # noqa: BLE001
                self.err = str(e)
                self.ok = False
                logx.log("tray.run", "托盘线程异常退出", err=str(e))

        threading.Thread(target=_loop, name="tray", daemon=True).start()
        return True

    def stop(self) -> None:
        if self.icon:
            try:
                self.icon.stop()
            except Exception:  # noqa: BLE001
                pass
            self.icon = None
            self.ok = False


def default_icon_path(base_dir: str) -> str:
    """找图标：源码跑在 assets\，PyInstaller onedir 打进 _MEIPASS(_internal)\assets\。"""
    roots = [base_dir]
    meipass = getattr(sys, "_MEIPASS", "")
    if meipass and meipass not in roots:
        roots.append(meipass)
    roots.append(os.path.join(base_dir, ".."))
    for root in roots:
        for name in ("icon.ico", os.path.join("assets", "icon.ico")):
            p = os.path.normpath(os.path.join(root, name))
            if os.path.isfile(p):
                return p
    return ""
