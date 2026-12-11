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

# 2.1.12：CREATE_BREAKAWAY_FROM_JOB 让子进程跳出父进程的 Job（父进程退出不再连坐）；
#         DETACHED_PROCESS 让它不挂在本进程的控制台上。
#         两者都是 Windows 专有常量，非 Windows 上取 0（本工具只在 Windows 跑）。
_DETACHED_FLAGS = 0
if os.name == "nt":
    _DETACHED_FLAGS = 0x01000000 | 0x00000008   # CREATE_BREAKAWAY_FROM_JOB | DETACHED_PROCESS

_state = {"state": "idle", "version": "", "path": "", "startedAt": None,
          "finishedAt": None, "rc": None, "message": ""}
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
    try:
        # 2.1.12：**必须让升级脚本脱离本进程的 Job 对象**。
        # 不脱离时，app 退出（升级脚本会先要求停掉 app）会把子进程一起杀掉——
        # 脚本正卡在 ExtractToDirectory（30MB，最慢的一步）就被连带终止，
        # 于是日志停在"已备份"、既无异常也无回滚，用户被停了机却什么都没发生。
        # 这是 2.1.10→2.1.11 那次"静默死亡"的真实原因。
        _proc = subprocess.Popen(argv, cwd=paths.exe_dir(),
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 close_fds=True,
                                 creationflags=_DETACHED_FLAGS)
    except OSError as exc:
        with _guard:
            _state.update({"state": "failed", "finishedAt": int(time.time() * 1000),
                           "message": "启动失败：%s" % type(exc).__name__})
        raise errors.AppError(503, errors.CAPABILITY_UNAVAILABLE,
                              "无法启动升级脚本", {"reason": type(exc).__name__})

    def _watch():
        rc = _proc.wait()
        with _guard:
            _state.update({"state": "done" if rc == 0 else "failed",
                           "finishedAt": int(time.time() * 1000), "rc": rc,
                           "message": "" if rc == 0 else "升级脚本退出码 %d" % rc})
        logx.log("update.install", "升级脚本结束", rc=rc)

    threading.Thread(target=_watch, name="update-install", daemon=True).start()
    return status()
