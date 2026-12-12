# -*- coding: utf-8 -*-
"""2.1.19 单测：update_install.py 启动档位改造（A 项）。

只做纯逻辑断言 + 打桩 Popen / verify_updater / watch 线程，
沙箱内绝不真起 powershell、绝不真跑 subprocess。
运行：python tests/v219_spawn_attempts.py（在 源码\\ 目录下）
"""
from __future__ import annotations

import os
import sys

RESULTS: list[tuple[str, bool]] = []


def check(name: str, cond: bool, extra: str = "") -> None:
    RESULTS.append((name, bool(cond)))
    print(("  PASS " if cond else "  FAIL ") + name + (("   " + extra) if extra else ""))


SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SRC)

from src import update_install as ui  # noqa: E402

# ---------------------------------------------------------------- 打桩准备
calls: list[dict] = []


class FakeProc:
    def __init__(self, argv, **kw):
        calls.append({"argv": argv, "kw": kw})
        self.pid = 424242
        self.args = argv

    def wait(self, timeout=None):
        return 0  # 立即"退出"，rc=0


def _fake_zip_path() -> str:
    """给 install() 一个存在的假 zip 路径（打桩后不会真读包内容，只 isfile 判断）。"""
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_v219_fake.zip")
    if not os.path.isfile(p):
        with open(p, "wb") as f:
            f.write(b"PK\x05\x06")  # 最小 zip 尾签名，仅占位
    return p


# 打桩备份（finally 里恢复，任何路径都不污染后续会话）
_real_popen = ui.subprocess.Popen
_real_thread = ui.threading.Thread
_real_logx = ui.logx.log
_real_verify = ui.verify_updater


class FakeThread:
    def __init__(self, *a, **kw):
        self.daemon = True
        self._target = kw.get("target")
        self._kwargs = kw.get("kwargs") or {}

    def start(self):
        # 同步执行 watch 逻辑（FakeProc.wait 立即返回 rc=0），
        # 这样 install() 返回后 _state 已是终态，可断言 done/failed。
        if self._target is not None:
            self._target(**self._kwargs)


def patch_env(popen_impl) -> None:
    # install() 里写的是 subprocess.Popen(...) —— 通过 subprocess 模块全局属性查找
    # （update_install 用 `import subprocess`，不是 `from subprocess import Popen`），
    # 所以打桩必须替换 subprocess 模块属性，改 ui 命名空间无效。
    import subprocess as _sp
    _sp.Popen = popen_impl
    ui.threading.Thread = FakeThread
    ui.logx.log = lambda *a, **kw: None
    ui.verify_updater = lambda: {"ok": True, "path": "fake", "sha256": "0" * 64, "reason": ""}


def reset_state() -> None:
    ui._state.update({"state": "idle", "version": "", "path": "", "startedAt": None,
                      "finishedAt": None, "rc": None, "message": "", "spawn": ""})
    ui._proc = None
    calls.clear()


