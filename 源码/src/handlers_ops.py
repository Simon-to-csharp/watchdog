# -*- coding: utf-8 -*-
# 管什么：2.0.7 新增 10 个接口的入参校验与响应组装（meta/logs/selftest/requests/peek/cancel/title/lifecycle/operation/openapi）。
# 不管什么：不做路由匹配与鉴权（server 按 routes 声明的 auth 档位执行）、不直接发 DSH RPC（经 ops/service）、不生成契约（contract）。
"""新增接口处理器：规格 §Q2/Q3/Q4/Q5/Q6/Q8/Q9/Q10/Q11。"""

from __future__ import annotations

import os

from . import boot, caps, contract, errors, history, logx, ops, paths, routes, selftest, service, store as st


# ---------- 入参助手 ----------

def _qstr(query, key):
    raw = (query or {}).get(key)
    if isinstance(raw, list):
        raw = raw[0] if raw else None
    if raw is None:
        return None
    text = str(raw).strip()
    return text or None


def _obj(body):
    if body is None:
        return {}
    if not isinstance(body, dict):
        raise errors.invalid("请求体必须是 JSON 对象")
    return body


def _req_str(body, name):
    raw = body.get(name)
    if not isinstance(raw, str) or not raw.strip():
        raise errors.invalid("缺少必填字段 %s" % name, field=name)
    return raw.strip()


def _req_int(body, name):
    raw = body.get(name)
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise errors.invalid("字段 %s 必须是整数" % name, field=name)
    return raw


def _opt_int(body, name):
    if name not in body or body.get(name) is None:
        return None
    return _req_int(body, name)


def _filter_int(query, key, lo, hi):
    raw = _qstr(query, key)
    if raw is None:
        return None
    try:
        value = int(raw)
    except ValueError:
        raise errors.AppError(400, "INVALID_FILTER", "查询参数 %s 必须是整数" % key,
                              details={"filter": key})
    if value < lo or value > hi:
        raise errors.AppError(400, "INVALID_FILTER",
                              "查询参数 %s 必须在 %d..%d 之间" % (key, lo, hi),
                              details={"filter": key, "min": lo, "max": hi})
    return value


def _flag01(query, key):
    """includeUnassigned=0|1（规格 §3.3）。非法值 400 INVALID_REQUEST，details 给 allowed。"""
    raw = _qstr(query, key)
    if raw is None:
        return False
    if raw not in ("0", "1"):
        raise errors.invalid("查询参数 %s 只接受 0 或 1" % key,
                             field=key, allowed=[0, 1])
    return raw == "1"


# ---------- Q4 元信息 ----------

def h_meta(ctx, params, query, body):
    # 2.0.9 / 规格 §3.7：本接口在路由表里改为 auth="session"，缺头由 server 统一返回
    # 401 CLIENT_AUTH_REQUIRED（旧版这里自己判 400，与 /v2/logs 的 401 不一致）。
    store = ctx["store"]
    version = ctx.get("version") or "0.0.0"
    dsh = service.dsh_status(store)
    meta = boot.build_meta(version) or {}
    out = {
        "product": routes.PRODUCT,
        "version": version,
        "protocolVersion": routes.PROTOCOL_VERSION,
        "buildTimeUtc": meta.get("buildTimeUtc"),
        "buildId": meta.get("buildId"),
        "bootId": boot.boot_id(),
        "startedAt": boot.started_at(),
        "bindHost": "127.0.0.1",
        "port": int(ctx.get("port") or 0),
        "dataDir": os.path.abspath(paths.data_dir()),
        "logDir": os.path.abspath(paths.logs_dir()),
        "todayLogPath": os.path.abspath(logx.log_path()),
        "dbSchemaVersion": int(st.SCHEMA_VERSION),
        "dsh": {"instanceId": dsh.get("instanceId"),
                "connectionState": dsh.get("state"),
                "lastVerifiedAt": dsh.get("lastOkAt")},
        "lastSelftest": selftest.last_result(),
        "instancesMode": "multi" if caps.MULTI_INSTANCE else "single",
        "capabilities": caps.public(),
        "contractUrl": routes.CONTRACT_URL,
    }
    # sourceBuild 恒在：true=源码运行或包内元数据缺失，false=打包版且有 buildinfo.json
    out["sourceBuild"] = bool(meta.get("sourceBuild"))
    if meta.get("versionMismatch"):
        out["builtVersion"] = meta.get("builtVersion")
    return 200, out


