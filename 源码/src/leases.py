# -*- coding: utf-8 -*-
# 管什么：handshake 的生成/续租/释放/过期、代次递增、route 表读写、按 §6 优先级解析投递目标。
# 不管什么：不发 RPC、不建会话、不做 HTTP 参数校验、不判断上游错误。

from __future__ import annotations

from . import errors, logx, store as st

ACTIVE = "active"
RELEASED = "released"
EXPIRED = "expired"

REASON_IDLE = "idle_timeout"
REASON_MANUAL = "manual"
REASON_SESSION_GONE = "session_gone"

REASONS = (REASON_IDLE, REASON_MANUAL, REASON_SESSION_GONE)


def _row_to_lease(row) -> dict:
    return dict(row) if row else None


def next_generation(store: st.Store, instance_id: str, dsh_session_id: str) -> int:
    row = store.conn.execute(
        "SELECT COALESCE(MAX(generation),0) AS g FROM handshake "
        "WHERE instance_id=? AND dsh_session_id=?", (instance_id, dsh_session_id)).fetchone()
    return int(row["g"]) + 1


def active_for(store: st.Store, instance_id: str, dsh_session_id: str) -> dict | None:
    row = store.conn.execute(
        "SELECT * FROM handshake WHERE instance_id=? AND dsh_session_id=? AND state='active'",
        (instance_id, dsh_session_id)).fetchone()
    return _row_to_lease(row)


def owner_conflict(lease: dict | None, wb_session_id: str) -> dict | None:
    """别人占着的活跃握手 → 返回 409 载荷；本 WB 或无握手返回 None。

    规格 §4「同一 DSH 会话只有一位占用者」：知道 dshSessionId 不等于有投递权。
    """
    if not lease or lease.get("wb_session_id") == wb_session_id:
        return None
    return {"occupiedBy": {"wbSessionId": lease.get("wb_session_id"),
                           "shortName": lease.get("short_name")},
            "owner": lease.get("wb_session_id"),
            "leaseId": lease.get("lease_id"),
            "remainingMs": max(0, int(lease.get("expires_at") or 0) - st.now_ms()),
            "expiresAt": lease.get("expires_at")}


def require_owner(lease: dict, wb_session_id: str) -> dict:
    """占用者校验：不是本 WB 的活跃握手一律 409 SESSION_BUSY，不给排队。"""
    bad = owner_conflict(lease, wb_session_id)
    if bad:
        raise errors.AppError(409, errors.SESSION_BUSY,
                              "该 DSH 会话已被其他 WorkBuddy 占用", bad)
    return lease


def get(store: st.Store, lease_id: str) -> dict | None:
    row = store.conn.execute("SELECT * FROM handshake WHERE lease_id=?",
                             (lease_id,)).fetchone()
    return _row_to_lease(row)


def require(store: st.Store, lease_id: str) -> dict:
    lease = get(store, lease_id)
    if not lease:
        raise errors.AppError(404, errors.LEASE_NOT_FOUND, "握手不存在：%s" % lease_id)
    return lease


