# -*- coding: utf-8 -*-
# 管什么：本次进程的 bootId/启动时刻，以及打包期生成的构建元数据（assets/buildinfo.json）。
# 不管什么：不探测 DSH、不写库、不发 HTTP；缺元数据就是 null，不猜。
"""运行期身份与构建元数据。"""

from __future__ import annotations

import json
import os
import sys
import uuid

from . import paths, store as st

_BOOT = {"bootId": "", "startedAt": 0}


def new_boot_id() -> str:
    return uuid.uuid4().hex[:12]


def current() -> dict:
    if not _BOOT["bootId"]:
        _BOOT["bootId"] = new_boot_id()
        _BOOT["startedAt"] = st.now_ms()
    return dict(_BOOT)


def boot_id() -> str:
    return current()["bootId"]


def started_at() -> int:
    return current()["startedAt"]


def is_source_run() -> bool:
    return not getattr(sys, "frozen", False)


def buildinfo_path() -> str:
    return os.path.join(paths.resource_dir(), "assets", "buildinfo.json")


def buildinfo() -> dict | None:
    """打包后返回包内资产；源码运行一律返回 None（不让旧资产冒充本次构建）。"""
    if is_source_run():
        return None
    try:
        with open(buildinfo_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def build_meta(version: str) -> dict:
    """meta 需要的构建字段：缺失用 null + sourceBuild 标志。"""
    info = buildinfo() or {}
    out = {
        "buildTimeUtc": info.get("buildTimeUtc"),
        "buildId": info.get("buildId"),
        "sourceBuild": bool(is_source_run() or not info),
        "builtVersion": info.get("version"),
    }
    if out["builtVersion"] and version and out["builtVersion"] != version:
        out["versionMismatch"] = True
    return out


def exe_entry() -> str | None:
    """本实例已知的 EXE 入口（打包后才有），供 restart 用一次。"""
    if is_source_run():
        return None
    return os.path.abspath(sys.executable)


def _source_args() -> list:
    """源码运行时重启只保留监听相关参数（避免把 GUI 开关带进无头入口）。"""
    keep, out, i = ("--port", "-p", "--db"), [], 1
    argv = sys.argv[1:]
    while i < len(argv):
        a = argv[i]
        if a in keep:
            out.append(a)
            if i + 1 < len(argv):
                out.append(argv[i + 1])
                i += 2
                continue
        i += 1
    return out


def entry_argv() -> list:
    if is_source_run():
        return [sys.executable, "-m", "src.server"] + _source_args()
    return [exe_entry()]


def restart_self(extra_args=None) -> bool:
    """按本实例已知入口重启一次（不循环）。成功返回 True。"""
    import subprocess
    argv = entry_argv() + list(extra_args or [])
    kwargs = {}
    kwargs["stdin"] = subprocess.DEVNULL
    kwargs["stdout"] = subprocess.DEVNULL
    kwargs["stderr"] = subprocess.DEVNULL
    if os.name == "nt":
        kwargs["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    try:
        subprocess.Popen(argv, close_fds=True, cwd=paths.exe_dir(), **kwargs)
    except OSError:
        return False
    return True
