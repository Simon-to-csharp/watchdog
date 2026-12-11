# -*- coding: utf-8 -*-
"""一键清理（2.1.5）。

管什么：按 scope 清理数据目录里的**可重建**内容——旧日志、下载缓存、升级备份；
        支持 dryRun 只统计、失败不整体失败（逐项 skipped）。
不管什么：**绝不碰数据库、auth.json、owner.key、runtime.json**；不删数据目录本身；
          不删日志目录里当天正在写的那个文件；不搬动历史备份（只报告 legacyBackupDir）。

路径一律相对 `paths.data_dir()` 推导，不写死盘符；换机器/换数据目录都能用。
"""

from __future__ import annotations

import os
import re
import time

from . import errors, logx, paths

SCOPES = ("logs", "updates", "upgradeBackups")
# 2.1.6 / C：旧备份目录（软件根的 升级备份\）单独一个 scope，**默认不选**，必须显式传。
# 它可能装着升级回滚用的数据快照，误删代价高，所以不放进默认集合。
# 2.1.8 / C：旧版本目录（规范运行根下的 DSH看门狗_V*）也是可选项，默认不选。
# 删掉的是整份已安装程序，误删要重新下载，所以不进默认集合。
OPTIONAL_SCOPES = ("legacyBackups", "oldVersions")
ALL_SCOPES = SCOPES + OPTIONAL_SCOPES
DEFAULT_SCOPES = SCOPES
DEFAULT_LOG_RETENTION_DAYS = 7
MIN_LOG_RETENTION_DAYS = 1
MAX_LOG_RETENTION_DAYS = 365

# 数据目录里**永远不许删**的东西（防御性白名单，即使有人传了怪参数）
PROTECTED_NAMES = ("watchdog.db", "watchdog.db-wal", "watchdog.db-shm",
                   "auth.json", "owner.key", "runtime.json")

LOG_NAME_RE = re.compile(r"^watchdog-(\d{4})-(\d{2})-(\d{2})\.log$")


def _q(name: str) -> str:
    return os.path.join(paths.data_dir(), name)


def logs_dir() -> str:
    return _q("logs")


def updates_dir() -> str:
    return _q("updates")


def upgrade_backups_dir() -> str:
    """新的升级备份根：<dataDir>/upgrade-backups/。"""
    return _q("upgrade-backups")


def legacy_backup_dir() -> str:
    """旧的备份根：软件根（exe 的上一级）/升级备份/。

    升级脚本与 exe 同级时，脚本目录 = exe 目录；旧版脚本把备份放在 `-scriptDir/升级备份`，
    而 scriptDir 在开发机上是软件根（工具目录），所以这里取 exe_dir 的上一级做探测，
    同时也会命中 exe 同级的 `升级备份`。两处都查，找到哪个报哪个。
    """
    # 2.1.6 / C：向上最多 4 层，每层只检查 "升级备份" 这一个名字。
    # 绝不扫盘、不做通配、不递归枚举——找不到就返回空串，调用方跳过。
    # 实际布局：
    #   运行\DSH看门狗_V2.1.x\exe      → 上 3 层是 015-DSH看门狗\
    #   运行\exe（1.0 布局）            → 上 2 层
    #   源码\app.py（开发态 exe_dir）    → 上 2 层
    exe_dir = paths.exe_dir()
    probe = exe_dir
    for _ in range(5):                     # 0..4 层
        try:
            cand = os.path.join(probe, "升级备份")
            if os.path.isdir(cand):
                return cand
        except OSError:
            pass
        parent = os.path.dirname(probe)
        if not parent or parent == probe:
            break
        probe = parent
    return ""


# ---------------------------------------------------------------- 旧版本目录（2.1.8 / C）

VERSION_DIR_RE = re.compile(r"^DSH看门狗_V(\d+\.\d+\.\d+)$")