def create_or_renew(store: st.Store, wb_session_id: str, instance_id: str,
                    dsh_session_id: str, workspace_id: str | None,
                    workspace_path: str | None = None, short_name: str | None = None,
                    idle_timeout_ms: int | None = None) -> dict:
    """握手：该会话已有 active 就把活跃时间推后（代次不变）；否则新建一代。"""
    idle = int(idle_timeout_ms or store.config()["idleTimeoutMs"])
    ts = st.now_ms()
    with store.tx() as c:
        row = c.execute("SELECT * FROM handshake WHERE instance_id=? AND dsh_session_id=? "
                        "AND state='active'", (instance_id, dsh_session_id)).fetchone()
        if row is not None:
            # 续租前先验占用者：否则任何 WB 只要知道 dshSessionId 就能挂到别人握手上
            require_owner(_row_to_lease(row), wb_session_id)
            c.execute("UPDATE handshake SET last_activity_at=?,idle_since=NULL,"
                      "expires_at=?,idle_timeout_ms=? WHERE lease_id=?",
                      (ts, ts + idle, idle, row["lease_id"]))
            c.execute("UPDATE route SET last_lease_id=?,revision=revision+1 WHERE wb_session_id=?",
                      (row["lease_id"], wb_session_id))
            if c.execute("SELECT 1 FROM route WHERE wb_session_id=?",
                         (wb_session_id,)).fetchone() is None:
                c.execute("INSERT INTO route(wb_session_id,last_lease_id,pending_new_intent_id,"
                          "revision) VALUES(?,?,NULL,1)", (wb_session_id, row["lease_id"]))
            lease_id = row["lease_id"]
        else:
            gen = next_generation(store, instance_id, dsh_session_id)
            lease_id = st.new_id("lease")
            c.execute(
                "INSERT INTO handshake(lease_id,generation,wb_session_id,instance_id,dsh_session_id,"
                "workspace_id,workspace_path_snapshot,short_name,created_at,last_activity_at,"
                "idle_timeout_ms,idle_since,expires_at,state,released_at,release_reason) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,NULL,?, 'active',NULL,NULL)",
                (lease_id, gen, wb_session_id, instance_id, dsh_session_id, workspace_id,
                 workspace_path, short_name or dsh_session_id[-8:], ts, ts, idle, ts + idle))
            if c.execute("SELECT 1 FROM route WHERE wb_session_id=?",
                         (wb_session_id,)).fetchone() is None:
                c.execute("INSERT INTO route(wb_session_id,last_lease_id,pending_new_intent_id,"
                          "revision) VALUES(?,?,NULL,1)", (wb_session_id, lease_id))
            else:
                c.execute("UPDATE route SET last_lease_id=?,revision=revision+1 "
                          "WHERE wb_session_id=?", (lease_id, wb_session_id))
    return get(store, lease_id)


def touch(store: st.Store, lease_id: str, at: int | None = None) -> dict:
    ts = at or st.now_ms()
    with store.tx() as c:
        row = c.execute("SELECT idle_timeout_ms,state FROM handshake WHERE lease_id=?",
                        (lease_id,)).fetchone()
        if row is None:
            raise errors.AppError(404, errors.LEASE_NOT_FOUND, "握手不存在：%s" % lease_id)
        c.execute("UPDATE handshake SET last_activity_at=?,idle_since=NULL,expires_at=? "
                  "WHERE lease_id=?", (ts, ts + int(row["idle_timeout_ms"]), lease_id))
    return get(store, lease_id)


def set_idle_timeout(store: st.Store, lease_id: str, generation: int,
                     idle_minutes: int) -> dict:
    mins = int(idle_minutes)
    if mins <= 0 or mins > 1440:
        raise errors.invalid("idleTimeoutMinutes 必须在 1..1440")
    ts = st.now_ms()
    with store.tx() as c:
        row = c.execute("SELECT generation,state FROM handshake WHERE lease_id=?",
                        (lease_id,)).fetchone()
        if row is None:
            raise errors.AppError(404, errors.LEASE_NOT_FOUND, "握手不存在：%s" % lease_id)
        if int(row["generation"]) != int(generation):
            raise errors.AppError(409, errors.STALE_GENERATION, "代次已过期",
                                  {"currentGeneration": int(row["generation"])})
        c.execute("UPDATE handshake SET idle_timeout_ms=?,expires_at=? WHERE lease_id=?",
                  (mins * 60000, ts + mins * 60000, lease_id))
    return get(store, lease_id)


def release(store: st.Store, lease_id: str, generation: int | None = None,
            reason: str = REASON_MANUAL) -> dict:
    if reason not in REASONS:
        raise errors.invalid("releaseReason 只能是 %s" % "|".join(REASONS))
    ts = st.now_ms()
    with store.tx() as c:
        row = c.execute("SELECT * FROM handshake WHERE lease_id=?", (lease_id,)).fetchone()
        if row is None:
            raise errors.AppError(404, errors.LEASE_NOT_FOUND, "握手不存在：%s" % lease_id)
        if generation is not None and int(row["generation"]) != int(generation):
            raise errors.AppError(409, errors.STALE_GENERATION, "代次已过期",
                                  {"currentGeneration": int(row["generation"])})
        if row["state"] == ACTIVE:
            c.execute("UPDATE handshake SET state='released',released_at=?,release_reason=?,"
                      "idle_since=? WHERE lease_id=?", (ts, reason, ts, lease_id))
            c.execute("UPDATE route SET last_lease_id=NULL,revision=revision+1 "
                      "WHERE wb_session_id=? AND last_lease_id=?", (row["wb_session_id"], lease_id))
    return get(store, lease_id)


