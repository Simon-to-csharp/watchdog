# -*- coding: utf-8 -*-
# 管什么：2.0.10 新增接口的入参校验与响应组装（health / target / admin version / admin backup / wait）。
# 不管什么：不做路由匹配与鉴权（server 按 routes 声明执行）、不发 DSH RPC 之外的业务逻辑（经 service）。
"""2.0.10 新增处理器。"""

from __future__ import annotations

import os
import shutil
import sqlite3
import threading
import time
import uuid

from . import errors, logx, paths, service, store as st


HANDLERS = {}


def _register():
    """把本模块的 h_* 收进 HANDLERS（与 handlers_ops 同风格）。"""
    table = {}
    for name, obj in list(globals().items()):
        if name.startswith("h_") and callable(obj):
            table[name] = obj
    return table


# ---------------------------------------------------------------- 2.5 /health

def h_health(ctx, params, query, body):
    """GET /health：固定 200、裸 JSON、不带 v2 信封（规格 §2.5）。

    只证「看门狗进程已能回 HTTP」，不探测 DSH、数据库或凭据——
    探活程序要的是便宜且稳定，不是全量自检（那是 /status 和 /v2/selftest 的活）。
    version 与 /status.data.version 同源（同一个 ctx["version"]）。
    """
    return 200, {"ok": True, "version": ctx.get("version") or "0.0.0"}, True


# ---------------------------------------------------------------- 2.2 /v2/target

def _norm_title(value) -> str:
    """标题按 Unicode 去首尾空白后精确匹配（大小写敏感，§2.2）。"""
    return value.strip() if isinstance(value, str) else ""


def h_target(ctx, params, query, body):
    """GET /v2/target：一次解析 workspace / session，替代链式三调（规格 §2.2）。"""
    store = ctx["store"]
    raw_wt = (query.get("workspaceTitle") or [None])[0]
    raw_st = (query.get("sessionTitle") or [None])[0]
    workspace_title = _norm_title(raw_wt)
    session_title = _norm_title(raw_st)
    if not workspace_title and not session_title:
        raise errors.invalid("workspaceTitle 与 sessionTitle 至少要提供一个",
                             fields=["workspaceTitle", "sessionTitle"])
    # instanceId 与 /v2/sessions 同口径：给了就校验存在，不给用默认实例
    raw_inst = (query.get("instanceId") or [None])[0]
    if isinstance(raw_inst, str) and raw_inst.strip():
        service.instance_of(store, raw_inst.strip())
    data = service.resolve_target(store, workspace_title or None, session_title or None)
    return 200, data


# ---------------------------------------------------------------- 2.7 admin/version

def h_admin_version(ctx, params, query, body):
    """GET /v2/admin/version：升级脚本读的版本与路径（规格 §2.7）。不调用 DSH。"""
    return 200, {"version": ctx.get("version") or "0.0.0",
                 "protocolVersion": "2",
                 "bootId": ctx.get("boot_id"),
                 "port": int(ctx.get("port") or 0),
                 "dataDir": os.path.abspath(paths.data_dir()),
                 "dbSchemaVersion": int(st.SCHEMA_VERSION),
                 "runtimePath": os.path.abspath(paths.runtime_json_path())}


# ---------------------------------------------------------------- 2.7 admin/backup

BACKUP_PREFIX = "watchdog-backup-"
BACKUP_KEEP = 5           # 2.1.0 / N-015：只保留最近 5 份本功能创建的完整备份


def _backups_root() -> str:
    return os.path.join(paths.data_dir(), "backups")


