# -*- coding: utf-8 -*-
# 管什么：inbox_message 的投递（幂等）、领取（claim + token + 过期回收）、确认（ack）。
# 不管什么：不解析 DSH 事件、不判断谁该回什么、不发 RPC。

from __future__ import annotations

from . import errors, logx, store as st

AVAILABLE = "available"
CLAIMED = "claimed"
ACKED = "acked"

DEFAULT_CLAIM_TTL_MS = 60 * 1000


def _row(row) -> dict | None:
    return dict(row) if row else None


USER = "user"
SYSTEM_FAILURE = "request-failed"


def post(store: st.Store, sender_key: str, client_message_id: str, text: str,
         source_instance_id: str | None = None, source_dsh_session_id: str | None = None,
         recipient_wb_session_id: str | None = None, lease_id: str | None = None,
         related_request_id: str | None = None, msg_type: str = USER) -> tuple:
    """留言投递：同 (senderKey, clientMessageId) 只入一条，正文不同 → IDEMPOTENCY_CONFLICT。

    2.0.9：msg_type 区分用户留言（user）与系统留言（request-failed），默认 user。
    """
    h = st.payload_hash(text)
    ts = st.now_ms()
    with store.tx() as c:
        row = c.execute("SELECT * FROM inbox_message WHERE sender_key=? AND client_message_id=?",
                        (sender_key, client_message_id)).fetchone()
        if row is not None:
            if row["payload_hash"] != h:
                raise errors.AppError(409, errors.IDEMPOTENCY_CONFLICT,
                                      "该 senderKey+clientMessageId 已用于不同正文",
                                      {"messageId": row["message_id"]})
            return dict(row), False
        mid = st.new_id("msg")
        c.execute(
            "INSERT INTO inbox_message(message_id,sender_key,client_message_id,"
            "source_instance_id,source_dsh_session_id,recipient_wb_session_id,lease_id,"
            "related_request_id,text,payload_hash,state,claim_token,claim_owner,"
            "claim_expires_at,acked_at,created_at,msg_type) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,'available',NULL,NULL,NULL,NULL,?,?)",
            (mid, sender_key, client_message_id, source_instance_id, source_dsh_session_id,
             recipient_wb_session_id, lease_id, related_request_id, text, h, ts,
             msg_type or USER))
    return get(store, mid), True


def get(store: st.Store, message_id: str) -> dict | None:
    return _row(store.conn.execute("SELECT * FROM inbox_message WHERE message_id=?",
                                   (message_id,)).fetchone())


def _reclaim_expired(store: st.Store, c, ts: int) -> int:
    rows = c.execute("SELECT message_id FROM inbox_message WHERE state='claimed' "
                     "AND claim_expires_at IS NOT NULL AND claim_expires_at<=?",
                     (ts,)).fetchall()
    for row in rows:
        c.execute("UPDATE inbox_message SET state='available',claim_token=NULL,claim_owner=NULL,"
                  "claim_expires_at=NULL WHERE message_id=? AND state='claimed'",
                  (row["message_id"],))
    return len(rows)


def claim(store: st.Store, owner_key: str, limit: int = 10,
          include_unassigned: bool = True, ttl_ms: int = DEFAULT_CLAIM_TTL_MS) -> list:
    limit = max(1, min(int(limit or 10), 100))
    ts = st.now_ms()
    out = []
    with store.tx() as c:
        _reclaim_expired(store, c, ts)
        sql = ("SELECT * FROM inbox_message WHERE state='available' AND "
               "(recipient_wb_session_id=? OR recipient_wb_session_id IS NULL) ")
        args = [owner_key]
        if not include_unassigned:
            sql = "SELECT * FROM inbox_message WHERE state='available' AND recipient_wb_session_id=? "
        sql += "ORDER BY created_at, message_id LIMIT ?"
        args.append(limit)
        rows = c.execute(sql, args).fetchall()
        for row in rows:
            token = st.new_id("claim")
            c.execute("UPDATE inbox_message SET state='claimed',claim_token=?,claim_owner=?,"
                      "claim_expires_at=?,"
                      "recipient_wb_session_id=COALESCE(recipient_wb_session_id,?) "
                      "WHERE message_id=? AND state='available'",
                      (token, owner_key, ts + int(ttl_ms), owner_key, row["message_id"]))
            item = dict(row)
            item.update({"state": CLAIMED, "claim_token": token, "claim_owner": owner_key,
                         "claim_expires_at": ts + int(ttl_ms),
                         "recipient_wb_session_id": row["recipient_wb_session_id"] or owner_key})
            out.append(item)
    if out:
        logx.log("inbox.claim", "领取留言 %d 条" % len(out), owner=owner_key)
    return out