# ---------- Q6 日志读取 ----------

def h_logs(ctx, params, query, body):
    tail = _filter_int(query, "tail", 1, 500)
    level = _qstr(query, "level")
    if level is not None:
        level = level.upper()
        if level not in ("INFO", "WARN", "ERROR"):
            raise errors.AppError(400, "INVALID_FILTER", "level 只能是 INFO/WARN/ERROR",
                                  details={"filter": "level",
                                           "allowed": ["INFO", "WARN", "ERROR"]})
    event = _qstr(query, "event")
    since = _qstr(query, "since")
    cursor = _qstr(query, "cursor")
    try:
        return 200, logx.read(tail=tail or 100, event=event, level=level,
                              since=since, cursor=cursor)
    except errors.AppError as exc:
        raise _as_filter(exc)


# ---------- Q5 请求历史 ----------

def h_requests(ctx, params, query, body):
    wb_session_id = ctx["wb_session_id"]
    return 200, history.list_requests(
        ctx["store"], wb_session_id,
        instance_id=_qstr(query, "instanceId"),
        dsh_session_id=_qstr(query, "dshSessionId"),
        send_state=_qstr(query, "sendState"),
        caller=_qstr(query, "caller"),
        since=_qstr(query, "from"),
        until=_qstr(query, "until"),
        limit=_qstr(query, "limit"),
        cursor=_qstr(query, "cursor"))


# ---------- Q2 收件箱只读窥视 ----------

def h_inbox_peek(ctx, params, query, body):
    return 200, history.peek(
        ctx["store"], ctx["wb_session_id"],
        state=_qstr(query, "state"),
        limit=_qstr(query, "limit"),
        cursor=_qstr(query, "cursor"),
        include_unassigned=_flag01(query, "includeUnassigned"))


# ---------- Q8 自检 ----------

def h_selftest(ctx, params, query, body):
    payload = _obj(body)
    checks = payload.get("checks")
    return 200, selftest.run(ctx["store"], ctx, checks)


# ---------- Q3 取消本轮 ----------

def h_session_cancel(ctx, params, query, body):
    payload = _obj(body)
    status, data = ops.cancel(
        ctx["store"], ctx["wb_session_id"],
        _req_str(payload, "instanceId"),
        _req_str(payload, "dshSessionId"),
        _req_str(payload, "leaseId"),
        _req_int(payload, "generation"),
        _req_str(payload, "operationId"),
        expected_turn=_opt_int(payload, "expectedTurn"))
    return status, data


# ---------- Q11 改标题 ----------

def h_session_title(ctx, params, query, body):
    payload = _obj(body)
    status, data = ops.rename(
        ctx["store"], ctx["wb_session_id"],
        _req_str(payload, "instanceId"),
        _req_str(payload, "dshSessionId"),
        _req_str(payload, "leaseId"),
        _req_int(payload, "generation"),
        _req_str(payload, "operationId"),
        _req_str(payload, "title"))
    return status, data


# ---------- Q10 生命周期 ----------

def h_lifecycle(ctx, params, query, body):
    payload = _obj(body)
    status, data = ops.lifecycle(
        ctx["store"], ctx["wb_session_id"],
        _req_str(payload, "operationId"),
        _req_str(payload, "expectedBootId"),
        _req_str(payload, "action"),
        ctx)
    return status, data


def h_operation(ctx, params, query, body):
    operation_id = (params or {}).get("operationId") or ""
    status, data = ops.operation_public(ctx["store"], ctx["wb_session_id"], operation_id)
    return status, data


# ---------- Q9 契约 ----------

def h_openapi(ctx, params, query, body):
    return 200, contract.document(ctx.get("version")), True


HANDLERS = {
    "h_meta": h_meta,
    "h_logs": h_logs,
    "h_requests": h_requests,
    "h_inbox_peek": h_inbox_peek,
    "h_selftest": h_selftest,
    "h_session_cancel": h_session_cancel,
    "h_session_title": h_session_title,
    "h_lifecycle": h_lifecycle,
    "h_operation": h_operation,
    "h_openapi": h_openapi,
}