try:
    # ---- 1. SPAWN_ATTEMPTS 顺序：no_window → plain → detached → breakaway ----
    modes = [m for m, _ in ui.SPAWN_ATTEMPTS]
    check("T1 顺序 no_window→plain→detached→breakaway",
          modes == ["no_window", "plain", "detached", "breakaway"], str(modes))
    check("T2 共 4 档", len(ui.SPAWN_ATTEMPTS) == 4, str(len(ui.SPAWN_ATTEMPTS)))

    # ---- 2. 常量值 ----
    check("T3 CREATE_NO_WINDOW == 0x08000000",
          ui.CREATE_NO_WINDOW == 0x08000000, hex(ui.CREATE_NO_WINDOW))
    check("T4 detached != CREATE_NO_WINDOW",
          ui.DETACHED_PROCESS != ui.CREATE_NO_WINDOW,
          "%s vs %s" % (hex(ui.DETACHED_PROCESS), hex(ui.CREATE_NO_WINDOW)))
    check("T5 DETACHED_PROCESS == 0x8", ui.DETACHED_PROCESS == 0x00000008)
    check("T6 breakaway 档 flags 含 BREAKAWAY|DETACHED",
          ui.SPAWN_ATTEMPTS[3][1] == (ui.CREATE_BREAKAWAY_FROM_JOB | ui.DETACHED_PROCESS),
          hex(ui.SPAWN_ATTEMPTS[3][1]))
    check("T7 plain 档 flags == 0", ui.SPAWN_ATTEMPTS[1][1] == 0)

    # ---- 3. install() 打桩验证 ----
    zip_path = _fake_zip_path()

    # 3a. 首选档成功：只应调用 1 次 Popen，flags == CREATE_NO_WINDOW
    patch_env(lambda argv, **kw: FakeProc(argv, **kw))
    reset_state()
    ui.install(zip_path, "9.9.9")
    check("T8 首选档成功时 Popen 只调 1 次", len(calls) == 1, str(len(calls)))
    check("T9 记录 spawn=no_window", ui._state.get("spawn") == "no_window",
          repr(ui._state.get("spawn")))
    flags_used = calls[0]["kw"].get("creationflags") if calls else None
    check("T10 首选档 flags == CREATE_NO_WINDOW",
          flags_used == ui.CREATE_NO_WINDOW,
          hex(flags_used) if flags_used is not None else "absent")
    check("T11 state=done（rc=0）", ui._state.get("state") == "done",
          repr(ui._state.get("state")))

    # 3b. 首选档 PermissionError → 降级 plain（第 2 次），尝试 2 次后停
    def popen_fail_first(argv, **kw):
        if kw.get("creationflags") == ui.CREATE_NO_WINDOW:
            # 失败的调用也要记数（FakeProc.__init__ 只在成功时记录）
            calls.append({"argv": argv, "kw": kw, "failed": True})
            raise PermissionError(5, "拒绝访问")
        return FakeProc(argv, **kw)

    patch_env(popen_fail_first)
    reset_state()
    ui.install(zip_path, "9.9.9")
    check("T12 no_window 失败后降级：Popen 尝试 2 次（no_window+plain）",
          len(calls) == 2, str(len(calls)))
    check("T13 降级后 spawn=plain", ui._state.get("spawn") == "plain",
          repr(ui._state.get("spawn")))
    check("T14 降级第二次调用未带 creationflags（plain）",
          "creationflags" not in calls[1]["kw"], str(list(calls[1]["kw"].keys())))
    check("T14b 降级场景 rc=0 也判 done", ui._state.get("state") == "done",
          repr(ui._state.get("state")))

    # 3c. 四档全失败：调用 4 次、抛 AppError、state=failed
    def popen_always_fail(argv, **kw):
        calls.append({"argv": argv, "kw": kw, "failed": True})
        raise PermissionError(5, "拒绝访问")

    patch_env(popen_always_fail)
    reset_state()
    raised = False
    try:
        ui.install(zip_path, "9.9.9")
    except Exception:
        raised = True
    check("T15 全档失败：Popen 尝试 4 次", len(calls) == 4, str(len(calls)))
    check("T16 全档失败抛异常", raised)
    check("T17 全档失败 state=failed", ui._state.get("state") == "failed",
          repr(ui._state.get("state")))

    # ---- 4. 防回归标记 ----
    check("T18 spawn 值域含 no_window", "no_window" in modes)
finally:
    import subprocess as _sp
    _sp.Popen = _real_popen
    ui.threading.Thread = _real_thread
    ui.logx.log = _real_logx
    ui.verify_updater = _real_verify
    ui._state.update({"state": "idle", "spawn": ""})
    ui._proc = None

print()
failed = [n for n, ok in RESULTS if not ok]
print("==== 单测结果：%d 过 / %d 败 ====" % (len(RESULTS) - len(failed), len(failed)))
if failed:
    print("失败项：" + ", ".join(failed))
    sys.exit(1)
sys.exit(0)