def ack(store: st.Store, message_id: str, claim_token: str, owner_key: str = "") -> dict:
    """回执。2.1.0 / N-001：在同一事务里核对领取者、令牌、状态与有效期。

    归属：错调用方按"不存在"返回 404（不暴露该 messageId 是否存在）；
    错令牌或已过期返回 409 CLAIM_EXPIRED；同领取者同令牌重复 ack 幂等。
    """
    if not owner_key:
        # 走到这里说明路由没按 auth=session 挂好，属于实现错误而非用户输入问题
        raise errors.AppError(401, errors.CLIENT_AUTH_REQUIRED,
                              "缺少调用方身份：请求头 X-Wb-Session-Id")
    ts = st.now_ms()
    with store.tx() as c:
        row = c.execute("SELECT * FROM inbox_message WHERE message_id=?", (message_id,)).fetchone()
        if row is None:
            raise errors.AppError(404, errors.REQUEST_NOT_FOUND,
                                  "留言不存在：%s" % message_id, {"messageId": message_id})
        # 异主：与不存在同响应，不给"存在但不是你的"这种探测面
        claimed_by = row["claim_owner"] or row["recipient_wb_session_id"]
        if row["state"] != AVAILABLE and claimed_by and claimed_by != owner_key:
            raise errors.AppError(404, errors.REQUEST_NOT_FOUND,
                                  "留言不存在：%s" % message_id, {"messageId": message_id})
        if row["state"] == ACKED:
            # 幂等：同领取者重复 ack 直接回原结果；异主已在上面挡掉
            return dict(row)
        if row["state"] != CLAIMED:
            raise errors.AppError(409, errors.CLAIM_EXPIRED, "该留言未被领取",
                                  {"messageId": message_id, "state": row["state"]})
        if row["claim_expires_at"] and int(row["claim_expires_at"]) <= ts:
            raise errors.AppError(409, errors.CLAIM_EXPIRED, "领取已过期",
                                  {"messageId": message_id})
        if not claim_token or row["claim_token"] != claim_token:
            raise errors.AppError(409, errors.CLAIM_EXPIRED, "领取凭据不匹配或已过期",
                                  {"messageId": message_id})
        c.execute("UPDATE inbox_message SET state='acked',acked_at=? WHERE message_id=?",
                  (ts, message_id))
    return get(store, message_id)


def counts_for(store: st.Store, wb_session_id: str) -> dict:
    """某个调用方自己的收件箱计数（口径与 peek/claim 的归属条件一致）。"""
    rows = store.conn.execute(
        "SELECT state, COUNT(*) AS n FROM inbox_message "
        "WHERE recipient_wb_session_id=? GROUP BY state", (wb_session_id,)).fetchall()
    out = {AVAILABLE: 0, CLAIMED: 0, ACKED: 0}
    for row in rows:
        if row["state"] in out:
            out[row["state"]] = int(row["n"])
    return {"available": out[AVAILABLE], "claimed": out[CLAIMED], "acked": out[ACKED]}


def list_by_state(store: st.Store, state: str | None = None, limit: int = 50) -> list:
    if state:
        rows = store.conn.execute("SELECT * FROM inbox_message WHERE state=? "
                                  "ORDER BY created_at LIMIT ?", (state, limit)).fetchall()
    else:
        rows = store.conn.execute("SELECT * FROM inbox_message ORDER BY created_at DESC "
                                  "LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


def public(message: dict | None) -> dict | None:
    if not message:
        return None
    return {"messageId": message["message_id"],
            "senderKey": message["sender_key"],
            "clientMessageId": message["client_message_id"],
            "sourceInstanceId": message["source_instance_id"],
            "sourceDshSessionId": message["source_dsh_session_id"],
            "recipientWbSessionId": message["recipient_wb_session_id"],
            "leaseId": message["lease_id"],
            "relatedRequestId": message["related_request_id"],
            "text": message["text"],
            "type": message.get("msg_type") or USER,
            "state": message["state"],
            "claimToken": message.get("claim_token"),
            "claimExpiresAt": message.get("claim_expires_at"),
            "ackedAt": message["acked_at"],
            "createdAt": message["created_at"]}