def expire_due(store: st.Store, at: int | None = None) -> list:
    """过期回收：active 且 expires_at<=now → expired(idle_timeout)。返回被回收的 lease_id。"""
    ts = at or st.now_ms()
    out = []
    with store.tx() as c:
        rows = c.execute("SELECT * FROM handshake WHERE state='active' AND expires_at<=?",
                         (ts,)).fetchall()
        for row in rows:
            c.execute("UPDATE handshake SET state='expired',released_at=?,release_reason=?,"
                      "idle_since=? WHERE lease_id=?", (ts, REASON_IDLE, ts, row["lease_id"]))
            c.execute("UPDATE route SET last_lease_id=NULL,revision=revision+1 "
                      "WHERE wb_session_id=? AND last_lease_id=?",
                      (row["wb_session_id"], row["lease_id"]))
            out.append(row["lease_id"])
    if out:
        logx.log("lease.expire", "回收过期握手 %d 条" % len(out), leases=out)
    return out


def mark_session_gone(store: st.Store, instance_id: str, dsh_session_id: str) -> list:
    """只有 DSH 明确回 session/not-found 才调用。"""
    out = []
    with store.tx() as c:
        rows = c.execute("SELECT * FROM handshake WHERE instance_id=? AND dsh_session_id=? "
                         "AND state='active'", (instance_id, dsh_session_id)).fetchall()
        ts = st.now_ms()
        for row in rows:
            c.execute("UPDATE handshake SET state='expired',released_at=?,release_reason=?,"
                      "idle_since=? WHERE lease_id=?",
                      (ts, REASON_SESSION_GONE, ts, row["lease_id"]))
            c.execute("UPDATE route SET last_lease_id=NULL,revision=revision+1 "
                      "WHERE wb_session_id=? AND last_lease_id=?",
                      (row["wb_session_id"], row["lease_id"]))
            out.append(row["lease_id"])
    return out


def list_active(store: st.Store) -> list:
    rows = store.conn.execute(
        "SELECT * FROM handshake WHERE state='active' ORDER BY last_activity_at DESC").fetchall()
    return [dict(r) for r in rows]


def public(lease: dict | None, at: int | None = None) -> dict | None:
    if not lease:
        return None
    ts = at or st.now_ms()
    return {"leaseId": lease["lease_id"],
            "generation": int(lease["generation"]),
            "wbSessionId": lease["wb_session_id"],
            "instanceId": lease["instance_id"],
            "dshSessionId": lease["dsh_session_id"],
            "workspaceId": lease["workspace_id"],
            "workspacePath": lease["workspace_path_snapshot"],
            "shortName": lease["short_name"],
            "state": lease["state"],
            "idleTimeoutMinutes": int(round(lease["idle_timeout_ms"] / 60000)),
            "expiresAt": lease["expires_at"],
            "remainingMs": max(0, int(lease["expires_at"]) - ts),
            "createdAt": lease["created_at"],       # UI 要显示「已握 3分12秒」，属附加字段
            "releaseReason": lease["release_reason"]}


# ---------- route ----------

def route_get(store: st.Store, wb_session_id: str) -> dict:
    row = store.conn.execute("SELECT * FROM route WHERE wb_session_id=?",
                             (wb_session_id,)).fetchone()
    if row is None:
        return {"wbSessionId": wb_session_id, "lastLeaseId": None,
                "pendingNewIntentId": None, "revision": 0}
    return {"wbSessionId": row["wb_session_id"], "lastLeaseId": row["last_lease_id"],
            "pendingNewIntentId": row["pending_new_intent_id"],
            "revision": int(row["revision"])}


