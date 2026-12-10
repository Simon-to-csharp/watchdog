# -*- coding: utf-8 -*-
# 管什么：找出本机上属于 DSH 进程的 TCP 监听端口（粘贴链接里的端口连不上时的兜底候选）。
# 不管什么：不登录、不发 RPC、不改配置、不做进程树、不并发、不碰看门狗自己的端口。
"""DSH 端口快照：tasklist 找进程 + netstat 找监听口，只用标准库（包里没有 psutil）。"""

from __future__ import annotations

import os
import subprocess

MAX_CANDIDATES = 12
_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
_HINTS = ("dsh",)
_SELF_HINTS = ("看门狗", "watchdog")
_LOOPBACK_HOSTS = ("127.0.0.1", "0.0.0.0", "[::]", "[::1]", "::", "::1")


def _run(args, timeout=6.0):
    try:
        p = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           creationflags=_NO_WINDOW, timeout=timeout)
    except Exception:
        return ""
    raw = p.stdout or b""
    if not raw:
        return ""
    for enc in ("utf-8", "gbk", "mbcs"):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("utf-8", "replace")


def dsh_pids():
    """按映像名找 DSH 进程（Electron 主/子进程都算），排除看门狗自己。"""
    text = _run(["tasklist", "/FO", "CSV", "/NH"])
    pids = []
    for line in text.splitlines():
        parts = line.split('\",\"')
        if len(parts) < 2:
            continue
        name = parts[0].strip('\"').strip().lower()
        if not name or not any(h in name for h in _HINTS):
            continue
        if any(h in name for h in _SELF_HINTS):
            continue
        pid = parts[1].strip('\"').strip()
        if pid.isdigit() and int(pid) != os.getpid():
            pids.append(int(pid))
    return pids


def listen_ports(pids):
    """这些进程在本机回环上处于 LISTENING 的端口，去重升序。"""
    if not pids:
        return []
    text = _run(["netstat", "-ano", "-p", "TCP"])
    want = set(int(p) for p in pids)
    ports = set()
    for line in text.splitlines():
        cols = line.split()
        if len(cols) < 5 or cols[0].upper() != "TCP":
            continue
        if cols[3].upper() != "LISTENING":
            continue
        pid = cols[4].strip()
        if not pid.isdigit() or int(pid) not in want:
            continue
        addr = cols[1]
        if ":" not in addr:
            continue
        host, _, port = addr.rpartition(":")
        if not port.isdigit():
            continue
        if host not in _LOOPBACK_HOSTS:
            continue
        ports.add(int(port))
    return sorted(ports)


def snapshot(exclude=()):
    """一次请求只取一次端口快照。

    返回 {"ports": [...], "reason": ok/no_process/no_port/ambiguous, "pids": [...]}。
    reason 不是 ok 时调用方应停止兜底，不做任何扩散尝试。
    """
    skip = set()
    for p in exclude or ():
        try:
            skip.add(int(p))
        except (TypeError, ValueError):
            continue
    pids = dsh_pids()
    if not pids:
        return {"ports": [], "reason": "no_process", "pids": []}
    ports = [p for p in listen_ports(pids) if p not in skip]
    if not ports:
        return {"ports": [], "reason": "no_port", "pids": pids}
    reason = "ok"
    if len(ports) > MAX_CANDIDATES:
        reason = "ambiguous"
        ports = ports[:MAX_CANDIDATES]
    return {"ports": ports, "reason": reason, "pids": pids}