def resolve_run_root(start: str = "") -> str:
    """求"规范运行根"：所有 DSH看门狗_V<ver> 都应该排在同一层，那一层就是根。

    与升级脚本 Resolve-RunRoot 同规则（两侧必须一致，否则清理和安装会各算一套）：
    - 从起点向上走，当前层名字匹配 DSH看门狗_Vx.y.z 就返回它的父目录；
    - 一路不匹配（exe 被解压在裸包装目录里）就返回起点的父目录——
      这样新版本装在包装目录**旁边**，不嵌进去。
    """
    probe = os.path.abspath(start or paths.exe_dir())
    # 起点若是文件（exe），先取它的目录
    if os.path.isfile(probe):
        probe = os.path.dirname(probe)
    while probe:
        parent = os.path.dirname(probe)
        if not parent:
            break
        if VERSION_DIR_RE.match(os.path.basename(probe)):
            return parent
        if parent == probe:
            break
        probe = parent
    # 没找到版本目录：exe 被解压在"包装目录"里（DSH-Watchdog_V2.1.6\DSH看门狗\）。
    # 要跳到包装目录的**上一级**，否则新版本还嵌在里面。
    # 规则与升级脚本 Resolve-RunRoot 完全一致（两侧必须同口径）。
    exe_dir = os.path.abspath(start or paths.exe_dir())
    if os.path.isfile(exe_dir):
        exe_dir = os.path.dirname(exe_dir)
    probe = exe_dir
    for _ in range(3):
        parent = os.path.dirname(probe)
        if not parent or parent == probe:
            break
        leaf = os.path.basename(probe)
        if (leaf == "DSH看门狗" or VERSION_DIR_RE.match(leaf)
                or re.match(r"^DSH[-_]Watchdog_V\d+\.\d+\.\d+$", leaf)):
            probe = parent
            continue
        break
    root = os.path.dirname(probe)
    return root or probe


def current_version() -> str:
    """本进程跑的版本（用于"保留当前版本"）。"""
    from .version import VERSION
    return str(VERSION or "").strip()


def _previous_version_hint() -> str:
    """猜"上一个版本"：规范根下除当前版本外，版本号最大的那个目录。

    升级刚完成时，规范根里正好是「新版本 + 旧版本」，取旧的那个即可。
    清理接口不是升级流程的一部分，拿不到精确的历史版本，用这个近似值；
    宁可多留一个目录，也不误删正在用的。
    """
    root = resolve_run_root()
    cur = current_version()
    best = ""
    try:
        for name in os.listdir(root):
            m = VERSION_DIR_RE.match(name)
            if not m:
                continue
            ver = m.group(1)
            if ver == cur:
                continue
            if not best or _ver_tuple(ver) > _ver_tuple(best):
                best = ver
    except OSError:
        pass
    return best


def _ver_tuple(text: str) -> tuple:
    out = []
    for part in str(text or "").split("."):
        try:
            out.append(int(part))
        except ValueError:
            out.append(0)
    while len(out) < 3:
        out.append(0)
    return tuple(out[:3])


def _running_exe_paths() -> set:
    """在跑的 DSH看门狗.exe 完整路径（小写）。Windows 上用 psutil 之外的办法拿不到，
    这里走 WMI 的 Win32_Process（不依赖第三方库）。拿不到就返回空集，调用方按"不确定"处理。"""
    paths = set()
    try:
        import subprocess
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-Process -Name 'DSH看门狗' -ErrorAction SilentlyContinue | "
             "ForEach-Object { $_.Path }"],
            capture_output=True, text=True, timeout=8)
        for line in (out.stdout or "").splitlines():
            line = line.strip()
            if line:
                paths.add(line.lower())
    except Exception:  # noqa: BLE001 拿不到就当没有（下面的保守策略兜底）
        pass
    return paths


