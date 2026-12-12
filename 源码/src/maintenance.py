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
import shutil
import stat as _stat_mod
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

import fnmatch

_PROTECTED_LOWER = frozenset(n.lower() for n in PROTECTED_NAMES)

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

# 2.1.9：两端共用的版本名正则。**逐字符与 升级看门狗.ps1 的 $script:VersionDirPattern 一致**。
# 只认这两种前缀；DSH_Watchdog_V2.1.8（下划线）、带 .old- 后缀、缺补丁号都不入选。
VERSION_DIR_RE = re.compile(r"^(?:DSH看门狗|DSH-Watchdog)_V([0-9]+\.[0-9]+\.[0-9]+)$")
# 版本目录名的字面写法（用于拼接新目录；新目录统一用中文名）
VERSION_DIR_PREFIX = "DSH看门狗_V"
# 兜底时允许剥掉的"内层包装层"名字（只认这一个，且必须连续）
WRAPPER_LEAF = "DSH看门狗"


def _is_volume_root(path: str) -> bool:
    """盘符根（D:\\）或 UNC 根（\\\\server\\share）。"""
    if not path:
        return False
    norm = os.path.normpath(path)
    drive, tail = os.path.splitdrive(norm)
    if tail in ("", os.sep, "/"):
        return True
    return False


def resolve_run_root(start: str = "") -> str:
    """求候选运行根。与 升级看门狗.ps1 的 Resolve-RunRoot **同一契约**（方案 §2）。

    契约（逐条对应方案里的伪代码）：
      1) exeDir = start 为文件时取其目录，否则取输入目录本身；
      2) 从 exeDir 起逐层读**祖先自身的名字**（不枚举兄弟、不搜索后代）：
         名字完整匹配版本名 → 返回当前目录的父目录；
         到卷根即结束这一轮；
      3) 兜底：probe = exeDir，只要 probe 不是卷根且末段**恰为** "DSH看门狗" 就上移一层；
         剥完**直接返回 probe**，不再上推。

    2.1.9 修的两个根因：
      - 旧正则只认中文前缀 → ASCII 的 DSH-Watchdog_V2.1.8 被漏掉，一路走到兜底；
      - 兜底剥完层又取了一次父目录 → 从 26-DSH看门狗 多上到 ScriptSpace（工作区根）。

    返回的是**候选**根：它不授予删除或安装权限，调用方必须再过护栏。
    """
    raw_start = start or paths.exe_dir()
    probe = os.path.abspath(raw_start)
    if os.path.isfile(probe):
        exe_dir = os.path.dirname(probe)
    else:
        exe_dir = probe

    # 第 2 步：从 exeDir 起找最近的版本祖先
    probe = exe_dir
    while probe:
        parent = os.path.dirname(probe)
        if not parent or parent == probe:
            break                      # 已到卷根
        if VERSION_DIR_RE.match(os.path.basename(probe)):
            return parent
        probe = parent

    # 第 3 步：兜底——只剥连续且名字恰为 "DSH看门狗" 的内层包装层，剥完直接返回
    probe = exe_dir
    while probe and not _is_volume_root(probe):
        if os.path.basename(probe) != WRAPPER_LEAF:
            break
        parent = os.path.dirname(probe)
        if not parent or parent == probe:
            break
        probe = parent
    return probe


