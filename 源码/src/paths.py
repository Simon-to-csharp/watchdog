# -*- coding: utf-8 -*-
# 管什么：定位程序资源目录、用户数据目录（%LOCALAPPDATA%\DSHWatchdog 或便携 data\）、日志与数据库路径、
#         DSH home 与 desktop-preferences 端口读取。
# 不管什么：不建表、不写日志内容、不发起任何 RPC。
"""路径与运行环境定位。所有路径都按当前用户推导，禁止写死盘符或用户名（D8）。"""

from __future__ import annotations

import json
import os
import sys

APP_DIR_NAME = "DSHWatchdog"
PORTABLE_MARK = "portable.txt"


def exe_dir() -> str:
    """程序本体所在目录（exe 或本文件的上两级）。只读也不影响运行。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def resource_dir() -> str:
    """只读资源目录：打包后是 PyInstaller 的解包根（onedir 即 _internal），源码运行是程序目录。

    assets 目录在 onedir 包里落在 _internal/assets 下，所以读资产不能直接用 exe_dir()。
    """
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return os.path.abspath(meipass)
    return exe_dir()


def is_portable() -> bool:
    return os.path.isfile(os.path.join(exe_dir(), PORTABLE_MARK))


def data_dir() -> str:
    """配置 / SQLite / 日志的根目录。便携模式用 exe 同级 data\\。

    环境变量 DSH_WATCHDOG_DATA 可整体改掉（只给自测用，正式运行不会设置）。
    """
    override = os.environ.get("DSH_WATCHDOG_DATA")
    if override:
        return os.path.abspath(override)
    if is_portable():
        return os.path.join(exe_dir(), "data")
    local = os.environ.get("LOCALAPPDATA") or os.path.join(
        os.environ.get("USERPROFILE", os.path.expanduser("~")), "AppData", "Local")
    return os.path.join(local, APP_DIR_NAME)


def ensure_data_dirs() -> str:
    root = data_dir()
    for sub in ("", "logs"):
        p = os.path.join(root, sub) if sub else root
        os.makedirs(p, exist_ok=True)
    return root


def db_path() -> str:
    return os.path.join(data_dir(), "watchdog.db")


def logs_dir() -> str:
    return os.path.join(data_dir(), "logs")


def runtime_json_path() -> str:
    return os.path.join(data_dir(), "runtime.json")


def dsh_home() -> str:
    """DSH 的 home：优先 desktop-next-location.json 的 home，否则 %USERPROFILE%\\.dsh。"""
    loc = os.path.join(os.environ.get("APPDATA", ""), "DSH NEXT", "home",
                       "desktop-next-location.json")
    try:
        with open(loc, "r", encoding="utf-8") as f:
            home = (json.load(f) or {}).get("home")
    except (OSError, ValueError):
        home = None
    if home and os.path.isdir(home):
        return home
    return os.path.join(os.environ.get("USERPROFILE", os.path.expanduser("~")), ".dsh")


def dsh_prefs() -> dict:
    p = os.path.join(dsh_home(), "desktop-preferences.json")
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def dsh_port() -> int | None:
    """DSH 首选项里的固定端口；0 / 缺失返回 None（表示端口由 DSH 随机分配）。"""
    port = dsh_prefs().get("port")
    if isinstance(port, int) and 0 < port < 65536:
        return port
    return None


def workspace_json_path() -> str:
    return os.path.join(dsh_home(), "storages", "workspace.json")