def _prune_functional_backups(root: str) -> dict:
    """轮转：只删本功能创建（BACKUP_PREFIX 前缀）的完整目录，保留最近 5 个。

    不跨链接、不动迁移备份（watchdog-schema-*.db）与升级备份。
    失败只记日志，不影响本次备份成功语义——删旧比留新次要。
    """
    removed, kept, failed = [], [], []
    try:
        names = os.listdir(root)
    except OSError:
        return {"removed": removed, "kept": 0, "failed": ["listdir"]}
    items = []
    for name in names:
        if not name.startswith(BACKUP_PREFIX):
            continue
        full = os.path.join(root, name)
        try:
            if os.path.islink(full) or not os.path.isdir(full):
                continue
            items.append((os.path.getmtime(full), full))
        except OSError:
            continue
    items.sort(reverse=True)
    kept = min(len(items), BACKUP_KEEP)
    for _mtime, path in items[BACKUP_KEEP:]:
        try:
            shutil.rmtree(path)
            removed.append(os.path.basename(path))
        except OSError:
            failed.append(os.path.basename(path))
    if removed or failed:
        logx.log("admin.backup.prune", "备份轮转", removed=len(removed), failed=len(failed))
    return {"removed": removed, "kept": kept, "failed": failed}


def h_admin_backup(ctx, params, query, body):
    """POST /v2/admin/backup：一致性备份数据库（2.1.0 / N-002 + N-015）。

    与 2.0.12 的差别：
    - 鉴权 session → owner（路由声明），缺头 401、错 owner 403 由 server 统一处理；
    - 只备份 watchdog.db，**不复制 auth.json / owner.key / 日志**（凭据不出库）；
    - 用 SQLite 在线备份 API 取一致快照，不是文件复制（避免拷到半个 WAL）；
    - 成功后在同一备份锁下轮转，只保留最近 5 份；
    - 响应 backupDir 改为**相对备份标识**，files[] 只给 name/status/bytes。
    """
    if body is not None and not isinstance(body, dict):
        raise errors.invalid("请求体必须是 JSON 对象或省略")
    if isinstance(body, dict) and body:
        # 只接受空对象：不接受路径、文件清单或凭据选项
        raise errors.AppError(400, errors.UNKNOWN_PARAMETER,
                              "备份接口不接受任何请求字段",
                              {"allowed": []})

    root = _backups_root()
    stamp = int(time.time() * 1000)
    suffix = uuid.uuid4().hex[:6]
    name = "%s%d-%s" % (BACKUP_PREFIX, stamp, suffix)
    final = os.path.join(root, name)
    tmp = final + ".tmp"
    try:
        os.makedirs(tmp, exist_ok=True)
    except OSError as exc:
        raise errors.AppError(500, errors.BACKUP_FAILED, "备份目录不可写",
                              {"reason": type(exc).__name__})

    files = []
    db_src = ctx.get("db_path") or paths.db_path()
    dst = os.path.join(tmp, "watchdog.db")
    try:
        # 在线一致性备份：读连接拷到独立文件，WAL 内容一并落进去
        src_conn = sqlite3.connect(db_src, timeout=8)
        try:
            dst_conn = sqlite3.connect(dst)
            try:
                src_conn.backup(dst_conn)
                row = dst_conn.execute("PRAGMA integrity_check").fetchone()
                ok = bool(row) and str(row[0]).lower() == "ok"
            finally:
                dst_conn.close()
        finally:
            src_conn.close()
        if not ok:
            raise RuntimeError("备份文件 integrity_check 未通过")
        files.append({"name": "watchdog.db", "status": "copied",
                      "bytes": os.path.getsize(dst)})
        os.replace(tmp, final)
    except Exception as exc:  # noqa: BLE001 任何失败都要清掉半个目录并明确报错
        shutil.rmtree(tmp, ignore_errors=True)
        raise errors.AppError(500, errors.BACKUP_FAILED, "备份失败，已清理临时目录",
                              {"reason": type(exc).__name__,
                               "nextAction": "check_disk_permission"})

    # 成功落盘后才轮转（失败不减少旧备份）
    pruned = _prune_functional_backups(root)
    logx.log("admin.backup", "已备份数据库", name=name, bytes=files[0]["bytes"],
             pruned=len(pruned.get("removed") or []))
    return 200, {"backupDir": name, "files": files,
                 "retained": pruned.get("kept"), "pruned": len(pruned.get("removed") or [])}


# ---------------------------------------------------------------- 2.1.0 更新检查

# 2.1.24 §1.3：下载/安装可选的清单一致性约束头。
# 格式固定为「版本:小写摘要:十进制长度」，例如 2.1.24:abcd…:12345678。
# 它只是**一致性约束**：服务器仍以自己重查到的有效清单为准，这个头不构成信任来源。
UPDATE_EXPECTED_HEADER = "X-Update-Expected"


