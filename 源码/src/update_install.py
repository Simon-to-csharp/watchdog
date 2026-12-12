# -*- coding: utf-8 -*-
# 管什么：把"已下载并校验通过的包"交给**当前已安装且摘要已登记**的 升级看门狗.ps1 执行，
#         并记录这次安装的状态供界面轮询。
# 不管什么：**绝不执行下载包里的 ps1/bat**、不自己解压覆盖、不重启 DSH、不做远程 HTTP 入口。
"""安装入口（方案 §4「只复用现有安装器」）。

信任模型：
- 只认「本机安装目录里那份、且摘要与登记值一致」的升级脚本；
- 下载包里的 升级看门狗.ps1 只作为**未来版本**的可信基线，本次不执行；
- 参数用 argv 列表传递（不拼 shell 字符串）；
- 升级器作为独立进程存活，本进程只记录状态。
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import threading
import time

from . import errors, logx, paths

# 已登记的可信脚本摘要（发布时由构建流程写入 assets/trusted_updater.json）。
# 缺文件或摘要不匹配一律拒绝安装——这比"猜一个能跑就行"重要。
TRUST_FILE = "trusted_updater.json"

# 2.1.19：启动档位改为四档，CREATE_NO_WINDOW 首选
# （依据：调查-启动档位与停机超时-20261212.md、调查-Job与breakaway-20261212.md，全部实测）。
#
# 实测事实（修正 2.1.14/2.1.16 时期的旧设计说明）：
# - detached（DETACHED_PROCESS，零 console）不是"跳出控制台但仍留 Job"的可用档：
#   powershell.exe 在零 console 下启动即静默退出——0.1 秒内 rc=0、零输出，任何参数
#   （-File/-Command/-Help）、任何父进程（含 pythonw）都一样。是 powershell 特有的
#   "确定性不执行"，不是时有时无的环境问题。
# - CREATE_NO_WINDOW（0x08000000）分配隐藏 console，powershell 正常执行
#   （探针 rc=7、marker 落盘），且不继承父进程可见控制台 → 首选。
# - plain（无 flags）也能执行，但会弹黑框 → 第二档。
# - breakaway（CREATE_BREAKAWAY_FROM_JOB|DETACHED_PROCESS）在启动者所在 Job 不给
#   BREAKAWAY_OK(0x800)/SILENT_BREAKAWAY_OK(0x1000) 位时 CreateProcess 必然
#   ERROR_ACCESS_DENIED（PermissionError，2.1.12 与 2.1.19 两轮实测一致）→ 垫底保留
#   （结构与诊断字段不删），不指望它成。
# 实际用了哪一档写进 /v2/update/status 的 message（spawn=no_window|plain|detached|breakaway），便于排错。
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
DETACHED_PROCESS = 0x00000008
CREATE_NO_WINDOW = 0x08000000

SPAWN_ATTEMPTS = (
    ("no_window", CREATE_NO_WINDOW),
    ("plain", 0),
    ("detached", DETACHED_PROCESS),
    ("breakaway", CREATE_BREAKAWAY_FROM_JOB | DETACHED_PROCESS),
)


_state = {"state": "idle", "version": "", "path": "", "startedAt": None,
          "finishedAt": None, "rc": None, "message": "",
          # 2.1.14：实际用了哪一档启动（no_window|plain|detached|breakaway），排错用
          "spawn": ""}
_guard = threading.Lock()
_proc: subprocess.Popen | None = None


def _trust_path() -> str:
    return os.path.join(paths.resource_dir(), "assets", TRUST_FILE)


def load_trust() -> dict:
    """读登记表。2.1.6 / B：允许缺 version、generatedAt 等附加字段，只看 sha256。

    老包（2.1.5 及以前）的登记里只有 sha256/batSha256/note/source，没有版本与时间。
    为了不因"少一个字段"就把能装的包判成不可信，这里只要求 sha256 存在且是 64 位小写十六进制。
    """
    import json
    import re
    path = _trust_path()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        return {}
    if not isinstance(doc, dict):
        return {}
    sha = str(doc.get("sha256") or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", sha):
        return {}
    out = dict(doc)
    out["sha256"] = sha
    # 兼容：这些字段可有可无，缺了补空串，不参与判定
    out.setdefault("version", "")
    out.setdefault("generatedAt", "")
    return out


def updater_path() -> str:
    """当前安装目录里的升级脚本（与 exe 同级）。"""
    return os.path.join(paths.exe_dir(), "升级看门狗.ps1")


def verify_updater() -> dict:
    """核对本机升级脚本是否就是登记过的那份。返回 {ok, path, sha256, reason}。"""
    path = updater_path()
    if not os.path.isfile(path):
        return {"ok": False, "path": path, "sha256": "", "reason": "updater_missing"}
    h = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
    except OSError as exc:
        return {"ok": False, "path": path, "sha256": "", "reason": "updater_unreadable:%s" % type(exc).__name__}
    digest = h.hexdigest()
    trust = load_trust()
    expect = (trust.get("sha256") or "").strip().lower()
    if not expect:
        # 没有登记表：拒绝安装，但把实际摘要给出来，方便发布流程补登记
        return {"ok": False, "path": path, "sha256": digest, "reason": "trust_not_registered"}
    if digest != expect:
        return {"ok": False, "path": path, "sha256": digest, "reason": "updater_digest_mismatch"}
    return {"ok": True, "path": path, "sha256": digest, "reason": ""}


def status() -> dict:
    with _guard:
        return dict(_state)


def install(zip_path: str, version: str) -> dict:
    """启动升级脚本。zip_path 必须是已下载并校验过的缓存文件。"""
    global _proc
    with _guard:
        if _state["state"] == "installing":
            return dict(_state)
    if not os.path.isfile(zip_path):
        raise errors.AppError(400, errors.INVALID_REQUEST, "待安装的包不存在（请先下载并校验）")
    check = verify_updater()
    if not check["ok"]:
        raise errors.AppError(503, errors.CAPABILITY_UNAVAILABLE,
                              "本机升级脚本不可信，已拒绝安装（%s）" % check["reason"],
                              {"reason": check["reason"],
                               "updaterSha256": check["sha256"],
                               "nextAction": "run_upgrade_script_manually"})
    # 参数用列表传递，不拼 shell；不执行下载包里的任何脚本
    argv = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
            "-File", check["path"], "-Zip", zip_path]
    with _guard:
        _state.update({"state": "installing", "version": version, "path": zip_path,
                       "startedAt": int(time.time() * 1000), "finishedAt": None,
                       "rc": None, "message": ""})
    logx.log("update.install", "启动升级脚本", version=version, zip=zip_path)
    # 2.1.16：PowerShell 的输出落盘，别再用 DEVNULL 吞掉——上次 detached 档
    # "Popen 成功但脚本一行没跑"，因为 stderr 被丢了，现场零痕迹。
    log_dir = os.path.join(paths.data_dir(), "updates")
    try:
        os.makedirs(log_dir, exist_ok=True)
    except OSError:
        log_dir = paths.data_dir()
    install_log = os.path.join(log_dir, "install-%s.log" % time.strftime("%Y%m%d-%H%M%S"))
    try:
        out_fh = open(install_log, "ab", buffering=0)
    except OSError:
        out_fh = None
    # 2.1.19：no_window 首选（见 SPAWN_ATTEMPTS 注释）。
    _proc = None
    spawn_used = ""
    spawn_errors = []
    for mode, flags in SPAWN_ATTEMPTS:
        kwargs = {"cwd": paths.exe_dir(),
                  "stdout": out_fh if out_fh is not None else subprocess.DEVNULL,
                  "stderr": (subprocess.STDOUT if out_fh is not None
                             else subprocess.DEVNULL),
                  "close_fds": True}
        if flags:
            kwargs["creationflags"] = flags
        try:
            _proc = subprocess.Popen(argv, **kwargs)
            spawn_used = mode
            break
        except OSError as exc:
            # PermissionError（breakaway 被 Job 拒绝）、以及其它 OSError 都往下试
            spawn_errors.append("%s:%s" % (mode, type(exc).__name__))
            logx.log("update.install", "启动档位失败，降级重试",
                     mode=mode, reason=type(exc).__name__)
    if _proc is None:
        # 2.1.18：全档失败也要关掉父进程侧日志句柄，不留泄漏
        if out_fh is not None:
            try:
                out_fh.close()
            except OSError:
                pass
        with _guard:
            _state.update({"state": "failed", "finishedAt": int(time.time() * 1000),
                           "spawn": "",
                           "message": "启动失败：全部档位均失败（%s）" % ", ".join(spawn_errors)})
        raise errors.AppError(503, errors.CAPABILITY_UNAVAILABLE,
                              "无法启动升级脚本（四档均失败）",
                              {"reason": "spawn_all_failed",
                               "attempts": spawn_errors,
                               "nextAction": "run_upgrade_script_manually"})

    # 2.1.18（审查-2.1.16手写改动.md 中1）：Popen 成功后父进程立即关闭日志句柄。
    # 子进程在 CreateProcess 时已继承自己的句柄副本，父进程继续持有只会：
    #   a) 每次 install 泄漏一个 fd；b) Windows 上写句柄未关闭会阻止日志文件被改名/删除。
    try:
        out_fh.close()
    except OSError:
        pass

    with _guard:
        _state.update({"spawn": spawn_used,
                       "message": "spawn=%s log=%s" % (spawn_used, install_log)})
    logx.log("update.install", "升级脚本已启动", spawn=spawn_used, pid=_proc.pid)

    def _watch():
        # 2.1.20（实测-2.1.20-20261212.md A 项）：两阶段等待。
        #   阶段 1（开工判定，30 秒上限）：等「进程退出（拿到 rc）」或「日志出现增长」之一。
        #     日志增长只说明脚本已开工，不能当退出；30 秒仍无动静才判 spawn_failed
        #     （Popen 成功但 PowerShell 一行都没执行，典型是 detached 档没控制台直接退）。
        #   阶段 2（等真实退出）：确认开工后单独等 _proc.wait(timeout=0.5)，拿到真实 rc
        #     才进终态判定。期间 state 保持 installing，不持 _guard 锁等待。
        #   兜底：开工后 30 分钟仍未退出判 failed，防止脚本挂死永远 installing；
        #     rc 仍是 None，文案只用 %s，绝不触发 "%d format" TypeError（2.1.19 真实崩过）。
        poll_end = time.time() + 30
        started_size = 0
        try:
            started_size = os.path.getsize(install_log) if os.path.isfile(install_log) else 0
        except OSError:
            pass
        rc = None
        started = False
        while True:
            # 阶段 1：退出码先查（poll 等 0.5s，拿到就跳出）
            try:
                rc = _proc.wait(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                pass
            # 日志有没有动静（脚本第一条语句就是写日志）
            try:
                size = os.path.getsize(install_log) if os.path.isfile(install_log) else 0
            except OSError:
                size = 0
            if size > started_size:
                started = True               # 有日志 → 脚本确实开工了，但还没退出
                break
            if time.time() > poll_end:
                # 30 秒无日志无退出：判 spawn_failed
                with _guard:
                    _state.update({"state": "failed",
                                   "finishedAt": int(time.time() * 1000),
                                   "spawn": spawn_used,
                                   "rc": None,
                                   "message": ("spawn=%s spawn_failed：脚本 30 秒内无任何输出且未退出，"
                                               "可能没跑起来。安装日志：%s"
                                               % (spawn_used, install_log))})
                logx.log("update.install", "spawn_failed：30秒无日志无退出",
                         spawn=spawn_used, log=install_log)
                return
        if started:
            # 阶段 2：开工确认，只等真实退出。state 保持 installing，不持锁等待。
            hard_end = time.time() + 30 * 60
            rc = None
            while True:
                try:
                    rc = _proc.wait(timeout=0.5)
                    break                     # 真实退出码，进终态判定
                except subprocess.TimeoutExpired:
                    pass
                if time.time() > hard_end:
                    # 兜底：脚本挂死。rc 仍为 None，文案只用 %s，不用 %d。
                    with _guard:
                        _state.update({"state": "failed",
                                       "finishedAt": int(time.time() * 1000),
                                       "rc": None,
                                       "spawn": spawn_used,
                                       "log": install_log,
                                       "message": ("spawn=%s 升级脚本运行超30分钟未退出；日志=%s"
                                                   % (spawn_used, install_log))})
                    logx.log("update.install", "升级脚本运行超30分钟未退出",
                             spawn=spawn_used, log=install_log)
                    return
        # 到这里 rc 一定是真实退出码（绝不为 None）
        with _guard:
            kept_spawn = _state.get("spawn") or ""
            ok = (rc == 0)
            _state.update({"state": "done" if ok else "failed",
                           "finishedAt": int(time.time() * 1000), "rc": rc,
                           "spawn": kept_spawn,
                           "log": install_log,
                           "message": ("spawn=%s log=%s" % (kept_spawn, install_log)) if ok
                                      else ("spawn=%s 升级脚本退出码 %d；日志=%s"
                                            % (kept_spawn, rc, install_log))})
        logx.log("update.install", "升级脚本结束", rc=rc, spawn=kept_spawn)

    threading.Thread(target=_watch, name="update-install", daemon=True).start()
    return status()
