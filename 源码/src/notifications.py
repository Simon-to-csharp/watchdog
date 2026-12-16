# -*- coding: utf-8 -*-
# 管什么：2.1.22 恢复链（#9 #10）——待通知清单、有限观测推进、ACK 确认。
# 不管什么：不做 HTTP 传输、不重发上游、不判断业务任务合格、不复制第二套终态。

from __future__ import annotations

import base64
import json
import time

from . import errors, logx, requests as reqs, service, store as st

TERMINAL = (reqs.OUTCOME_COMPLETED, reqs.OUTCOME_FAILED)


def _encode_cursor(created_at: int, request_id: str) -> str:
    raw = json.dumps([int(created_at), request_id], ensure_ascii=False,
                     separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(cursor: str | None):
    if not cursor:
        return None
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        val = json.loads(raw.decode("utf-8"))
        if (not isinstance(val, list) or len(val) != 2
                or not isinstance(val[0], int) or not isinstance(val[1], str)
                or not val[1]):
            raise ValueError("bad cursor shape")
        return int(val[0]), val[1]
    except Exception:  # noqa: BLE001
        raise errors.AppError(400, errors.INVALID_CURSOR, "cursor 无效")


def _counts_conn(conn, wb_session_id: str) -> tuple[int, int]:
    row = conn.execute(
        "SELECT COUNT(*) AS total, "
        "SUM(CASE WHEN r.outcome IN ('completed','failed') THEN 0 ELSE 1 END) AS inflight "
        "FROM pending_notify p JOIN request r ON r.request_id=p.request_id "
        "WHERE p.wb_session_id=? AND p.acked_at IS NULL",
        (wb_session_id,)).fetchone()
    return int(row["total"] or 0), int(row["inflight"] or 0)


def _item(row) -> dict:
    return {
        "requestId": row["request_id"],
        "clientMessageId": row["client_message_id"],
        "instanceId": row["instance_id"],
        "dshSessionId": row["dsh_session_id"],
        "workspaceId": row["workspace_id"],
        "dshPromptRequestId": row["dsh_prompt_request_id"],
        "sendState": row["send_state"],
        "outcome": row["outcome"],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
        "acceptedAt": row["accepted_at"],
        "failedAt": row["failed_at"],
        "failureCode": row["failure_code"],
        "upstreamError": row["upstream_error"],
        "resultLocator": {
            "requestId": row["request_id"],
            "instanceId": row["instance_id"],
            "dshSessionId": row["dsh_session_id"],
            "dshPromptRequestId": row["dsh_prompt_request_id"],
        },
    }


def _terminal_page_conn(conn, wb_session_id: str, limit: int, cursor: str | None):
    after = _decode_cursor(cursor)
    sql = (
        "SELECT p.request_id, p.wb_session_id, p.acked_at, p.last_observe_at, "
        "p.observe_attempts, r.client_message_id, r.instance_id, r.dsh_session_id, "
        "r.workspace_id, r.dsh_prompt_request_id, r.send_state, r.outcome, "
        "r.created_at, r.updated_at, r.accepted_at, r.failed_at, r.failure_code, "
        "r.upstream_error "
        "FROM pending_notify p JOIN request r ON r.request_id=p.request_id "
        "WHERE p.wb_session_id=? AND p.acked_at IS NULL "
        "AND r.outcome IN ('completed','failed') "
    )
    args = [wb_session_id]
    if after is not None:
        sql += "AND (r.created_at > ? OR (r.created_at = ? AND p.request_id > ?)) "
        args.extend([after[0], after[0], after[1]])
    sql += "ORDER BY r.created_at ASC, p.request_id ASC LIMIT ?"
    args.append(int(limit) + 1)
    rows = conn.execute(sql, args).fetchall()
    has_more = len(rows) > limit
    rows = rows[:limit]
    items = [_item(r) for r in rows]
    next_cursor = None
    if has_more and rows:
        next_cursor = _encode_cursor(rows[-1]["created_at"], rows[-1]["request_id"])
    return items, has_more, next_cursor


def _observe_candidates(store: st.Store, wb_session_id: str, limit: int) -> list:
    rows = store.conn.execute(
        "SELECT p.request_id FROM pending_notify p JOIN request r ON r.request_id=p.request_id "
        "WHERE p.wb_session_id=? AND p.acked_at IS NULL "
        "AND r.outcome NOT IN ('completed','failed') "
        "ORDER BY (p.last_observe_at IS NOT NULL) ASC, "
        "COALESCE(p.last_observe_at,0) ASC, r.created_at ASC, p.request_id ASC LIMIT ?",
        (wb_session_id, int(limit))).fetchall()
    return [r["request_id"] for r in rows]


def _mark_attempt(store: st.Store, wb_session_id: str, request_id: str) -> None:
    """记录观测尝试（小事务、网络调用之外）。"""
    with store.tx() as c:
        c.execute(
            "UPDATE pending_notify SET last_observe_at=?, observe_attempts=observe_attempts+1 "
            "WHERE request_id=? AND wb_session_id=? AND acked_at IS NULL",
            (st.now_ms(), request_id, wb_session_id))


def pending(store: st.Store, wb_session_id: str, limit: int = 20,
            cursor: str | None = None, observe: bool = True,
            observe_limit: int = 5, observe_budget_ms: int = 1500) -> dict:
    """列本身份未确认终态，并按预算分批推进在途项。"""
    if not wb_session_id:
        raise errors.AppError(401, errors.CLIENT_AUTH_REQUIRED,
                              "缺少调用方身份：请求头 X-Wb-Session-Id")
    observed = 0
    success = 0
    incomplete = 0
    failed = 0
    obs_errors: list = []
    budget_exhausted = False
    inflight_before = 0

    if observe:
        deadline = time.monotonic() + max(0.05, float(observe_budget_ms) / 1000.0)
        _unacked_before, inflight_before = _counts_conn(store.conn, wb_session_id)
        candidates = _observe_candidates(store, wb_session_id, observe_limit) \
            if inflight_before else []
        for rid in candidates:
            if observed >= observe_limit:
                break
            if time.monotonic() >= deadline:
                budget_exhausted = True
                break
            row = reqs.get(store, rid)
            if (not row or row.get("wb_session_id") != wb_session_id
                    or row.get("outcome") in TERMINAL):
                continue
            # 先记尝试再调网络：网络调用完全在写事务之外。
            _mark_attempt(store, wb_session_id, rid)
            observed += 1
            try:
                res = service.observe(store, row, deadline=deadline)
                if time.monotonic() >= deadline:
                    budget_exhausted = True
                cov = (res or {}).get("coverage")
                if cov == "unavailable":
                    failed += 1
                    obs_errors.append({"requestId": rid, "code": "OBSERVATION_UNAVAILABLE"})
                elif cov == "partial":
                    incomplete += 1
                else:
                    success += 1
            except errors.AppError as e:
                failed += 1
                obs_errors.append({"requestId": rid, "code": e.code})
            except Exception:  # noqa: BLE001 单个观测异常不拖垮清单
                failed += 1
                obs_errors.append({"requestId": rid, "code": "INTERNAL_ERROR"})

    # 计数与页面必须来自同一一致性快照；网络观测已在此事务之外完成。
    with store.tx() as c:
        unacked, inflight = _counts_conn(c, wb_session_id)
        items, has_more, next_cursor = _terminal_page_conn(c, wb_session_id, limit, cursor)

    if not observe:
        coverage = "skipped"
    elif inflight == 0:
        coverage = "complete"
    elif observed == 0:
        coverage = "partial"
    elif success == 0 and failed == observed:
        coverage = "unavailable"
    elif failed > 0 or incomplete > 0 or budget_exhausted or observed < inflight_before:
        coverage = "partial"
    else:
        coverage = "complete"

    all_clear = (unacked == 0 and not items and not has_more and inflight == 0
                 and coverage in ("complete", "skipped"))
    return {
        "observedAt": st.now_ms(),
        "items": items,
        "inflightCount": inflight,
        "unackedCount": unacked,
        "observedCount": observed,
        "observationCoverage": coverage,
        "observationErrors": obs_errors,
        "hasMore": has_more,
        "nextCursor": next_cursor,
        "allClear": all_clear,
    }


def ack(store: st.Store, request_id: str, wb_session_id: str) -> dict:
    """确认本人终态通知；acked_at 只允许 NULL → 时间戳，重复确认幂等。"""
    if not wb_session_id:
        raise errors.AppError(401, errors.CLIENT_AUTH_REQUIRED,
                              "缺少调用方身份：请求头 X-Wb-Session-Id")
    ts = st.now_ms()
    with store.tx() as c:
        row = c.execute(
            "SELECT p.request_id, p.wb_session_id, p.acked_at, r.outcome "
            "FROM pending_notify p JOIN request r ON r.request_id=p.request_id "
            "WHERE p.request_id=? AND p.wb_session_id=?",
            (request_id, wb_session_id)).fetchone()
        if row is None:
            # 异主与不存在不可区分
            raise errors.AppError(404, errors.REQUEST_NOT_FOUND,
                                  "请求不存在：%s" % request_id)
        already = row["acked_at"] is not None
        if already:
            # 重复确认先幂等返回，不再被终态判断拦住
            acked_at = row["acked_at"]
            outcome = row["outcome"]
        else:
            if row["outcome"] not in TERMINAL:
                raise errors.AppError(409, errors.NOTIFICATION_NOT_READY,
                                      "请求尚未终态，暂不能确认",
                                      {"requestId": request_id, "outcome": row["outcome"]})
            c.execute(
                "UPDATE pending_notify SET acked_at=? "
                "WHERE request_id=? AND wb_session_id=? AND acked_at IS NULL",
                (ts, request_id, wb_session_id))
            acked_at = ts
            outcome = row["outcome"]
    logx.log("notification.ack", "通知已确认", req=request_id, alreadyAcked=already,
             outcome=outcome)
    return {"requestId": request_id, "outcome": outcome,
            "ackedAt": acked_at, "alreadyAcked": already}