def resolve_run_root_detail(start: str = "", explicit: bool = False) -> dict:
    """求候选根，并给出**它是怎么算出来的**（2.1.10）。

    返回 {root, resolvedBy}：
      - "version-dir-parent"：向上找到版本目录、返回其父目录（正常情况）
      - "wrapper-strip"：根是靠剥离包装层推出来的（exe 在 DSH-Watchdog_Vx\\DSH看门狗\\ 里）
      - "explicit"：调用方显式给了根（有该入口时）

    与 resolve_run_root 共用同一段判定逻辑，只是多记一个来源，**结果必须完全一致**。
    预演与实删都调这一个函数，所以两边看到的 resolvedBy 必然相同。
    """
    raw_start = start or paths.exe_dir()
    probe = os.path.abspath(raw_start)
    if os.path.isfile(probe):
        exe_dir = os.path.dirname(probe)
    else:
        exe_dir = probe

    # 第 2 步：版本目录父级
    # 注意区分"exe 直接在版本目录里"与"exe 在包装层里的版本目录中"：
    #   规范  P\DSH看门狗_V2.1.8\DSH看门狗.exe          → 命中的祖先 == exe_dir 本身 → version-dir-parent
    #   包装  P\DSH-Watchdog_V2.1.8\DSH看门狗\DSH看门狗.exe → 命中的祖先在 exe_dir 之上 → wrapper-strip
    # 两者 root 相同，但来源不同：后者的根是靠"剥掉内层 DSH看门狗 再取版本目录父级"得来的。
    probe = exe_dir
    while probe:
        parent = os.path.dirname(probe)
        if not parent or parent == probe:
            break
        if VERSION_DIR_RE.match(os.path.basename(probe)):
            if explicit:
                return {"root": parent, "resolvedBy": "explicit"}
            if os.path.normcase(probe) == os.path.normcase(exe_dir):
                return {"root": parent, "resolvedBy": "version-dir-parent"}
            return {"root": parent, "resolvedBy": "wrapper-strip"}
        probe = parent

    # 第 3 步：包装层剥离
    probe = exe_dir
    stripped = 0
    while probe and not _is_volume_root(probe):
        if os.path.basename(probe) != WRAPPER_LEAF:
            break
        parent = os.path.dirname(probe)
        if not parent or parent == probe:
            break
        probe = parent
        stripped += 1
    if explicit:
        return {"root": probe, "resolvedBy": "explicit"}
    # 剥过层就是 wrapper-strip；一层没剥（平铺布局）也算兜底，归到 wrapper-strip
    # —— 平铺时"根 = exe 所在目录"同样不是由版本目录推出来的，用同一个来源名更诚实。
    return {"root": probe, "resolvedBy": "wrapper-strip"}


# ---------------------------------------------------------------- 护栏（方案 §3）

# 已知的工作区根特征目录名（命中即按工作区拒绝）
_WORKSPACE_MARKERS = ("ScriptSpace", "WorkBuddyworkspeace", "WorkBuddyworkspace",
                      "workspace", "Workspace", "projects", "Projects")

# 产品配套目录（不算"非产品项目目录"）
_PRODUCT_DIRS = ("_internal", "文档", "data", "logs", "updates",
                 "upgrade-backups", "backups", "assets", "libs", "源码", "临时")


def _norm_cmp(path: str) -> str:
    """Windows 路径比较用：规范化 + casefold（忽略大小写、统一分隔符）。"""
    return os.path.normcase(os.path.normpath(os.path.abspath(path))).casefold()


