# -*- coding: utf-8 -*-
# 管什么：cancel/rename/lifecycle 三个控制动作的编排 —— 租约归属/代次校验、幂等落账、
#         上游回执、alreadyIdle 与 501 归类、shutdown/restart 的回执后通知主循环。
# 不管什么：不解析 HTTP、不生成 OpenAPI、不自检、不处理日志与历史查询。
"""控制动作编排（规格 Q3 / Q11 / Q10）。"""

from __future__ import annotations

import json

from . import boot, control, dsh_read, errors, leases, logx, service

TITLE_MAX = 128
LIFECYCLE_ACTIONS = ("shutdown", "restart")


def _replay(row, default_status: int):
    """同键同载荷重放：原样回首次结果（含原状态码）。"""
    try:
        result = json.loads(row["result"]) if row["result"] else {}
    except ValueError:
        result = {}
    status = result.pop("_status", default_status) if isinstance(result, dict) else default_status
    return status, result


def _turn_of(state: dict):
    """从 session/state 里取当前轮次号（优先 raw.turn，退 cursor）。"""
    raw = (state or {}).get("raw") or {}
    for key in ("turn", "turnId", "currentTurn"):
        value = raw.get(key)
        if isinstance(value, int):
            return value
    cursor = raw.get("cursor")
    if isinstance(cursor, int):
        return cursor
    return None


def _attach_gateway(store, instance_id: str):
    """取网关；DSH 未附着（未配置/无凭据/离线）→404 SESSION_NOT_ATTACHED，且不动租约。"""
    try:
        return service.gateway(store, instance_id)
    except errors.AppError as e:
        if e.code in (errors.DSH_UNCONFIGURED, errors.DSH_AUTH_REQUIRED, errors.DSH_OFFLINE):
            raise errors.AppError(404, errors.SESSION_NOT_ATTACHED,
                                  "DSH 当前未附着，控制动作未发出",
                                  {"reason": e.code, "retryable": True})
        raise


def _lease_guard(store, wb_session_id: str, lease_id: str, dsh_session_id: str, generation: int) -> dict:
    """租约归属/代次校验（规格 Q3：归属不符 403、旧代 409）。"""
    lease = leases.require(store, lease_id)
    if lease.get("wb_session_id") != wb_session_id:
        raise errors.AppError(403, errors.ACCESS_DENIED,
                              "该租约属于其它 WorkBuddy 会话", {"leaseId": lease_id})
    if lease.get("dsh_session_id") != dsh_session_id:
        raise errors.AppError(403, errors.ACCESS_DENIED,
                              "该租约与 dshSessionId 不匹配",
                              {"leaseId": lease_id})
    if int(lease.get("generation") or 0) != int(generation):
        raise errors.AppError(409, errors.STALE_GENERATION,
                              "租约代次过期",
                              {"leaseGeneration": lease.get("generation"),
                               "requestedGeneration": generation})
    return lease


def cancel(store, wb_session_id: str, instance_id: str, dsh_session_id: str, lease_id: str,
           generation: int, operation_id: str, expected_turn=None):
    """取消当前运行中的一轮（POST /v2/session/cancel）。"""
    _lease_guard(store, wb_session_id, lease_id, dsh_session_id, generation)
    payload = {"instanceId": instance_id, "dshSessionId": dsh_session_id,
               "leaseId": lease_id, "generation": int(generation),
               "expectedTurn": expected_turn}
    row, created = control.begin(store, wb_session_id, operation_id, control.KIND_CANCEL,
                                 payload, target=dsh_session_id, generation=int(generation),
                                 boot_id=boot.boot_id())
    if not created:
        return _replay(row, 202)
    logx.log("session.cancel.request", operationId=operation_id, dshSessionId=dsh_session_id,
             leaseId=lease_id, generation=int(generation))
    try:
        gw = _attach_gateway(store, instance_id)
        state = dsh_read.normalize_state(gw.session_state(dsh_session_id))
    except errors.AppError as e:
        control.finish(store, wb_session_id, operation_id, control.STATE_FAILED,
                       {"lastError": e.code, "_status": e.http})
        raise
    observed = _turn_of(state)
    if expected_turn is not None and observed is not None and int(expected_turn) != int(observed):
        control.finish(store, wb_session_id, operation_id, control.STATE_FAILED,
                       {"lastError": errors.STALE_TURN, "observedTurn": observed,
                        "_status": 409})
        raise errors.AppError(409, errors.STALE_TURN, "轮次已变化，取消未发出",
                              {"expectedTurn": expected_turn, "observedTurn": observed})
    if not state.get("running"):
        result = {"operationId": operation_id, "outcome": "alreadyIdle",
                  "observedTurn": None}
        control.finish(store, wb_session_id, operation_id, control.STATE_COMPLETED,
                       dict(result, _status=200))
        logx.log("session.cancel.idle", operationId=operation_id, outcome="alreadyIdle",
                 dshSessionId=dsh_session_id)
        return 200, result
    try:
        receipt = gw.session_cancel(dsh_session_id)
    except errors.AppError as e:
        state_name = (control.STATE_UNKNOWN
                      if e.code in (errors.DSH_OFFLINE, errors.DELIVERY_UNKNOWN)
                      else control.STATE_FAILED)
        control.finish(store, wb_session_id, operation_id, state_name,
                       {"lastError": e.code, "requestedTurn": observed,
                        "_status": 504 if state_name == control.STATE_UNKNOWN else e.http})
        raise
    result = {"operationId": operation_id, "outcome": "accepted",
              "requestedTurn": observed,
              "upstreamReceipt": {"accepted": bool(receipt.get("accepted")),
                                  "rpcId": receipt.get("rpcId")}}
    control.finish(store, wb_session_id, operation_id, control.STATE_COMPLETED,
                   dict(result, _status=202))
    logx.log("session.cancel.accepted", operationId=operation_id, dshSessionId=dsh_session_id,
             leaseId=lease_id, seq=observed, state="accepted")
    return 202, result