def _scan_old_versions() -> tuple:
    """扫描规范根下的旧版本目录。返回 (待删列表, 跳过列表, 保留列表)。

    保留规则：当前版本、上一个版本、以及任何"有进程在跑"的目录。
    待删项：(full_path, name, size_bytes)
    """
    root = resolve_run_root()
    cur = current_version()
    prev = _previous_version_hint()
    keep_names = set()
    if cur:
        keep_names.add("DSH看门狗_V" + cur)
    if prev:
        keep_names.add("DSH看门狗_V" + prev)

    running = _running_exe_paths()
    doomed, skipped, kept = [], [], []
    try:
        names = sorted(os.listdir(root))
    except OSError as exc:
        return [], [{"path": "(runRoot)", "reason": "listdir:%s" % type(exc).__name__}], []

    for name in names:
        if not VERSION_DIR_RE.match(name):
            continue
        full = os.path.join(root, name)
        try:
            if not os.path.isdir(full) or os.path.islink(full):
                continue
        except OSError:
            continue
        if name in keep_names:
            kept.append(name)
            continue
        # 运行中：目录里任何 exe 的路径出现在运行集里就跳过
        exe = os.path.join(full, "DSH看门狗.exe")
        if exe.lower() in running:
            skipped.append({"path": name, "reason": "running"})
            continue
        prefix = full.lower().rstrip(os.sep) + os.sep
        if any(p.startswith(prefix) for p in running):
            skipped.append({"path": name, "reason": "running"})
            continue
        try:
            size = _tree_size(full)
        except OSError as exc:
            skipped.append({"path": name, "reason": type(exc).__name__})
            continue
        doomed.append((full, name, size))
    return doomed, skipped, kept


def _entry(name: str, size: int) -> dict:
    return {"path": name, "bytes": int(size)}


def _is_protected(path: str) -> bool:
    base = os.path.basename(path)
    return base in PROTECTED_NAMES


def _today_str() -> str:
    return time.strftime("%Y-%m-%d", time.localtime())


def _log_is_current(path: str) -> bool:
    """当天正在写的日志：文件名日期 == 今天，或 mtime 在最近 24 小时内。

    双保险：改系统时间、跨零点、日志刚轮转都可能让单一判据失灵。
    """
    name = os.path.basename(path)
    m = LOG_NAME_RE.match(name)
    if m and ("%s-%s-%s" % (m.group(1), m.group(2), m.group(3))) == _today_str():
        return True
    try:
        return (time.time() - os.path.getmtime(path)) < 24 * 3600
    except OSError:
        return True          # 拿不到 mtime 就当它是当前的，宁可少删


def _scan_logs(days: int) -> tuple:
    """返回 (待删列表, 跳过列表)。按文件名日期 + mtime 双重判断。"""
    root = logs_dir()
    doomed, skipped = [], []
    if not os.path.isdir(root):
        return doomed, skipped
    cutoff = time.time() - days * 86400
    try:
        names = sorted(os.listdir(root))
    except OSError as exc:
        return [], [{"path": "(logs)", "reason": "listdir:%s" % type(exc).__name__}]
    for name in names:
        full = os.path.join(root, name)
        if not os.path.isfile(full):
            continue
        if not name.lower().endswith(".log"):
            continue
        if _is_protected(full):
            skipped.append({"path": name, "reason": "protected"})
            continue
        if _log_is_current(full):
            skipped.append({"path": name, "reason": "current_log"})
            continue
        try:
            mtime = os.path.getmtime(full)
            size = os.path.getsize(full)
        except OSError as exc:
            skipped.append({"path": name, "reason": type(exc).__name__})
            continue
        if mtime >= cutoff:
            skipped.append({"path": name, "reason": "within_retention"})
            continue
        doomed.append((full, name, size))
    return doomed, skipped


