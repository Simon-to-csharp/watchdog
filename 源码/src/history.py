# -*- coding: utf-8 -*-
# 管什么：只读历史查询——收件箱预览（peek）与请求历史（requests）的键集分页、游标编解码与防篡改绑定。
# 不管什么：不做写入、不改状态、不回收过期消息、不调用上游、不做 HTTP 校验。

"""只读历史查询层（2.0.7 的 Q2 / Q5）。

两条查询共用同一套键集分页：
  排序 created_at DESC, <id> DESC
  游标 = base64url(JSON{t,i,k,w,f,h})，绑定主体（会话）、过滤条件指纹与首屏高水位，
  换身份或换过滤复用游标一律 400 INVALID_CURSOR。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json

from . import errors, store as st

PEEK_TEXT_LIMIT = 200
PAGE_DEFAULT = 20
PAGE_MAX = 100

_KIND_PEEK = "peek"
_KIND_REQUEST = "req"

_STATES = ("available", "claimed", "acked")
_SEND_STATES = ("pending", "dispatching", "accepted", "failed", "unknown")


# ---------------------------------------------------------------- 游标

def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode((text + pad).encode("ascii"))


def _filters_hash(kind: str, wb_session_id: str, filters: dict) -> str:
    payload = json.dumps(
        {"k": kind, "w": wb_session_id, "f": filters},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def encode_cursor(kind: str, wb_session_id: str, filters: dict, high_water: int, ts: int, row_id: str) -> str:
    body = {
        "k": kind,
        "w": wb_session_id,
        "f": _filters_hash(kind, wb_session_id, filters),
        "h": int(high_water),
        "t": int(ts),
        "i": row_id,
    }
    return _b64(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8"))


def decode_cursor(raw: str, kind: str, wb_session_id: str, filters: dict) -> dict:
    """解析游标；非法或与本次主体/过滤不符 → 400 INVALID_CURSOR。"""
    if not isinstance(raw, str) or not raw.strip():
        raise errors.invalid("游标非法", cursor="invalid")
    try:
        body = json.loads(_unb64(raw.strip()).decode("utf-8"))
    except (ValueError, binascii.Error, UnicodeDecodeError):
        raise errors.invalid("游标非法", cursor="invalid")
    if not isinstance(body, dict):
        raise errors.invalid("游标非法", cursor="invalid")
    if body.get("k") != kind or body.get("w") != wb_session_id:
        raise errors.AppError(400, "INVALID_CURSOR", "游标不属于当前身份", {"cursor": "scope"})
    if body.get("f") != _filters_hash(kind, wb_session_id, filters):
        raise errors.AppError(400, "INVALID_CURSOR", "游标与当前过滤条件不匹配", {"cursor": "filter"})
    try:
        body["h"] = int(body["h"])
        body["t"] = int(body["t"])
        body["i"] = str(body["i"])
    except (KeyError, TypeError, ValueError):
        raise errors.invalid("游标非法", cursor="invalid")
    return body


def _clamp_limit(limit, default=PAGE_DEFAULT) -> int:
    if limit is None:
        return default
    try:
        value = int(limit)
    except (TypeError, ValueError):
        raise errors.invalid("limit 必须是整数")
    if value < 1 or value > PAGE_MAX:
        raise errors.invalid("limit 必须在 1..%d 之间" % PAGE_MAX)
    return value


# ---------------------------------------------------------------- peek

def _preview(text: str) -> tuple:
    body = text or ""
    if len(body) > PEEK_TEXT_LIMIT:
        return body[:PEEK_TEXT_LIMIT], True
    return body, False


def peek(store, wb_session_id: str, state=None, limit=None, cursor=None,
         include_unassigned: bool = False) -> dict:
    """只读预览本会话的收件箱消息。不登记已读、不回收、不续 TTL。

    2.0.9 / 规格 §3.3：include_unassigned=True 时同时返回 recipient_wb_session_id IS NULL
    的消息（未指定收件人），口径与 claim(includeUnassigned=true) 完全一致。
    """
    state_value = (state or "available").strip().lower() if isinstance(state, str) else "available"
    if state_value not in _STATES:
        raise errors.invalid("state 只能是 available/claimed/acked")
    limit_value = _clamp_limit(limit)
    filters = {"state": state_value, "u": 1 if include_unassigned else 0}
    observed_at = st.now_ms()

    if cursor:
        cur = decode_cursor(cursor, _KIND_PEEK, wb_session_id, filters)
        high_water = cur["h"]
        lower_ts, lower_id = cur["t"], cur["i"]
    else:
        high_water = observed_at
        lower_ts, lower_id = None, None

    where = ("(recipient_wb_session_id = ? OR (recipient_wb_session_id IS NULL AND ?))"
             " AND state = ? AND created_at <= ?")
    params = [wb_session_id, 1 if include_unassigned else 0, state_value, high_water]
    if lower_ts is not None:
        where += " AND (created_at < ? OR (created_at = ? AND message_id < ?))"
        params.extend([lower_ts, lower_ts, lower_id])
    params.append(limit_value + 1)

    conn = store.conn
    rows = conn.execute(
        "SELECT message_id, source_instance_id, source_dsh_session_id, state,"
        " created_at, related_request_id, text, msg_type"
        " FROM inbox_message WHERE " + where +
        " ORDER BY created_at DESC, message_id DESC LIMIT ?",
        params,
    ).fetchall()

    has_more = len(rows) > limit_value
    rows = rows[:limit_value]
    items = []
    for row in rows:
        text, truncated = _preview(row[6])
        items.append({
            "messageId": row[0],
            "sourceInstanceId": row[1],
            "sourceDshSessionId": row[2],
            "state": row[3],
            "createdAt": row[4],
            "relatedRequestId": row[5],
            "text": text,
            "type": row[7] or "user",
            "truncated": truncated,
        })

    next_cursor = None
    if has_more and rows:
        last = rows[-1]
        next_cursor = encode_cursor(_KIND_PEEK, wb_session_id, filters, high_water, last[4], last[0])
    return {"scope": "assigned+unassigned" if include_unassigned else "assigned",
            "items": items, "nextCursor": next_cursor, "observedAt": observed_at}


# ---------------------------------------------------------------- requests

def _int_arg(value, name):
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        raise errors.invalid("%s 必须是整数毫秒" % name)


def list_requests(store, wb_session_id: str, instance_id=None, dsh_session_id=None,
                  send_state=None, caller=None, since=None, until=None,
                  limit=None, cursor=None) -> dict:
    """请求历史（不含正文）。键集分页，绑定主体+过滤+高水位。"""
    if caller and caller != wb_session_id:
        raise errors.AppError(403, "ACCESS_DENIED", "只能查询自己的请求")
    state_value = None
    if send_state:
        state_value = str(send_state).strip().lower()
        if state_value not in _SEND_STATES:
            raise errors.invalid("sendState 只能是 %s" % "/".join(_SEND_STATES))
    from_ms = _int_arg(since, "from")
    until_ms = _int_arg(until, "until")
    if from_ms is not None and until_ms is not None and from_ms >= until_ms:
        raise errors.invalid("from 必须早于 until")
    limit_value = _clamp_limit(limit)
    filters = {
        "instanceId": instance_id or None,
        "dshSessionId": dsh_session_id or None,
        "sendState": state_value,
        "from": from_ms,
        "until": until_ms,
    }
    observed_at = st.now_ms()

    if cursor:
        cur = decode_cursor(cursor, _KIND_REQUEST, wb_session_id, filters)
        high_water = cur["h"]
        lower_ts, lower_id = cur["t"], cur["i"]
    else:
        high_water = observed_at
        lower_ts, lower_id = None, None

    where = ["r.wb_session_id = ?", "r.created_at <= ?"]
    params = [wb_session_id, high_water]
    if instance_id:
        where.append("r.instance_id = ?")
        params.append(instance_id)
    if dsh_session_id:
        where.append("r.dsh_session_id = ?")
        params.append(dsh_session_id)
    if state_value:
        where.append("r.send_state = ?")
        params.append(state_value)
    if from_ms is not None:
        where.append("r.created_at >= ?")
        params.append(from_ms)
    if until_ms is not None:
        where.append("r.created_at < ?")
        params.append(until_ms)
    if lower_ts is not None:
        where.append("(r.created_at < ? OR (r.created_at = ? AND r.request_id < ?))")
        params.extend([lower_ts, lower_ts, lower_id])
    params.append(limit_value + 1)

    sql = (
        "SELECT r.request_id, r.client_message_id, r.instance_id, r.dsh_session_id,"
        " r.lease_id, r.generation, r.send_state, r.created_at, r.accepted_at,"
        " e.turn, e.association, r.outcome, r.upstream_error"
        " FROM request r LEFT JOIN request_evidence e ON e.request_id = r.request_id"
        " WHERE " + " AND ".join(where) +
        " ORDER BY r.created_at DESC, r.request_id DESC LIMIT ?"
    )
    rows = store.conn.execute(sql, params).fetchall()

    has_more = len(rows) > limit_value
    rows = rows[:limit_value]
    items = [{
        "requestId": row[0],
        "clientMessageId": row[1],
        "instanceId": row[2],
        "dshSessionId": row[3],
        "leaseId": row[4],
        "generation": row[5],
        "caller": wb_session_id,
        "sendState": row[6],
        "createdAt": row[7],
        "acceptedAt": row[8],
        "turn": row[9],
        "association": row[10],
        # 2.0.9：新增字段，旧字段语义不变
        "outcome": row[11] if row[11] in ("pending", "completed", "failed") else "pending",
        "upstreamError": row[12],
    } for row in rows]

    next_cursor = None
    if has_more and rows:
        last = rows[-1]
        next_cursor = encode_cursor(_KIND_REQUEST, wb_session_id, filters, high_water, last[7], last[0])
    return {"items": items, "nextCursor": next_cursor, "observedAt": observed_at}