def _expected_header(ctx) -> str:
    raw = ctx.get("update_expected")
    return raw.strip() if isinstance(raw, str) else ""


def _parse_expected(raw: str) -> tuple:
    """解析 X-Update-Expected。格式错 → 400（提示重新检查），不启动下载/安装。"""
    parts = raw.split(":")
    if len(parts) != 3:
        raise errors.AppError(400, errors.INVALID_REQUEST,
                              "X-Update-Expected 格式应为 版本:摘要:长度，请重新检查更新",
                              {"header": UPDATE_EXPECTED_HEADER,
                               "nextAction": "recheck"})
    version, sha, size_text = (p.strip() for p in parts)
    if not version or not sha or not size_text:
        raise errors.AppError(400, errors.INVALID_REQUEST,
                              "X-Update-Expected 字段不能为空，请重新检查更新",
                              {"header": UPDATE_EXPECTED_HEADER, "nextAction": "recheck"})
    if not (len(sha) == 64 and all(c in "0123456789abcdef" for c in sha)):
        raise errors.AppError(400, errors.INVALID_REQUEST,
                              "X-Update-Expected 的摘要必须是 64 位小写十六进制",
                              {"header": UPDATE_EXPECTED_HEADER, "nextAction": "recheck"})
    try:
        size = int(size_text)
    except (TypeError, ValueError):
        raise errors.AppError(400, errors.INVALID_REQUEST,
                              "X-Update-Expected 的长度必须是十进制整数",
                              {"header": UPDATE_EXPECTED_HEADER, "nextAction": "recheck"})
    if size <= 0:
        raise errors.AppError(400, errors.INVALID_REQUEST,
                              "X-Update-Expected 的长度必须为正",
                              {"header": UPDATE_EXPECTED_HEADER, "nextAction": "recheck"})
    return version, sha, size


def _enforce_expected(ctx, data: dict, parsed: tuple | None = None) -> None:
    """逐项比较头与服务器重查结果。漂移/格式错都按 400，提示重新检查。

    `parsed` 可由调用方先解析好传进来（见 `_precheck_expected`），避免重复解析。
    """
    raw = _expected_header(ctx)
    if not raw:
        # 老调用没有这个头：保留原用法，始终以服务器当前有效清单为准
        return
    version, sha, size = parsed if parsed is not None else _parse_expected(raw)
    want = (version, sha.lower(), size)
    got = (str(data.get("latestVersion") or ""),
           str(data.get("sha256") or "").lower(),
           int(data.get("size") or 0))
    if want != got:
        raise errors.AppError(400, errors.INVALID_REQUEST,
                              "清单已变化，请重新检查更新后再操作",
                              {"header": UPDATE_EXPECTED_HEADER,
                               "expected": {"version": want[0], "sha256": want[1][:16] + "…",
                                            "size": want[2]},
                               "current": {"version": got[0], "sha256": got[1][:16] + "…",
                                           "size": got[2]},
                               "nextAction": "recheck"})


def _precheck_expected(ctx) -> tuple | None:
    """动网络之前先把头解析掉（纯本地、零网络）。

    为什么先解析：格式错的头无论清单内容如何都该判 400。放在 `uc.check()` 之后，
    用户会先等一轮 25 秒网络预算才拿到一个本该立刻返回的错误——白花时间还占维护门。
    返回 None 表示没有头（老调用）。
    """
    raw = _expected_header(ctx)
    if not raw:
        return None
    return _parse_expected(raw)