def route_set(store: st.Store, wb_session_id: str, last_lease_id=..., pending_new_intent_id=...) -> dict:
    """只改传入的字段；传 None 表示清空。"""
    with store.tx() as c:
        row = c.execute("SELECT * FROM route WHERE wb_session_id=?",
                        (wb_session_id,)).fetchone()
        if row is None:
            c.execute("INSERT INTO route(wb_session_id,last_lease_id,pending_new_intent_id,"
                      "revision) VALUES(?,?,?,1)",
                      (wb_session_id,
                       None if last_lease_id is ... else last_lease_id,
                       None if pending_new_intent_id is ... else pending_new_intent_id))
        else:
            if last_lease_id is not ...:
                c.execute("UPDATE route SET last_lease_id=?,revision=revision+1 "
                          "WHERE wb_session_id=?", (last_lease_id, wb_session_id))
            if pending_new_intent_id is not ...:
                c.execute("UPDATE route SET pending_new_intent_id=?,revision=revision+1 "
                          "WHERE wb_session_id=?", (pending_new_intent_id, wb_session_id))
    return route_get(store, wb_session_id)


def resolve(store: st.Store, wb_session_id: str, explicit: dict | None = None) -> dict:
    """§6 优先级：①显式目标 ②待新建意图 ③本 WB 最近成功握手 ④默认实例/工作区/会话。

    返回 {"kind": ..., ...}；kind ∈ lease | intent | default_session | create | unconfigured | gone
    这里只做解析，不落任何状态、不发 RPC。
    """
    cfg = store.config()
    explicit = explicit or {}

    if explicit.get("leaseId"):
        lease = get(store, explicit["leaseId"])
        if not lease:
            raise errors.AppError(404, errors.LEASE_NOT_FOUND,
                                  "显式 leaseId 不存在：%s" % explicit["leaseId"])
        if lease["state"] != ACTIVE:
            raise errors.AppError(409, errors.STALE_GENERATION, "该握手已不活跃",
                                  {"state": lease["state"],
                                   "releaseReason": lease["release_reason"]})
        require_owner(lease, wb_session_id)
        return {"kind": "lease", "lease": lease, "source": "explicit_lease"}

    if explicit.get("dshSessionId"):
        inst = (explicit.get("instanceId") or cfg["defaultInstanceId"]
                or (store.instance_first() or {}).get("instance_id"))
        if not inst:
            raise errors.AppError(503, errors.DSH_UNCONFIGURED, "未指定实例且无默认实例")
        lease = active_for(store, inst, explicit["dshSessionId"])
        if lease:
            require_owner(lease, wb_session_id)
            return {"kind": "lease", "lease": lease, "source": "explicit_session"}
        return {"kind": "adopt", "instanceId": inst, "dshSessionId": explicit["dshSessionId"],
                "workspaceId": explicit.get("workspaceId"), "source": "explicit_session"}

    route = route_get(store, wb_session_id)
    if route["pendingNewIntentId"]:
        intent = store.intent_get(route["pendingNewIntentId"])
        if intent and intent["state"] in ("pending", "creating"):
            return {"kind": "intent", "intent": intent, "source": "pending_intent"}
        route_set(store, wb_session_id, pending_new_intent_id=None)

    if route["lastLeaseId"]:
        lease = get(store, route["lastLeaseId"])
        if lease and lease["state"] == ACTIVE:
            require_owner(lease, wb_session_id)
            return {"kind": "lease", "lease": lease, "source": "route_last_lease"}

    inst = cfg["defaultInstanceId"] or (store.instance_first() or {}).get("instance_id")
    ws = cfg["defaultWorkspaceId"]
    sid = cfg["defaultSessionId"]
    if not inst:
        raise errors.AppError(503, errors.DSH_UNCONFIGURED, "还没有可用的 DSH 实例")
    if sid:
        lease = active_for(store, inst, sid)
        if lease:
            require_owner(lease, wb_session_id)
            return {"kind": "lease", "lease": lease, "source": "default_session"}
        return {"kind": "adopt", "instanceId": inst, "dshSessionId": sid,
                "workspaceId": ws, "source": "default_session"}
    if not ws:
        raise errors.AppError(503, errors.DSH_UNCONFIGURED,
                              "默认会话为空且未配置默认工作区")
    return {"kind": "create", "instanceId": inst, "workspaceId": ws, "source": "default_workspace"}