def _scan_flat(root: str) -> tuple:
    """扫描一个目录下的所有文件与子目录（清空用）。返回 (待删路径, 跳过)。"""
    doomed, skipped = [], []
    if not os.path.isdir(root):
        return doomed, skipped
    try:
        names = sorted(os.listdir(root))
    except OSError as exc:
        return [], [{"path": "(root)", "reason": "listdir:%s" % type(exc).__name__}]
    for name in names:
        full = os.path.join(root, name)
        if _is_protected(full):
            skipped.append({"path": name, "reason": "protected"})
            continue
        try:
            if os.path.islink(full):
                # 不跨链接：符号链接只删链接本身，不跟进去
                doomed.append((full, name, 0, "link"))
                continue
            if os.path.isdir(full):
                size = _tree_size(full)
                doomed.append((full, name, size, "dir"))
            else:
                doomed.append((full, name, os.path.getsize(full), "file"))
        except OSError as exc:
            skipped.append({"path": name, "reason": type(exc).__name__})
    return doomed, skipped


def _tree_size(root: str) -> int:
    total = 0
    for dirpath, _dirnames, filenames in os.walk(root):
        for fn in filenames:
            try:
                total += os.path.getsize(os.path.join(dirpath, fn))
            except OSError:
                continue
    return total


def _remove(path: str, kind: str) -> None:
    """删除单个条目。目录用 rmtree，文件用 remove，链接只删链接。"""
    import shutil
    if kind == "dir":
        shutil.rmtree(path)
        return
    os.remove(path)


def _run_scope(scope: str, days: int, dry_run: bool) -> dict:
    """执行一个 scope，返回 {deleted, bytesFreed, skipped, items?}。"""
    deleted = 0
    bytes_freed = 0
    skipped = []

    if scope == "logs":
        doomed, skipped = _scan_logs(days)
        for full, name, size in doomed:
            if dry_run:
                deleted += 1
                bytes_freed += size
                continue
            try:
                os.remove(full)
                deleted += 1
                bytes_freed += size
            except OSError as exc:
                skipped.append({"path": name, "reason": type(exc).__name__})
        return {"deleted": deleted, "bytesFreed": bytes_freed, "skipped": skipped}

    if scope == "oldVersions":
        # 2.1.8 / C：规范运行根下的旧版本程序目录；保留当前与上一个，运行中的绝不删。
        doomed, skipped, kept = _scan_old_versions()
        deleted = 0
        bytes_freed = 0
        removed = []
        for full, name, size in doomed:
            if dry_run:
                deleted += 1
                bytes_freed += size
                removed.append({"name": name, "bytes": size})
                continue
            try:
                import shutil as _sh
                _sh.rmtree(full)
                deleted += 1
                bytes_freed += size
                removed.append({"name": name, "bytes": size})
            except OSError as exc:
                skipped.append({"path": name, "reason": type(exc).__name__})
        out = {"deleted": deleted, "bytesFreed": bytes_freed,
               "skipped": skipped, "removed": removed, "kept": kept,
               "runRoot": resolve_run_root()}
        if not doomed and not skipped:
            out["note"] = "没有可清理的旧版本目录（已保留当前与上一个）"
        return out

    if scope == "legacyBackups":
        # 2.1.6 / C：软件根下的旧 升级备份\。找不到就跳过（不扫盘、不报错）。
        legacy = legacy_backup_dir()
        if not legacy:
            return {"deleted": 0, "bytesFreed": 0, "skipped": [],
                    "note": "未发现旧备份目录（跳过）"}
        root = legacy
    else:
        root = updates_dir() if scope == "updates" else upgrade_backups_dir()
    doomed, skipped = _scan_flat(root)
    for full, name, size, kind in doomed:
        if dry_run:
            deleted += 1
            bytes_freed += size
            continue
        try:
            _remove(full, kind)
            deleted += 1
            bytes_freed += size
        except OSError as exc:
            # 占用/权限：记进 skipped，不让整体失败
            skipped.append({"path": name, "reason": type(exc).__name__})
    return {"deleted": deleted, "bytesFreed": bytes_freed, "skipped": skipped}


