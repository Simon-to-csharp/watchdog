# -*- coding: utf-8 -*-
# 管什么：投递失败的通知链路 —— 失败通知表落库、向调用方收件箱写 request-failed 系统留言、
#         给 /v2/state 供 recentFailures。
# 不管什么：不判断投递是否成功（requests/evidence 负责）、不发 HTTP、不做重试。
"""失败通知（规格 §3.2：inbox 系统留言 + state.recentFailures）。"""

from __future__ import annotations

from . import errors, inbox as inbx, logx, store as st

NOTICE_LIMIT = 20
NOTICE_TYPE = "request-failed"
NOTICE_TEXT_MAX = 300
CODE_MAX = 64


def notices_max_code() -> int:
    return CODE_MAX


def _clip(text: str) -> str:
    """系统留言里的上游原文只留前缀（留言本身要短，全文在 /v2/requests 里）。"""
    body = (text or "").strip()
    return body[:NOTICE_TEXT_MAX] if len(body) > NOTICE_TEXT_MAX else body


def recent_failures(store: st.Store, wb_session_id: str, limit: int = NOTICE_LIMIT) -> list:
    """最近 N 条当前调用方的失败通知。

    2.0.9 修复：除稳定字段外，message 里带**上游原文**（从 request.upstream_error 回读，
    通知表自己也留一份），调用方不用再逐条查 /v2/requests 才知道为什么失败。
    """
    rows = store.conn.execute(
        "SELECT n.request_id, n.error_code, n.failed_at, n.message,"
        "       r.upstream_error, r.failure_code"
        " FROM request_failure_notice n LEFT JOIN request r ON r.request_id = n.request_id"
        " WHERE n.wb_session_id=? ORDER BY n.failed_at DESC LIMIT ?",
        (wb_session_id, int(limit))).fetchall()
    out = []
    for row in rows:
        detail = row["upstream_error"] or row["message"] or ""
        out.append({"requestId": row["request_id"],
                    "outcome": "failed",
                    "errorCode": row["failure_code"] or row["error_code"],
                    "failedAt": row["failed_at"],
                    # message 给的是「为什么失败」的真值（上游原文前缀），不是一句「失败了」
                    "message": detail[:500] if isinstance(detail, str) else detail,
                    "upstreamError": row["upstream_error"]})
    return out


def record(store: st.Store, request: dict, error_code: str, message: str,
           detail: str | None = None) -> dict | None:
    """一次失败只通知一次（request_id 是主键），并写一条系统留言进调用方收件箱。

    幂等：同一 requestId 重复调用不会重复投留言。
    返回通知行；已在库里的直接回原行。

    2.0.9 修复（WD-014 后半）：通知必须带上真实错误内容，不能只说「失败了」。
      error_code —— 稳定错误码（如 PI_AI_ERROR）
      message    —— 给调用方看的简短结论（来自上游 error.message 的前若干字符）
      detail     —— 上游原文（已截断），写进 state.recentFailures 的 message 字段
    """
    rid = request["request_id"]
    wb = request["wb_session_id"]
    code = (error_code or "DELIVERY_FAILED").strip()[:notices_max_code()]
    body_text = (detail or message or "").strip()
    # 系统留言正文：错误码 + requestId + 上游原文前缀（调用方不用再查一次请求详情）
    text = "投递失败：%s（requestId=%s）" % (code, rid)
    if body_text:
        text += "。上游原文：%s" % _clip(body_text)
    text += "。详情 GET /v2/requests/%s" % rid
    existing = store.conn.execute(
        "SELECT * FROM request_failure_notice WHERE request_id=?", (rid,)).fetchone()
    if existing is not None:
        return dict(existing)

    ts = st.now_ms()
    notice_id = None
    try:
        msg, created = inbx.post(store, sender_key="watchdog",
                                 client_message_id="failure:" + rid, text=text,
                                 recipient_wb_session_id=wb, related_request_id=rid,
                                 msg_type=NOTICE_TYPE)
        notice_id = msg["message_id"]
    except errors.AppError as exc:  # 留言写失败不能让投递失败本身变成 500
        logx.log("failure.notice", "系统留言写入失败", level="WARN", req=rid, code=exc.code)
    except Exception:  # noqa: BLE001
        logx.log("failure.notice", "系统留言写入异常", level="WARN", req=rid)

    store.conn.execute(
        "INSERT OR IGNORE INTO request_failure_notice(request_id,wb_session_id,error_code,"
        "failed_at,message,notice_message_id,created_at) VALUES(?,?,?,?,?,?,?)",
        (rid, wb, code, ts, text, notice_id, ts))
    store.conn.commit()
    logx.log("failure.notice", "已记失败通知", req=rid, code=code, notice=notice_id)
    row = store.conn.execute(
        "SELECT * FROM request_failure_notice WHERE request_id=?", (rid,)).fetchone()
    return dict(row) if row else None