class _MaintenanceGate:
    """进程级**非阻塞**维护门（2.1.24 §1.3）。

    为什么需要：只有 UI 锁挡不住并发 API——两个客户端（界面 + 脚本/另一窗口）可以同时
    发起「下载」「安装」「真实清理」。这三件事都会动 <数据目录>/updates，互相踩踏会
    出现"安装拿到了被清理删掉的路径"或"下载把安装中的包改名"。

    语义：
      - 非阻塞：拿不到立刻 409 MAINTENANCE_BUSY，不排队、不等待（等待会把界面卡死）；
      - 租约式：`hold()` 返回的令牌带释放职责，异常路径由上下文管理器保证释放；
      - 安装交接成功后**持续保护**到进程退出或明确失败，避免脚本刚启动包就被清掉。
    """

    BUSY_CODE = "MAINTENANCE_BUSY"

    def __init__(self):
        self._lock = threading.Lock()
        self._owner = ""
        self._since = 0
        self._pinned = False

    def busy(self) -> dict:
        """只读探询：谁占着、占了多久。不改变状态。"""
        with self._lock:
            if not self._owner:
                return {}
            return {"action": self._owner, "since": self._since,
                    "heldMs": max(0, int(time.time() * 1000) - int(self._since or 0)),
                    "pinned": self._pinned}

    def _release_pin_if_install_settled(self) -> None:
        """pin 的解除条件（§1.3）：安装**确认失败**或已结束时释放。

        为什么需要：安装交接成功后要保护 updates 目录，否则脚本刚启动包就被清掉；
        但如果脚本起不来/退出码非 0/超时，这个保护必须让出去——否则一次失败的安装
        会让「清理」永久 409，只能重启进程才能恢复。
        判据只看 update_install 的终态（failed / done），unknown 与 installing 继续保护。
        """
        if not self._pinned:
            return
        try:
            from . import update_install as ui
            state = (ui.status() or {}).get("state") or ""
        except Exception:  # noqa: BLE001 读不到状态就继续保护（保守）
            return
        if state in ("failed", "done"):
            self.unpin(self._owner)

    def acquire(self, action: str) -> str:
        now = int(time.time() * 1000)
        self._release_pin_if_install_settled()
        with self._lock:
            if self._owner:
                raise errors.AppError(409, self.BUSY_CODE,
                                      "另一个维护动作正在进行（%s），请稍后再试" % self._owner,
                                      {"busyWith": self._owner, "action": action,
                                       "since": self._since, "nextAction": "retry_later"})
            self._owner = action
            self._since = now
            return action

    def release(self, action: str) -> None:
        with self._lock:
            if self._owner == action and not self._pinned:
                self._owner = ""
                self._since = 0

    def pin(self, action: str) -> None:
        """安装交接成功：持续保护到进程退出或确认失败（不再自动释放）。"""
        with self._lock:
            self._owner = action
            self._pinned = True
            if not self._since:
                self._since = int(time.time() * 1000)

    def unpin(self, action: str) -> None:
        with self._lock:
            if self._owner == action:
                self._pinned = False
                self._owner = ""
                self._since = 0


GATE = _MaintenanceGate()


def h_update_check(ctx, params, query, body):
    """GET /v2/update/check：只读检查有无新版（方案 §4）。

    不接收任何参数（路由层没声明 q/body，多传即 400），不下载 zip，
    不写缓存，不触发安装。网络/证书失败 503，清单不可信 502——都不是"已是最新"。
    2.1.24：查单也允许走代理（统一出站候选），预算 25 秒。
    """
    from . import update_check as uc
    return 200, uc.check(ctx.get("version") or "")


def h_update_download(ctx, params, query, body):
    """POST /v2/update/download：把清单指向的包下载到本地缓存并校验（方案 §4）。

    只接受空对象；不收 URL——地址只能来自清单，避免被当成任意下载器。
    2.1.24：可选 X-Update-Expected 头做清单一致性约束；与真实清理互斥（409 忙）。
    """
    from . import update_check as uc, update_dl as dl

    if isinstance(body, dict) and body:
        raise errors.AppError(400, errors.UNKNOWN_PARAMETER,
                              "下载接口不接受任何请求字段", {"allowed": []})
    # 先本地解析头（零网络）：格式错立刻 400，不白等一轮查单
    parsed = _precheck_expected(ctx)
    GATE.acquire("download")
    try:
        data = uc.check(ctx.get("version") or "")
        _enforce_expected(ctx, data, parsed)
        if not data.get("hasUpdate"):
            raise errors.AppError(400, errors.INVALID_REQUEST, "当前已是最新版，无需下载")
        if not data.get("eligible"):
            raise errors.AppError(400, errors.INVALID_REQUEST,
                                  "当前版本低于最低直升版本，请先分段升级",
                                  {"minVersion": data.get("minVersion")})
        out = dl.download(data["latestVersion"], data["url"], data["sha256"], data["size"])
    finally:
        GATE.release("download")
    return 200, {"version": data["latestVersion"], "path": out["path"],
                 "bytes": out["bytes"], "sha256": out["sha256"],
                 "verified": bool(out.get("verified")), "reused": bool(out.get("reused"))}