def normalize_title(raw) -> str:
    """标题规约（规格 Q11）：去首尾空白、非空单行、≤128 码点。"""
    if not isinstance(raw, str):
        raise errors.invalid("title 必须是字符串", field="title")
    title = raw.strip()
    if not title:
        raise errors.invalid("title 不能为空", field="title")
    if "\n" in title or "\r" in title:
        raise errors.invalid("title 必须是单行", field="title")
    if len(title) > TITLE_MAX:
        raise errors.invalid("title 超过 128 个字符", field="title", limit=TITLE_MAX)
    return title


def rename(store, wb_session_id: str, instance_id: str, dsh_session_id: str, lease_id: str,
           generation: int, operation_id: str, title):
    """改会话标题（PATCH /v2/session/title）。"""
    clean = normalize_title(title)
    _lease_guard(store, wb_session_id, lease_id, dsh_session_id, generation)
    payload = {"instanceId": instance_id, "dshSessionId": dsh_session_id,
               "leaseId": lease_id, "generation": int(generation), "title": clean}
    row, created = control.begin(store, wb_session_id, operation_id, control.KIND_RENAME,
                                 payload, target=dsh_session_id, generation=int(generation),
                                 boot_id=boot.boot_id())
    if not created:
        return _replay(row, 200)
    try:
        gw = _attach_gateway(store, instance_id)
        value = gw.session_rename(dsh_session_id, clean)
    except errors.AppError as e:
        control.finish(store, wb_session_id, operation_id, control.STATE_FAILED,
                       {"lastError": e.code, "_status": e.http})
        raise
    result = {"operationId": operation_id, "dshSessionId": dsh_session_id,
              "title": value.get("title") or clean, "seq": value.get("seq")}
    control.finish(store, wb_session_id, operation_id, control.STATE_COMPLETED,
                   dict(result, _status=200))
    logx.log("session.title.updated", operationId=operation_id, dshSessionId=dsh_session_id,
             leaseId=lease_id, title=result["title"])
    return 200, result


def lifecycle(store, wb_session_id: str, operation_id: str, expected_boot_id: str,
              action: str, ctx: dict):
    """shutdown / restart（POST /v2/admin/lifecycle）：先落账，回执送出后通知主循环。"""
    if action not in LIFECYCLE_ACTIONS:
        raise errors.invalid("action 只支持 shutdown / restart（不支持 changePort）",
                             field="action")
    if not expected_boot_id:
        raise errors.invalid("expectedBootId 必填", field="expectedBootId")
    current = boot.boot_id()
    if expected_boot_id != current:
        raise errors.AppError(409, errors.STALE_INSTANCE, "bootId 不匹配",
                              {"expectedBootId": expected_boot_id, "bootId": current})
    payload = {"operationId": operation_id, "expectedBootId": expected_boot_id,
               "action": action}
    row, created = control.begin(store, wb_session_id, operation_id, control.KIND_LIFECYCLE,
                                 payload, boot_id=current)
    if not created:
        return _replay(row, 202)
    result = {"operationId": operation_id, "bootId": current, "state": "accepted",
              "action": action}
    control.finish(store, wb_session_id, operation_id, control.STATE_ACCEPTED,
                   dict(result, _status=202))
    logx.log("lifecycle.accepted", operationId=operation_id, action=action, host=current)
    server = ctx.get("server")
    if server is not None:
        def _after():
            server.request_exit(restart=(action == "restart"))
        ctx["_after"] = _after
    return 202, result


def operation_public(store, wb_session_id: str, operation_id: str):
    """GET /v2/admin/operations/{operationId}：只查自己的（他人/未知一律 404）。"""
    row = control.get(store, wb_session_id, operation_id)
    if row is None:
        raise errors.AppError(404, errors.REQUEST_NOT_FOUND, "操作不存在",
                              {"operationId": operation_id})
    return 200, control.public(row)