def parse_body(body) -> dict:
    """校验请求体。scopes 缺省=全部；logRetentionDays 缺省 7，范围 1–365。"""
    body = body if isinstance(body, dict) else {}
    raw_scopes = body.get("scopes")
    if raw_scopes is None:
        # 默认只做三项安全的；legacyBackups 必须显式点名
        scopes = list(DEFAULT_SCOPES)
    else:
        if not isinstance(raw_scopes, list) or not raw_scopes:
            raise errors.invalid("scopes 必须是非空数组", allowed=list(ALL_SCOPES))
        scopes = []
        for item in raw_scopes:
            if not isinstance(item, str) or item not in ALL_SCOPES:
                raise errors.invalid("scopes 只接受 %s" % ", ".join(ALL_SCOPES),
                                     field="scopes", got=str(item)[:40],
                                     allowed=list(ALL_SCOPES))
            if item not in scopes:
                scopes.append(item)

    raw_days = body.get("logRetentionDays", DEFAULT_LOG_RETENTION_DAYS)
    try:
        days = int(raw_days)
    except (TypeError, ValueError):
        raise errors.invalid("logRetentionDays 必须是整数", field="logRetentionDays",
                             min=MIN_LOG_RETENTION_DAYS, max=MAX_LOG_RETENTION_DAYS)
    if days < MIN_LOG_RETENTION_DAYS or days > MAX_LOG_RETENTION_DAYS:
        raise errors.invalid("logRetentionDays 必须在 %d..%d 之间"
                             % (MIN_LOG_RETENTION_DAYS, MAX_LOG_RETENTION_DAYS),
                             field="logRetentionDays",
                             min=MIN_LOG_RETENTION_DAYS, max=MAX_LOG_RETENTION_DAYS)

    dry_run = body.get("dryRun", False)
    if not isinstance(dry_run, bool):
        raise errors.invalid("dryRun 必须是布尔", field="dryRun")
    return {"scopes": scopes, "logRetentionDays": days, "dryRun": dry_run}


def cleanup(body) -> dict:
    """POST /v2/maintenance/cleanup 的实现。"""
    opts = parse_body(body)
    result = {"scopes": {}, "bytesFreedTotal": 0, "dryRun": opts["dryRun"],
              "logRetentionDays": opts["logRetentionDays"]}
    for scope in opts["scopes"]:
        try:
            out = _run_scope(scope, opts["logRetentionDays"], opts["dryRun"])
        except Exception as exc:  # noqa: BLE001 单个 scope 炸掉不能拖垮其余
            out = {"deleted": 0, "bytesFreed": 0,
                   "skipped": [{"path": "(scope)", "reason": type(exc).__name__}]}
        result["scopes"][scope] = out
        result["bytesFreedTotal"] += int(out.get("bytesFreed") or 0)

    # legacyBackups 真删后，若目录已空则连目录本身一起删掉（需求："真删后目录消失"）
    if "legacyBackups" in opts["scopes"] and not opts["dryRun"]:
        legacy = legacy_backup_dir()
        if legacy:
            try:
                if not os.listdir(legacy):
                    os.rmdir(legacy)
                    result["legacyBackupDir"] = ""
                    result["legacyNote"] = "旧备份目录已清理并移除。"
            except OSError:
                pass

    legacy = legacy_backup_dir()
    if legacy:
        # 只报告，不自动搬：搬不搬由用户决定
        result["legacyBackupDir"] = legacy
        result["legacyNote"] = ("发现旧备份目录，未自动迁移。如需收进数据目录，"
                                "请手工移动，或用升级脚本的备份路径（新备份已落 "
                                "<dataDir>/upgrade-backups）。")

    if not opts["dryRun"]:
        logx.log("maintenance.cleanup", "一键清理完成",
                 scopes=",".join(opts["scopes"]),
                 bytesFreed=result["bytesFreedTotal"],
                 days=opts["logRetentionDays"])
    return result