def h_update_install(ctx, params, query, body):
    """POST /v2/update/install：把**已校验**的包交给本机已登记的升级脚本。

    安全边界（方案 §4）：不执行下载包内的 ps1/bat；只认摘要匹配的安装目录内脚本；
    参数用 argv 列表；脚本独立进程存活。**这个路由绑定本机回环，界面以外不暴露安装按钮。**

    2.1.24 §1.3：改用 `update_dl.verify_cached` **只验本地文件，不再重下**。
    旧实现调用 download() 会在缓存丢失/被替换时静默重新下载——用户点了"安装"却跑了
    一遍网络下载，既慢又让失败现场难以判断。包消失、变更、脚本信任摘要不符都停。
    """
    from . import update_check as uc, update_dl as dl, update_install as ui

    if isinstance(body, dict) and body:
        raise errors.AppError(400, errors.UNKNOWN_PARAMETER,
                              "安装接口不接受任何请求字段", {"allowed": []})
    parsed = _precheck_expected(ctx)
    GATE.acquire("install")
    keep = False
    try:
        data = uc.check(ctx.get("version") or "")
        _enforce_expected(ctx, data, parsed)
        if not data.get("hasUpdate") or not data.get("eligible"):
            raise errors.AppError(400, errors.INVALID_REQUEST, "当前没有可安装的新版")
        version = data["latestVersion"]
        # 只验本地：不存在 → 400「请先下载」；不符 → 502「重新检查或下载」
        out = dl.verify_cached(version, data.get("sha256"), data.get("size"))
        if not out.get("verified"):
            raise errors.AppError(502, errors.UPDATE_MANIFEST_INVALID, "本地包校验未通过")
        result = ui.install(out["path"], version)
        # 安装交接成功：持续保护数据目录下的 updates，避免脚本刚启动包就被清理删掉
        GATE.pin("install")
        keep = True
        return 200, result
    finally:
        if not keep:
            GATE.release("install")


def h_update_status(ctx, params, query, body):
    """GET /v2/update/status：界面轮询安装进度（只读）。"""
    from . import update_install as ui
    return 200, ui.status()


# ---------------------------------------------------------------- 2.1.5 一键清理

def h_maintenance_cleanup(ctx, params, query, body):
    """POST /v2/maintenance/cleanup：清理旧日志 / 下载缓存 / 升级备份（2.1.5）。

    安全边界写在 maintenance.py 里：数据库、auth.json、owner.key、runtime.json 一律不碰；
    当天正在写的日志不删；失败逐项进 skipped，不整体失败。

    2.1.24 §1.3：**真实清理**（dryRun=false）与下载/安装互斥，走同一个进程级维护门；
    冲突按 409 忙返回。dryRun 只统计不删，不占门（否则统计期间点不了下载，体验倒挂）。
    """
    from . import maintenance
    body = body if isinstance(body, dict) else {}
    dry_run = body.get("dryRun", False)
    if dry_run is True:
        return 200, maintenance.cleanup(body)
    GATE.acquire("cleanup")
    try:
        out = maintenance.cleanup(body)
    finally:
        GATE.release("cleanup")
    return 200, out


# ---------------------------------------------------------------- 2.8 长轮询

WAIT_DEFAULT_SEC = 60
WAIT_MIN_SEC = 1
WAIT_MAX_SEC = 600
WAIT_POLL_MS = 800
# 视为终态的 outcome（规格 §2.8）
FINAL_OUTCOMES = ("completed", "failed", "unknown")