def _has_reparse_point(path: str) -> bool:
    """路径本身是否链接/junction/重解析点。"""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    attrs = getattr(st, "st_file_attributes", 0)
    import stat as _stat
    if attrs & getattr(_stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
        return True
    return os.path.islink(path)


def _chain_has_reparse(path: str) -> bool:
    """从 path 一路向上到卷根，任何一层是重解析点就算不安全。"""
    probe = os.path.abspath(path)
    while probe and not _is_volume_root(probe):
        if _has_reparse_point(probe):
            return True
        parent = os.path.dirname(probe)
        if not parent or parent == probe:
            break
        probe = parent
    return False


def _path_has_workspace_name(path: str) -> bool:
    """路径里是否出现"像工作区"的目录名。**只用于诊断提示，绝不用于拒绝**（2.1.11）。

    2.1.11 之前这条被当成硬拒条件，导致装在 ScriptSpace\\26-DSH看门狗 下的
    正规产品目录被判"位于工作区内"，清理与升级全部被拦（误杀）。
    """
    try:
        parts = [p for p in os.path.normpath(os.path.abspath(path)).split(os.sep) if p]
    except (OSError, ValueError):
        return False
    return any(p in _WORKSPACE_MARKERS for p in parts)


def _looks_like_workspace(root: str) -> tuple:
    """判定候选根是否像"工作区根"。返回 (是否工作区, 疑点目录名列表)。

    规则（方案 §3.1）：仅看根的**直属目录**；排除已识别产品版本、包装层、
    产品配套目录后，若有两个或以上独立的非产品项目目录，即按工作区拒绝。
    """
    try:
        entries = [e for e in os.listdir(root)
                   if os.path.isdir(os.path.join(root, e))]
    except OSError:
        return False, []
    non_product = []
    for name in entries:
        if VERSION_DIR_RE.match(name):
            continue
        if name == WRAPPER_LEAF:
            continue
        if name in _PRODUCT_DIRS:
            continue
        non_product.append(name)
    if len(non_product) >= 2:
        return True, non_product[:8]
    return False, non_product


def guard_run_root(root: str) -> dict:
    """护栏 1（先排除危险根）。返回 {ok, code, message, details}。

    危险根一律 UNSAFE_RUN_ROOT；**危险根判定优先于空根特例**。
    """
    if not root:
        return {"ok": False, "code": errors.UNSAFE_RUN_ROOT,
                "message": "候选运行根为空", "details": {"root": ""}}
    norm = os.path.normpath(os.path.abspath(root))

    if _is_volume_root(norm):
        return {"ok": False, "code": errors.UNSAFE_RUN_ROOT,
                "message": "候选根是盘符根，拒绝在此操作",
                "details": {"root": norm, "reason": "volume_root"}}

    parts = [p for p in norm.split(os.sep) if p]
    # C:\Users
    if len(parts) == 2 and parts[1].lower() == "users":
        return {"ok": False, "code": errors.UNSAFE_RUN_ROOT,
                "message": "候选根是用户目录父级，拒绝在此操作",
                "details": {"root": norm, "reason": "users_root"}}
    # C:\Users\<用户>
    if len(parts) == 3 and parts[1].lower() == "users":
        return {"ok": False, "code": errors.UNSAFE_RUN_ROOT,
                "message": "候选根是用户配置文件目录，拒绝在此操作",
                "details": {"root": norm, "reason": "user_profile"}}

    local = (os.environ.get("LOCALAPPDATA") or "").strip()
    if local and _norm_cmp(norm) == _norm_cmp(local):
        return {"ok": False, "code": errors.UNSAFE_RUN_ROOT,
                "message": "候选根是 %LOCALAPPDATA%，拒绝在此操作",
                "details": {"root": norm, "reason": "localappdata"}}

    # 2.1.11：**删掉"任意层命中 marker 即拒"**。
    # 产品目录"在一个叫 ScriptSpace 的目录下面" ≠ "候选根就是工作区"。
    # 危险的是把工作区根当成运行根去枚举/删除，不是路径里出现过 workspace 字样。
    # 命中 marker 只做**只读提示**（pathHasWorkspaceName），不参与拒绝。
    looks, suspects = _looks_like_workspace(norm)
    if looks:
        return {"ok": False, "code": errors.UNSAFE_RUN_ROOT,
                "message": "候选根像工作区根（有多个非产品项目目录），拒绝在此操作",
                "details": {"root": norm, "reason": "workspace_dirs", "suspects": suspects,
                            "pathHasWorkspaceName": _path_has_workspace_name(norm)}}

    if _chain_has_reparse(norm):
        return {"ok": False, "code": errors.UNSAFE_RUN_ROOT,
                "message": "候选根路径含链接/重解析点，归属不明，拒绝",
                "details": {"root": norm, "reason": "reparse_point"}}

    return {"ok": True, "code": "", "message": "",
            "details": {"root": norm,
                        "pathHasWorkspaceName": _path_has_workspace_name(norm)}}


def scan_version_dirs(root: str) -> dict:
    """护栏 2/3：枚举根的**直属**版本目录，并验证 exe 证据。

    只查 `DSH看门狗.exe` 与 `DSH看门狗\\DSH看门狗.exe` 两个相对位置（方案 §3.2）。
    """
    out = {"entries": [], "withExe": [], "withoutExe": [], "error": ""}
    try:
        names = sorted(os.listdir(root))
    except OSError as exc:
        out["error"] = "listdir:%s" % type(exc).__name__
        return out
    for name in names:
        m = VERSION_DIR_RE.match(name)
        if not m:
            continue
        full = os.path.join(root, name)
        try:
            if not os.path.isdir(full):
                continue
        except OSError:
            continue
        # 只从根的直属目录取，且必须是真实父目录（防止链接绕过）
        if _norm_cmp(os.path.dirname(os.path.abspath(full))) != _norm_cmp(root):
            continue
        exe = ""
        for rel in ("DSH看门狗.exe", os.path.join(WRAPPER_LEAF, "DSH看门狗.exe")):
            cand = os.path.join(full, rel)
            if os.path.isfile(cand) and not _has_reparse_point(cand):
                exe = cand
                break
        entry = {"name": name, "version": m.group(1), "path": full,
                 "hasExe": bool(exe), "exePath": exe}
        out["entries"].append(entry)
        (out["withExe"] if exe else out["withoutExe"]).append(entry)
    return out


def guard_installed(root: str) -> dict:
    """护栏 2/3 的组合判定：安装与清理共用。

    - 有匹配目录但**全部**缺 exe → VERSION_EXE_MISSING
    - 零个匹配目录 → NO_INSTALLED_VERSION（调用方决定中止还是返回空结果）
    """
    scan = scan_version_dirs(root)
    if scan["error"]:
        return {"ok": False, "code": errors.UNSAFE_RUN_ROOT,
                "message": "读取候选根失败（%s）" % scan["error"],
                "details": {"root": root, "reason": scan["error"]}, "scan": scan}
    if not scan["entries"]:
        return {"ok": False, "code": errors.NO_INSTALLED_VERSION,
                "message": "此运行根没有直属版本目录",
                "details": {"root": root, "reason": "no_version_dir"}, "scan": scan}
    if not scan["withExe"]:
        return {"ok": False, "code": errors.VERSION_EXE_MISSING,
                "message": "版本目录里没有 DSH看门狗.exe，拒绝操作",
                "details": {"root": root, "reason": "exe_missing",
                            "dirs": [e["name"] for e in scan["withoutExe"][:8]]},
                "scan": scan}
    return {"ok": True, "code": "", "message": "",
            "details": {"root": root}, "scan": scan}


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


def _tree_size(root: str) -> int:
    """目录总字节数（递归，用于报 bytesFreed）。"""
    total = 0
    for dirpath, _dirnames, filenames in os.walk(root):
        for fn in filenames:
            try:
                total += os.path.getsize(os.path.join(dirpath, fn))
            except OSError:
                continue
    return total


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


def _scan_old_versions() -> dict:
    """扫描候选运行根下的旧版本目录。**护栏 1/2/3/4 全过才开始列清单。**

    返回 {ok, code, message, runRoot, doomed, skipped, kept, guard}。
    doomed 项：(full_path, name, size_bytes)

    护栏落实（方案 §3）：
      1) 先排除危险根（盘符根/用户根/LOCALAPPDATA/工作区）→ UNSAFE_RUN_ROOT；
      2) 只取根的**直属**目录，逐项校验完整版本名 + 真实父目录 + exe 证据；
         有匹配目录但全缺 exe → VERSION_EXE_MISSING；
      3) 零个版本目录 → NO_INSTALLED_VERSION（调用方决定返回空结果还是中止）；
         绝不向父级搜索；
      4) 按版本号保留当前与上一版（含两种拼写的同版本），按路径保护运行中的目录；
         候选树含重解析点即跳过。
    """
    detail = resolve_run_root_detail()
    root = detail["root"]
    resolved_by = detail["resolvedBy"]
    result = {"ok": False, "code": "", "message": "", "runRoot": root,
              "runRootResolvedBy": resolved_by,
              "pathHasWorkspaceName": _path_has_workspace_name(root),
              "doomed": [], "skipped": [], "kept": [], "guard": {}}

    # 护栏 1：危险根
    g1 = guard_run_root(root)
    if not g1["ok"]:
        result.update({"code": g1["code"], "message": g1["message"], "guard": g1})
        return result

    # 护栏 2/3：必须有可验证的已安装版本
    g2 = guard_installed(root)
    if not g2["ok"]:
        result.update({"code": g2["code"], "message": g2["message"], "guard": g2})
        return result
    result["guard"] = g2

    scan = g2["scan"]
    cur = current_version()
    prev = _previous_version_hint()

    # 保留集合：当前版本 + 上一版本，**两种拼写都保留**（方案 §3.4）
    keep_names = set()
    for ver in (cur, prev):
        if not ver:
            continue
        keep_names.add(VERSION_DIR_PREFIX + ver)
        keep_names.add("DSH-Watchdog_V" + ver)

    running = _running_exe_paths()
    doomed, skipped, kept = [], [], []
    for entry in scan["entries"]:
        name = entry["name"]
        full = entry["path"]
        if name in keep_names:
            kept.append(name)
            continue
        # 2.1.19：缺真实 exe 的版本目录不进 doomed（军师方案 §oldVersions：
        # 真实 exe 是删除候选的必须证据）。guard_installed 只拦"全缺"，
        # 这里逐目录补判据。
        if not entry.get("hasExe"):
            skipped.append({"path": name, "reason": "exe_missing"})
            continue
        # 护栏 4：运行中的目录绝不删
        exe_low = (entry.get("exePath") or "").lower()
        if exe_low and exe_low in running:
            skipped.append({"path": name, "reason": "running"})
            continue
        prefix = full.lower().rstrip(os.sep) + os.sep
        if any(p.startswith(prefix) for p in running):
            skipped.append({"path": name, "reason": "running"})
            continue
        # 护栏 4：候选树含重解析点即跳过
        if _chain_has_reparse(full):
            skipped.append({"path": name, "reason": "reparse_point"})
            continue
        try:
            if _has_any_reparse_inside(full):
                skipped.append({"path": name, "reason": "reparse_inside"})
                continue
            size = _tree_size(full)
        except OSError as exc:
            skipped.append({"path": name, "reason": type(exc).__name__})
            continue
        doomed.append((full, name, size))

    result.update({"ok": True, "doomed": doomed, "skipped": skipped, "kept": kept})
    return result


def _has_any_reparse_inside(root: str, limit: int = 2000) -> bool:
    """候选树里是否有任何重解析点（有限枚举，防爆炸）。"""
    seen = 0
    for dirpath, dirnames, filenames in os.walk(root):
        for name in list(dirnames) + list(filenames):
            full = os.path.join(dirpath, name)
            if _has_reparse_point(full):
                return True
            seen += 1
            if seen > limit:
                return False
    return False


# ---------------------------------------------------------------- 2.1.19：补回三个缺失函数
# 根因：2.1.18 的 _run_scope 调了 _scan_logs / _scan_flat / _remove，
# 但整个 src/ 里没有定义，logs / updates / upgradeBackups / legacyBackups
# 四个 scope 全部 NameError。按军师方案 §问题4 的契约补齐。

def _scan_logs(days: int) -> tuple:
    """扫 data_dir/logs 直属的过期日志。

    返回 (doomed, skipped)：doomed 每项 (full_path, display_name, size_bytes)；
    skipped 每项 {"path", "reason"}。只扫直属文件，文件名必须完整匹配
    watchdog-YYYY-MM-DD.log；跳过当天日志、名字不匹配、目录、链接/重解析点、
    stat 失败、日期解析失败项。目录不存在返回两个空结果，不抛错。
    """
    try:
        days = int(days)
    except (TypeError, ValueError):
        days = DEFAULT_LOG_RETENTION_DAYS
    days = max(MIN_LOG_RETENTION_DAYS, min(MAX_LOG_RETENTION_DAYS, days))

    doomed, skipped = [], []
    root = logs_dir()
    try:
        names = os.listdir(root)
    except OSError as exc:
        return [], [{"path": root, "reason": type(exc).__name__}]

    norm_root = _norm_cmp(root)
    today = time.strftime("%Y-%m-%d", time.localtime())
    cutoff = time.strftime("%Y-%m-%d",
                           time.localtime(time.time() - days * 86400))
    for name in names:
        full = os.path.join(root, name)
        m = LOG_NAME_RE.match(name)
        if not m:
            # 非日志命名的条目不属于本 scope，与 logx.cleanup 一致：静默跳过
            continue
        day_str = "%s-%s-%s" % (m.group(1), m.group(2), m.group(3))
        if day_str >= today:
            continue                      # 今天（及未来日期）不删
        if day_str >= cutoff:
            continue                      # 保留期内
        # 父目录身份复核：必须仍是 data_dir 下直属 logs
        try:
            if _norm_cmp(os.path.dirname(os.path.abspath(full))) != norm_root:
                skipped.append({"path": name, "reason": "identity_changed"})
                continue
        except (OSError, ValueError):
            skipped.append({"path": name, "reason": "identity_changed"})
            continue
        if _has_reparse_point(full):
            skipped.append({"path": name, "reason": "reparse_point"})
            continue
        try:
            st = os.lstat(full)
            if _stat_mod.S_ISDIR(st.st_mode):
                skipped.append({"path": name, "reason": "is_dir"})
                continue
            size = st.st_size
        except OSError as exc:
            skipped.append({"path": name, "reason": type(exc).__name__})
            continue
        doomed.append((full, name, size))
    return doomed, skipped


def _scan_flat(root: str) -> tuple:
    """枚举 root 直属条目（不递归）。

    返回 (doomed, skipped)：doomed 每项 (full_path, display_name, size_bytes, kind)，
    kind 只允许 "file" / "dir"。链接/junction/重解析点/stat 失败全部跳过；
    根不存在/不可读时返回 ([], [{"path": root, "reason": ...}])。
    """
    doomed, skipped = [], []
    if not root:
        return [], [{"path": "", "reason": "empty_root"}]
    try:
        names = sorted(os.listdir(root))
    except OSError as exc:
        return [], [{"path": root, "reason": type(exc).__name__}]

    norm_root = _norm_cmp(root)
    for name in names:
        full = os.path.join(root, name)
        try:
            if _norm_cmp(os.path.dirname(os.path.abspath(full))) != norm_root:
                skipped.append({"path": name, "reason": "identity_changed"})
                continue
        except (OSError, ValueError):
            skipped.append({"path": name, "reason": "identity_changed"})
            continue
        if _has_reparse_point(full):
            skipped.append({"path": name, "reason": "reparse_point"})
            continue
        try:
            st = os.lstat(full)
        except OSError as exc:
            skipped.append({"path": name, "reason": type(exc).__name__})
            continue
        if _stat_mod.S_ISDIR(st.st_mode):
            try:
                dsize = _tree_size(full)
            except OSError:
                dsize = 0
            doomed.append((full, name, dsize, "dir"))
        elif _stat_mod.S_ISREG(st.st_mode):
            doomed.append((full, name, st.st_size, "file"))
        else:
            skipped.append({"path": name, "reason": "unsupported_type"})
    return doomed, skipped


def _remove(full: str, kind: str) -> None:
    """删除一个已扫描条目。

    kind=file 只删文件；kind=dir 只删目录树；未知 kind 抛参数错误，不许猜类型。
    删除前复核：目标身份仍是扫描时的类型，且从父目录向上到卷根无任何
    重解析点（父目录身份由 _scan_flat 与调用方双层把关，这里拦链接/换挂载）。
    """
    if kind == "file":
        if os.path.islink(full) or not os.path.isfile(full):
            raise errors.invalid("目标已不是普通文件", field="target", got=full)
        if _chain_has_reparse(os.path.dirname(os.path.abspath(full))):
            raise errors.invalid("目标父目录含重解析点，拒绝删除",
                                 field="target", got=full)
        os.remove(full)
    elif kind == "dir":
        if os.path.islink(full) or not os.path.isdir(full):
            raise errors.invalid("目标已不是普通目录", field="target", got=full)
        if _has_reparse_point(full) or _chain_has_reparse(
                os.path.dirname(os.path.abspath(full))):
            raise errors.invalid("目标或其父目录含重解析点，拒绝删除",
                                 field="target", got=full)
        shutil.rmtree(full)
    else:
        raise errors.invalid("未知 kind，拒绝删除", field="kind", got=str(kind))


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
                _remove(full, "file")
                deleted += 1
                bytes_freed += size
            except errors.AppError as exc:
                # 2.1.19 第二轮：身份复核失败抛 AppError，逐项记 skipped 不整体失败
                skipped.append({"path": name, "reason": exc.code,
                                "message": exc.message})
            except OSError as exc:
                skipped.append({"path": name, "reason": type(exc).__name__})
        return {"deleted": deleted, "bytesFreed": bytes_freed, "skipped": skipped}

    if scope == "oldVersions":
        # 2.1.9：护栏 1/2/3/4 全过才列清单；三种拒绝各自有明确错误码。
        res = _scan_old_versions()
        root = res["runRoot"]
        if not res["ok"]:
            code = res["code"]
            if code == errors.NO_INSTALLED_VERSION:
                # 护栏 3：合法空根 —— 不是错误，返回空结果 + note，绝不向父级搜索
                return {"deleted": 0, "bytesFreed": 0, "skipped": [],
                        "removed": [], "kept": [], "runRoot": root,
                        "runRootResolvedBy": res.get("runRootResolvedBy") or "",
                        "pathHasWorkspaceName": bool(res.get("pathHasWorkspaceName")),
                        "note": "此运行根没有直属版本目录，已跳过旧版本清理，未向父级搜索"}
            # 危险根 / 缺 exe / 读取失败：拒绝执行，写进 skipped 并让 note 说明
            return {"deleted": 0, "bytesFreed": 0,
                    "skipped": [{"path": "(runRoot)", "reason": code}],
                    "removed": [], "kept": [], "runRoot": root,
                    "runRootResolvedBy": res.get("runRootResolvedBy") or "",
                    "pathHasWorkspaceName": bool(res.get("pathHasWorkspaceName")),
                    "note": "%s：%s" % (code, res["message"])}
        deleted = 0
        bytes_freed = 0
        removed = []
        skipped = list(res["skipped"])
        for full, name, size in res["doomed"]:
            if dry_run:
                deleted += 1
                bytes_freed += size
                removed.append({"name": name, "bytes": size})
                continue
            # 删除前复核：身份、保护项、重解析点
            if _norm_cmp(os.path.dirname(full)) != _norm_cmp(root) or not os.path.isdir(full):
                skipped.append({"path": name, "reason": "identity_changed"})
                continue
            if _chain_has_reparse(full):
                skipped.append({"path": name, "reason": "reparse_point"})
                continue
            try:
                import shutil as _sh
                _sh.rmtree(full)
                deleted += 1
                bytes_freed += size
                removed.append({"name": name, "bytes": size})
            except errors.AppError as exc:
                skipped.append({"path": name, "reason": exc.code,
                                "message": exc.message})
            except OSError as exc:
                skipped.append({"path": name, "reason": type(exc).__name__})
        out = {"deleted": deleted, "bytesFreed": bytes_freed,
               "skipped": skipped, "removed": removed, "kept": res["kept"],
               "runRoot": root,
               "runRootResolvedBy": res.get("runRootResolvedBy") or "",
               "pathHasWorkspaceName": bool(res.get("pathHasWorkspaceName"))}
        if not res["doomed"] and not skipped:
            out["note"] = "没有可清理的旧版本目录（已保留当前与上一个）"
        return out

    if scope == "legacyBackups":
        # 2.1.19 / 军师方案A：下线删除能力，只报告不删除。
        # 向上 4 层探测（legacy_backup_dir）仅用于展示，绝不驱动 _remove。
        legacy = legacy_backup_dir()
        if not legacy:
            return {"deleted": 0, "bytesFreed": 0, "skipped": [],
                    "removed": [], "items": [],
                    "note": "未发现旧备份目录（跳过）",
                    "policy": "只报告不删除，需要用户手工处理"}
        try:
            names = sorted(os.listdir(legacy))
        except OSError as exc:
            return {"deleted": 0, "bytesFreed": 0,
                    "skipped": [{"path": legacy,
                                 "reason": type(exc).__name__}],
                    "removed": [], "items": [], "exists": True,
                    "note": "旧备份目录不可读（%s）：只报告不删除"
                            % type(exc).__name__,
                    "policy": "只报告不删除，需要用户手工处理"}
        items, total = [], 0
        for name in names:
            full = os.path.join(legacy, name)
            try:
                st = os.lstat(full)
                if _stat_mod.S_ISDIR(st.st_mode):
                    kind = "dir"
                    try:
                        size = _tree_size(full)
                    except OSError:
                        size = None
                else:
                    kind = "file"
                    size = st.st_size
            except OSError as exc:
                items.append({"name": name, "size": None,
                              "kind": "unreadable",
                              "error": type(exc).__name__})
                continue
            total += size or 0
            items.append({"name": name, "size": size, "kind": kind})
        return {"deleted": 0, "bytesFreed": 0, "skipped": [], "removed": [],
                "items": items, "itemCount": len(items), "totalBytes": total,
                "exists": True,
                "note": "发现旧备份目录（共 %d 项，约 %d 字节）："
                        "只报告不删除，需要用户手工处理" % (len(items), total),
                "policy": "只报告不删除，需要用户手工处理"}

    # updates / upgradeBackups：data_dir 下的固定直属目录，不搜索。
    root = updates_dir() if scope == "updates" else upgrade_backups_dir()
    doomed, skipped = _scan_flat(root)
    if scope == "updates":
        # 2.1.19 / C：updates 白名单 —— 只删直属 .zip（大小写不敏感）。
        # install-*.log 是排查升级失败唯一证据源，一律保护；
        # 其他后缀同样跳过；保护名单里的名字永不删。
        kept = []
        for full, name, size, kind in doomed:
            low = name.lower()
            if low.endswith(".zip"):
                kept.append((full, name, size, kind))
            elif fnmatch.fnmatch(low, "install-*.log"):
                skipped.append({"path": name, "reason": "protected",
                                "note": "升级安装日志，保留作排查证据"})
            elif low in _PROTECTED_LOWER:
                skipped.append({"path": name, "reason": "protected"})
            else:
                skipped.append({"path": name, "reason": "unlisted_extension"})
        doomed = kept

    # 2.1.19 / 边界5：保护名单对两个 flat scope 全局生效（不只 updates）。
    kept2 = []
    for full, name, size, kind in doomed:
        if name.lower() in _PROTECTED_LOWER:
            skipped.append({"path": name, "reason": "protected"})
        else:
            kept2.append((full, name, size, kind))
    doomed = kept2
    for full, name, size, kind in doomed:
        if dry_run:
            deleted += 1
            bytes_freed += size
            continue
        # 缺口 2：目录候选删前查内部重解析点（与 oldVersions 同一判据）；
        # 链接指向的目标树不属于本 scope，绝不能跟着删。
        if kind == "dir":
            try:
                if _has_any_reparse_inside(full):
                    skipped.append({"path": name, "reason": "reparse_inside"})
                    continue
            except OSError:
                skipped.append({"path": name, "reason": "reparse_inside"})
                continue
        try:
            _remove(full, kind)
            deleted += 1
            bytes_freed += size
        except errors.AppError as exc:
            # 2.1.19 第二轮：身份复核失败抛 AppError，逐项记 skipped 不整体失败
            skipped.append({"path": name, "reason": exc.code,
                            "message": exc.message})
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

    # 2.1.19：legacyBackups 已下线删除能力，不再"清空后连目录一起 rmdir"。
    # 旧目录只报告，是否移动/删除由用户手工决定。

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
