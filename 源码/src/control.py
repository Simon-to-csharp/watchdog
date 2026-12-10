# -*- coding: utf-8 -*-
# 管什么：控制类操作的幂等落账（control_operation 表）：同键同载荷回原结果，异载荷 409。
# 不管什么：不调 DSH 上游、不判租约代次（cancel/rename/lifecycle 各自判）、不改请求表。
"""控制操作幂等表。"""

from __future__ import annotations

import json
import sqlite3

from . import errors, store as st

KIND_CANCEL = "cancel"
KIND_RENAME = "rename"
KIND_LIFECYCLE = "lifecycle"

STATE_ACCEPTED = "accepted"
STATE_COMPLETED = "completed"
STATE_FAILED = "failed"
STATE_UNKNOWN = "unknown"


def payload_hash(payload: dict) -> str:
    return st.payload_hash(json.dumps(payload, ensure_ascii=False, sort_keys=True))


def get(store, wb_session_id: str, operation_id: str):
    cur = store.conn.execute(
        "SELECT * FROM control_operation WHERE wb_session_id=? AND operation_id=?",
        (wb_session_id, operation_id))
    return cur.fetchone()


def public(row) -> dict:
    try:
        result = json.loads(row["result"]) if row["result"] else None
    except ValueError:
        result = None
    action = row["kind"]
    if row["kind"] == KIND_LIFECYCLE:
        action = (result or {}).get("action") or row["target"] or row["kind"]
    return {"operationId": row["operation_id"], "action": action,
            "state": row["state"], "oldBootId": row["boot_id"],
            "newBootId": (result or {}).get("newBootId"), "lastError": (result or {}).get("lastError")}


def begin(store, wb_session_id: str, operation_id: str, kind: str, payload: dict,
          target: str = "", generation=None, boot_id: str = ""):
    """返回 (row, created)。同键同载荷返回原行；异载荷 409。"""
    if not operation_id:
        raise errors.invalid("operationId 必填", field="operationId")
    digest = payload_hash(payload)
    existing = get(store, wb_session_id, operation_id)
    if existing is not None:
        if existing["payload_hash"] != digest:
            raise errors.conflict(errors.IDEMPOTENCY_CONFLICT,
                                  "同一 operationId 的载荷与首次不同",
                                  field="operationId")
        return existing, False
    now = st.now_ms()
    try:
        with store.tx() as c:
            c.execute(
                "INSERT INTO control_operation(operation_id, wb_session_id, kind, payload_hash,"
                " target, generation, boot_id, state, result, created_at, updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (operation_id, wb_session_id, kind, digest, target or None,
                 generation, boot_id or None, STATE_ACCEPTED, None, now, now))
    except sqlite3.IntegrityError:
        raise errors.conflict("CONTROL_BUSY",
                              "该 bootId 已有进行中的控制操作",
                              kind=kind)
    row = get(store, wb_session_id, operation_id)
    return row, True


def finish(store, wb_session_id: str, operation_id: str, state: str, result: dict | None = None) -> None:
    try:
        payload = json.dumps(result or {}, ensure_ascii=False)
    except (TypeError, ValueError):
        payload = json.dumps({}, ensure_ascii=False)
    with store.tx() as c:
        c.execute("UPDATE control_operation SET state=?, result=?, updated_at=?"
                  " WHERE wb_session_id=? AND operation_id=?",
                  (state, payload, st.now_ms(), wb_session_id, operation_id))