def _wait_sec(query) -> int:
    raw = (query.get("timeoutSec") or [None])[0]
    if raw is None or raw == "":
        return WAIT_DEFAULT_SEC
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        raise errors.invalid("timeoutSec 必须是整数",
                             field="timeoutSec", min=WAIT_MIN_SEC, max=WAIT_MAX_SEC)
    if value < WAIT_MIN_SEC or value > WAIT_MAX_SEC:
        raise errors.invalid("timeoutSec 必须在 %d..%d 之间" % (WAIT_MIN_SEC, WAIT_MAX_SEC),
                             field="timeoutSec", min=WAIT_MIN_SEC, max=WAIT_MAX_SEC)
    return value


def h_request_wait(ctx, params, query, body):
    """GET /v2/requests/{requestId}/wait：长轮询等投递终态（规格 §2.8）。

    并发纪律：ThreadingHTTPServer 每请求独立线程，这里只 `time.sleep`，
    **不取任何全局锁、不占用 store 的连接事务**，所以 5 个 wait 挂着时其他接口照常响应。
    """
    from . import requests as reqs

    store = ctx["store"]
    request_id = params.get("requestId") or ""
    timeout_sec = _wait_sec(query)
    # 2.1.0 / N-001 N-008：按 (requestId, 调用方) 联合取行。异主与不存在同一个 404，
    # 且必须在挂起前就判掉——否则异主请求会白挂满 60 秒才拿到同样的错误。
    caller = (ctx.get("wb_session_id") or "").strip()
    if not caller:
        raise errors.AppError(401, errors.CLIENT_AUTH_REQUIRED,
                              "缺少调用方身份：请求头 X-Wb-Session-Id")
    # 入口存在性校验抗并发瞬时读空：共享连接上 10 个 wait 同时起时，
    # 偶发 SELECT 读不到行会被误判成"请求不存在"（2.0.11 实测出现过 1/10 的 404）
    req_row = None
    for _ in range(8):
        try:
            req_row = reqs.get_for_caller(store, request_id, caller)
        except Exception:  # noqa: BLE001
            req_row = None
        if req_row:
            break
        time.sleep(0.1)
    if not req_row:
        raise errors.AppError(404, errors.REQUEST_NOT_FOUND, "请求不存在：%s" % request_id)
    started = time.time()

    def snapshot():
        # 共享连接并发下 SELECT 偶发读空/抛 sqlite 错；那是瞬时状态，不等于"请求不存在"
        row = None
        for _ in range(5):
            try:
                row = reqs.get_for_caller(store, request_id, caller)
            except Exception:  # noqa: BLE001
                row = None
            if row:
                break
            time.sleep(0.1)
        if not row:
            return None
        evidence = reqs.evidence_get(store, request_id)
        coverage = "unavailable"
        try:
            obs = service.observe(store, row)
            evidence = obs.get("evidence") or evidence
            coverage = obs.get("coverage") or coverage
            row = reqs.get_for_caller(store, request_id, caller)
        except errors.AppError:
            coverage = "unavailable"
        data = {"request": reqs.public(row, evidence),
                "evidence": evidence, "coverage": coverage}
        return data, (row.get("outcome") or "pending")

    deadline = started + timeout_sec
    timed_out = True
    data = None
    while True:
        got = snapshot()
        if got is None:
            # 入口已 require 过，确认存在；这里读空是并发瞬时状态，继续等到超时再判
            if time.time() < deadline:
                time.sleep(WAIT_POLL_MS / 1000.0)
                continue
            raise errors.AppError(404, errors.REQUEST_NOT_FOUND,
                                  "请求不存在：%s" % request_id)
        data, outcome = got
        if outcome in FINAL_OUTCOMES:
            timed_out = False
            break
        if time.time() >= deadline:
            timed_out = True
            break
        # 只 sleep，不持锁；单次 sleep 不超过剩余时间
        remain = max(0.0, deadline - time.time())
        time.sleep(min(WAIT_POLL_MS / 1000.0, remain))
    data["waitedMs"] = int((time.time() - started) * 1000)
    data["timedOut"] = bool(timed_out)
    return 200, data


HANDLERS.update(_register())
