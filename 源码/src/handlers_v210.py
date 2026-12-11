# -*- coding: utf-8 -*-
# 管什么：2.0.10 新增接口的入参校验与响应组装（health / target / admin version / admin backup / wait）。
# 不管什么：不做路由匹配与鉴权（server 按 routes 声明执行）、不发 DSH RPC 之外的业务逻辑（经 service）。
"""2.0.10 新增处理器。"""

from __future__ import annotations

import os
import shutil
import sqlite3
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

def h_update_check(ctx, params, query, body):
    """GET /v2/update/check：只读检查有无新版（方案 §4）。

    不接收任何参数（路由层没声明 q/body，多传即 400），不下载 zip，
    不写缓存，不触发安装。网络/证书失败 503，清单不可信 502——都不是"已是最新"。
    """
    from . import update_check as uc
    return 200, uc.check(ctx.get("version") or "")


def h_update_download(ctx, params, query, body):
    """POST /v2/update/download：把清单指向的包下载到本地缓存并校验（方案 §4）。

    只接受空对象；不收 URL——地址只能来自清单，避免被当成任意下载器。
    """
    from . import update_check as uc, update_dl as dl

    if isinstance(body, dict) and body:
        raise errors.AppError(400, errors.UNKNOWN_PARAMETER,
                              "下载接口不接受任何请求字段", {"allowed": []})
    data = uc.check(ctx.get("version") or "")
    if not data.get("hasUpdate"):
        raise errors.AppError(400, errors.INVALID_REQUEST, "当前已是最新版，无需下载")
    if not data.get("eligible"):
        raise errors.AppError(400, errors.INVALID_REQUEST,
                              "当前版本低于最低直升版本，请先分段升级",
                              {"minVersion": data.get("minVersion")})
    out = dl.download(data["latestVersion"], data["url"], data["sha256"], data["size"])
    return 200, {"version": data["latestVersion"], "path": out["path"],
                 "bytes": out["bytes"], "sha256": out["sha256"],
                 "verified": bool(out.get("verified")), "reused": bool(out.get("reused"))}


def h_update_install(ctx, params, query, body):
    """POST /v2/update/install：把**已校验**的包交给本机已登记的升级脚本。

    安全边界（方案 §4）：不执行下载包内的 ps1/bat；只认摘要匹配的安装目录内脚本；
    参数用 argv 列表；脚本独立进程存活。**这个路由绑定本机回环，界面以外不暴露安装按钮。**
    """
    from . import update_check as uc, update_dl as dl, update_install as ui

    if isinstance(body, dict) and body:
        raise errors.AppError(400, errors.UNKNOWN_PARAMETER,
                              "安装接口不接受任何请求字段", {"allowed": []})
    data = uc.check(ctx.get("version") or "")
    if not data.get("hasUpdate") or not data.get("eligible"):
        raise errors.AppError(400, errors.INVALID_REQUEST, "当前没有可安装的新版")
    version = data["latestVersion"]
    path = dl.target_path(version)
    if not os.path.isfile(path):
        raise errors.AppError(400, errors.INVALID_REQUEST,
                              "本地没有已下载并校验的包，请先下载", {"version": version})
    # 再次核验同一文件（防止下载后被替换）
    out = dl.download(version, data["url"], data["sha256"], data["size"])
    if not out.get("verified"):
        raise errors.AppError(502, errors.UPDATE_MANIFEST_INVALID, "本地包校验未通过")
    return 200, ui.install(path, version)


def h_update_status(ctx, params, query, body):
    """GET /v2/update/status：界面轮询安装进度（只读）。"""
    from . import update_install as ui
    return 200, ui.status()


# ---------------------------------------------------------------- 2.1.5 一键清理

def h_maintenance_cleanup(ctx, params, query, body):
    """POST /v2/maintenance/cleanup：清理旧日志 / 下载缓存 / 升级备份（2.1.5）。

    安全边界写在 maintenance.py 里：数据库、auth.json、owner.key、runtime.json 一律不碰；
    当天正在写的日志不删；失败逐项进 skipped，不整体失败。
    """
    from . import maintenance
    return 200, maintenance.cleanup(body)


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
