# -*- coding: utf-8 -*-
# 管什么：业务组装 —— 建立实例与连接、工作区/会话发现、握手采用或新建、投递（含新建意图）、
#         观察证据（rpcId → user/message → turn/start/turn/end）。所有动作先落库再发 RPC。
# 不管什么：不做 HTTP 解析、不渲染响应、不重试、不判断任务是否"成功完成"（只透传 reason）。
"""服务层：握手 / 路由 / 投递 / 证据观察。"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.parse
import uuid

from . import auth as authx
from . import dsh_read, dsh_write, errors, failures, leases, logx, models, paths, portprobe
from . import requests as reqs
from . import roles as rolesx
from . import store as st
from .dsh_gateway import DshGateway

OBSERVE_PAGES = 8
OBSERVE_PAGE_SIZE = 400
# 2.0.9 修复：长会话（上万条事件）里 rpcId 可能落在很靠前的位置。
# 按「本次 promp 的 admission 位置」反推需要的页数，最多回扫这么多页，防止无界刷。
OBSERVE_MAX_PAGES = 60


# ---------- 实例与连接 ----------

def _prefs_base() -> str:
    port = paths.dsh_port()
    return "http://127.0.0.1:%d" % port if port else ""


def _port_of(base: str) -> int:
    try:
        return urllib.parse.urlsplit(base).port or 0
    except ValueError:
        return 0


def gateway(store, instance_id: str | None = None) -> DshGateway:
    """按已登记实例的端点建客户端（2.0.7 起不再要求先固定端口）。"""
    inst = store.instance_get(instance_id) if instance_id else store.instance_first()
    base = (inst or {}).get("last_verified_endpoint") or _prefs_base()
    if not base:
        raise errors.AppError(503, errors.DSH_UNCONFIGURED,
                              "还没有连接过 DSH，先粘贴浏览器访问链接（POST /v2/connection）",
                              {"nextAction": "paste_current_link"})
    cookie = authx.cookie()
    if not cookie:
        raise errors.AppError(503, errors.DSH_AUTH_REQUIRED,
                              "还没有 DSH 登录凭据，先调用 POST /v2/connection")
    gw = DshGateway(base, cookie=cookie)
    if not inst:
        # 首次运行只有 cookie、没走过 /v2/connection：按当前端点就近登记实例，避免所有接口 503
        instance_ensure(store, gw)
    return gw


def instance_ensure(store, gw: DshGateway) -> dict:
    port = _port_of(gw.base_url) or (paths.dsh_port() or 0)
    profile = "desktop@%d" % port
    inst = store.instance_upsert(profile, gw.base_url)
    return inst


def instance_of(store, instance_id: str | None) -> dict:
    if instance_id:
        inst = store.instance_get(instance_id)
        if not inst:
            raise errors.invalid("未知的 instanceId", instanceId=instance_id)
        return inst
    inst = store.instance_first()
    if not inst:
        raise errors.AppError(503, errors.DSH_UNCONFIGURED, "还没有可用的 DSH 实例")
    return inst


# ---------- 工作区 / 会话发现 ----------

def workspace_table() -> dict:
    """workspace.json 的 tables.workspaces 是 dict，key 即 workspaceId（D2 首选来源）。"""
    try:
        with open(paths.workspace_json_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        table = ((data or {}).get("tables") or {}).get("workspaces") or {}
        return table if isinstance(table, dict) else {}
    except (OSError, ValueError):
        return {}


def list_workspaces() -> list:
    out = []
    for wid, item in workspace_table().items():
        item = item or {}
        out.append({"workspaceId": wid, "title": item.get("title") or "",
                    "path": item.get("path") or ""})
    out.sort(key=lambda w: (w["title"] or "", w["workspaceId"]))
    return out


def _norm_path(p: str | None) -> str:
    return (p or "").replace("\\", "/").rstrip("/").lower()


def workspace_of_session(session_id: str, cwd: str | None) -> str | None:
    """两级归属：① workspaces[*].sessionIds 反查 ② 标准化 cwd 唯一匹配；都不中返回 None。"""
    table = workspace_table()
    for wid, item in table.items():
        if session_id and session_id in ((item or {}).get("sessionIds") or []):
            return wid
    target = _norm_path(cwd)
    if not target:
        return None
    hits = [wid for wid, item in table.items() if _norm_path((item or {}).get("path")) == target]
    return hits[0] if len(hits) == 1 else None


def _session_title(item: dict) -> str:
    """session/list 的 item 没有顶层 title —— 标题在 projections.values.title（实测 2026-12-09）。
    直接取 it.get("title") 会永远拿到空串，UI 下拉框就全是无名会话。"""
    proj = (item or {}).get("projections") or {}
    val = (proj.get("values") or {}) if isinstance(proj, dict) else {}
    t = val.get("title")
    return t if isinstance(t, str) else ""


def list_sessions(store, workspace_id: str | None = None) -> list:
    gw = gateway(store)
    items = gw.session_list()
    out = []
    for it in items:
        sid = it.get("sessionId")
        if not sid:
            continue
        wid = workspace_of_session(sid, it.get("cwd"))
        if workspace_id and wid != workspace_id:
            continue
        out.append({"sessionId": sid, "title": _session_title(it),
                    "workspaceId": wid, "cwd": it.get("cwd"),
                    "running": it.get("running"), "updatedAt": it.get("updatedAt")})
    return out


# ---------- 2.0.10 / §2.2 一次解析目标 ----------

def resolve_target(store, workspace_title: str | None, session_title: str | None) -> dict:
    """按标题把 workspace / session 一次解析出来（替代链式三调）。

    规则（规格 §2.2，逐条对上）：
      - 标题先 Unicode 去首尾空白再精确匹配，大小写敏感；
      - workspaceTitle 命中多个 → 409 TARGET_AMBIGUOUS；
      - sessionTitle 在选定 workspace 内精确匹配，命中多个 → 409；
      - 无命中 → 404 TARGET_NOT_FOUND；
      - 结果只来自**同一次读取快照**：workspace_table() 与 session_list() 各读一次，
        不再回环重读，避免两次读取之间数据变化导致 workspace/session 对不上。
    """
    observed_at = st.now_ms()
    table = workspace_table()
    workspaces = []
    for wid, item in table.items():
        item = item or {}
        workspaces.append({"id": wid, "title": (item.get("title") or "").strip(),
                           "path": item.get("path") or ""})

    chosen_ws = None
    if workspace_title:
        hits = [w for w in workspaces if w["title"] == workspace_title]
        if not hits:
            raise errors.AppError(404, errors.TARGET_NOT_FOUND,
                                  "没有标题等于该值的工作区",
                                  {"workspaceTitle": workspace_title,
                                   "field": "workspaceTitle"})
        if len(hits) > 1:
            raise errors.AppError(409, errors.TARGET_AMBIGUOUS,
                                  "有多个工作区用同一个标题，无法唯一确定",
                                  {"workspaceTitle": workspace_title,
                                   "field": "workspaceTitle",
                                   "count": len(hits),
                                   "candidates": [w["id"] for w in hits][:10]})
        chosen_ws = hits[0]

    sessions_all = list_sessions(store)     # 只读一次，下面复用同一份
    chosen_session = None
    if session_title:
        hits = [s for s in sessions_all
                if (s.get("title") or "").strip() == session_title
                and (chosen_ws is None or s.get("workspaceId") == chosen_ws["id"])]
        if not hits:
            raise errors.AppError(404, errors.TARGET_NOT_FOUND,
                                  "没有标题等于该值的会话",
                                  {"sessionTitle": session_title,
                                   "field": "sessionTitle",
                                   "workspaceId": chosen_ws["id"] if chosen_ws else None})
        if len(hits) > 1:
            raise errors.AppError(409, errors.TARGET_AMBIGUOUS,
                                  "有多个会话用同一个标题，无法唯一确定",
                                  {"sessionTitle": session_title,
                                   "field": "sessionTitle",
                                   "workspaceId": chosen_ws["id"] if chosen_ws else None,
                                   "count": len(hits),
                                   "candidates": [s["sessionId"] for s in hits][:10]})
        chosen_session = hits[0]
        # 只给了会话标题：用会话自身归属补出 workspace（同一次快照里查，不重读）
        if chosen_ws is None and chosen_session.get("workspaceId"):
            wid = chosen_session["workspaceId"]
            chosen_ws = next((w for w in workspaces if w["id"] == wid), None) or {
                "id": wid, "title": "", "path": ""}

    return {"workspace": ({"id": chosen_ws["id"], "title": chosen_ws["title"]}
                          if chosen_ws else None),
            "session": ({"id": chosen_session["sessionId"],
                         "title": chosen_session["title"],
                         "workspaceId": chosen_session.get("workspaceId")}
                        if chosen_session else None),
            "observedAt": observed_at}


# ---------- 握手 ----------

def _default_session_workspace(store, session_id: str) -> tuple:
    """采用已有会话时的工作区与路径快照（§7：跟随 DSH 实际工作区）。"""
    gw = gateway(store)
    for it in gw.session_list():
        if it.get("sessionId") == session_id:
            cwd = it.get("cwd")
            wid = workspace_of_session(session_id, cwd)
            return wid, cwd
    return None, None


def adopt(store, instance_id: str, dsh_session_id: str, wb_session_id: str,
          workspace_id: str | None = None, short_name: str | None = None) -> dict:
    """采用一个已存在的 DSH 会话：先确认它在（session/state），再建/续握手。"""
    gw = gateway(store, instance_id)
    try:
        gw.session_state(dsh_session_id)
    except errors.AppError as e:
        if e.code in (errors.DSH_REJECTED, errors.DSH_PROTOCOL_ERROR) and "not" in (e.message or "").lower():
            raise errors.AppError(404, errors.SESSION_NOT_FOUND,
                                  "DSH 里没有这个会话：%s" % dsh_session_id,
                                  {"dshSessionId": dsh_session_id})
        raise
    wid, cwd = _default_session_workspace(store, dsh_session_id)
    lease = leases.create_or_renew(store, wb_session_id, instance_id, dsh_session_id,
                                   workspace_id or wid, workspace_path=cwd,
                                   short_name=short_name)
    return lease


def create_session(store, instance_id: str, workspace_id: str, wb_session_id: str,
                   short_name: str | None = None) -> dict:
    """新建 DSH 会话并握手。失败保留 creation_intent 状态，便于调用方区分未知/已拒绝。"""
    intent = store.intent_create(wb_session_id, instance_id, workspace_id)
    store.intent_update(intent["intent_id"], "creating")
    gw = gateway(store, instance_id)
    try:
        value = gw.session_create(workspace_id)
    except errors.AppError as e:
        msg = (e.message or "")
        if e.code in (errors.DSH_REJECTED, errors.DSH_PROTOCOL_ERROR) and "workspace" in msg.lower():
            store.intent_update(intent["intent_id"], "failed", upstream_error=msg)
            raise errors.AppError(404, errors.WORKSPACE_GONE,
                                  "工作区已不存在：%s" % workspace_id,
                                  {"workspaceId": workspace_id, "upstream": msg})
        store.intent_update(intent["intent_id"], "unknown", upstream_error=msg)
        raise
    sid = (value or {}).get("sessionId")
    if not sid:
        store.intent_update(intent["intent_id"], "unknown", upstream_error="session/create 未返回 sessionId")
        raise errors.AppError(502, errors.DSH_PROTOCOL_ERROR,
                              "session/create 未返回 sessionId", {"value": value})
    store.intent_update(intent["intent_id"], "created", created_session_id=sid)
    table = workspace_table()
    path = (table.get(workspace_id) or {}).get("path")
    lease = leases.create_or_renew(store, wb_session_id, instance_id, sid, workspace_id,
                                   workspace_path=path, short_name=short_name)
    logx.log("session.create", "已新建会话", sid=sid, ws=workspace_id)
    return lease


# ---------- 投递 ----------

def _resolve_target(store, wb_session_id: str, body: dict, gw: DshGateway) -> dict:
    """§6 路由：显式新建 → 显式会话 → 待新建意图 → 最近握手 → 默认设置。"""
    new_session = body.get("newSession")
    if new_session:
        src = leases.require(store, new_session.get("fromLeaseId") or "")
        if src["state"] != leases.ACTIVE:
            raise errors.AppError(409, errors.STALE_GENERATION, "来源握手已不活跃",
                                  {"leaseId": src["lease_id"], "state": src["state"]})
        leases.require_owner(src, wb_session_id)
        if not src["workspace_id"]:
            raise errors.AppError(404, errors.WORKSPACE_GONE,
                                  "来源握手没有工作区，无法新建会话", {"leaseId": src["lease_id"]})
        lease = create_session(store, src["instance_id"], src["workspace_id"], wb_session_id)
        return {"kind": "lease", "lease": lease, "source": "new_session"}

    explicit = {}
    if body.get("dshSessionId"):
        explicit["dshSessionId"] = body["dshSessionId"]
    if body.get("instanceId"):
        explicit["instanceId"] = body["instanceId"]
    resolved = leases.resolve(store, wb_session_id, explicit)
    if resolved["kind"] == "intent":
        intent = resolved["intent"]
        if intent["state"] == "creating":
            raise errors.conflict(errors.CREATE_IN_PROGRESS, "该会话仍在创建中",
                                  {"intentId": intent["intent_id"]})
        if intent["state"] == "unknown":
            raise errors.conflict(errors.CREATE_RESULT_UNKNOWN,
                                  "上一次新建结果未知，请先核对会话列表",
                                  {"intentId": intent["intent_id"],
                                   "upstreamError": intent.get("upstream_error")})
        lease = create_session(store, intent["instance_id"], intent["workspace_id"], wb_session_id)
        leases.route_set(store, wb_session_id, pending_new_intent_id=None)
        return {"kind": "lease", "lease": lease, "source": "pending_intent"}
    if resolved["kind"] == "adopt":
        lease = adopt(store, resolved["instanceId"], resolved["dshSessionId"], wb_session_id,
                      workspace_id=resolved.get("workspaceId"))
        return {"kind": "lease", "lease": lease, "source": resolved["source"]}
    if resolved["kind"] == "create":
        lease = create_session(store, resolved["instanceId"], resolved["workspaceId"], wb_session_id)
        return {"kind": "lease", "lease": lease, "source": resolved["source"]}
    if resolved["kind"] == "lease":
        return resolved
    raise errors.AppError(503, errors.DSH_UNCONFIGURED, "无法解析投递目标")


def _busy(store, instance_id: str, dsh_session_id: str) -> dict | None:
    for row in reqs.inflight_for(store, instance_id, dsh_session_id):
        if row["send_state"] in ("pending", "dispatching"):
            return row
    return None


_SEND_LOCKS = [threading.Lock() for _ in range(64)]


def _send_lock(store, wb_session_id: str, client_message_id: str):
    """同一派活身份 + 幂等键的并发 send 串行化（64 槽条带锁，不锁整个实例）。"""
    key = (getattr(store, "path", None) or id(store), wb_session_id, client_message_id)
    return _SEND_LOCKS[hash(key) % len(_SEND_LOCKS)]


def _existing_send(store, wb_session_id: str, client_message_id: str, text: str):
    """幂等重放：同 (wb, clientMessageId) 同正文返回原请求；异正文 409。"""
    row = reqs.find_by_client(store, wb_session_id, client_message_id)
    if not row:
        return None
    if row.get("payload_hash") != st.payload_hash(text):
        raise errors.conflict(errors.IDEMPOTENCY_CONFLICT,
                              "clientMessageId 已用于另一段正文",
                              clientMessageId=client_message_id,
                              requestId=row["request_id"])
    return {"request": reqs.public(row, reqs.evidence_get(store, row["request_id"])),
            "replayed": True}


def send(store, body: dict, wb_session_id: str) -> dict:
    """投递一段输入。幂等：同 clientMessageId 直接回原 Request，不重发。"""
    raw_cm = body.get("clientMessageId") if isinstance(body, dict) else None
    cm_key = raw_cm.strip() if isinstance(raw_cm, str) else ""
    with _send_lock(store, wb_session_id, cm_key):
        return _send_impl(store, body, wb_session_id)


def _send_impl(store, body: dict, wb_session_id: str) -> dict:
    client_message_id = (body.get("clientMessageId") or "").strip()
    text = body.get("text")
    if not client_message_id:
        raise errors.invalid("clientMessageId 不能为空")
    if not isinstance(text, str) or not text.strip():
        raise errors.invalid("text 不能为空")
    # 非法输入必须 400，绝不能落到后面 500（M5 复核 §4：newSession=true 曾抛 AttributeError）
    for key in ("dshSessionId", "instanceId", "replyTo", "workspaceId"):
        v = body.get(key)
        if v is not None and not isinstance(v, str):
            raise errors.invalid("%s 必须是字符串" % key, got=type(v).__name__)
    new_session = body.get("newSession")
    if new_session is not None:
        if not isinstance(new_session, dict):
            raise errors.invalid('newSession 必须是对象 {"fromLeaseId": "<leaseId>"}',
                                 got=type(new_session).__name__,
                                 expected={"fromLeaseId": "<leaseId>"})
        if not isinstance(new_session.get("fromLeaseId"), str) \
                or not new_session["fromLeaseId"].strip():
            raise errors.invalid("newSession.fromLeaseId 必须是非空 leaseId 字符串",
                                 expected={"fromLeaseId": "<leaseId>"})
    picks = [bool(body.get("dshSessionId")), bool(body.get("newSession")), bool(body.get("replyTo"))]
    if picks.count(True) > 1:
        raise errors.invalid("dshSessionId / newSession / replyTo 三者互斥")

    existing = _existing_send(store, wb_session_id, client_message_id, text)
    if existing:
        return existing

    gw = gateway(store)
    target = _resolve_target(store, wb_session_id, body, gw)
    lease = target["lease"]
    instance_id, dsh_session_id = lease["instance_id"], lease["dsh_session_id"]
    first_send = _first_send_gate(store, instance_id, dsh_session_id, body, wb_session_id)

    holder = dsh_write.GATE.holder(dsh_session_id)
    if holder:
        # 并发同幂等键：另一线程可能刚建好请求并正在投递，先按幂等键重放，不误报 SESSION_BUSY。
        existing = _existing_send(store, wb_session_id, client_message_id, text)
        if existing:
            return existing
        raise errors.conflict(errors.SESSION_BUSY, "该 DSH 会话已有投递在执行",
                              occupiedBy={"wbSessionId": holder.get("owner"),
                                          "shortName": lease.get("short_name")},
                              remainingMs=max(0, int(lease["expires_at"]) - int(lease["last_activity_at"])
                                              if lease.get("expires_at") else 0),
                              expiresAt=lease.get("expires_at"))
    busy = _busy(store, instance_id, dsh_session_id)
    if busy:
        existing = _existing_send(store, wb_session_id, client_message_id, text)
        if existing:
            return existing
        raise errors.conflict(errors.SESSION_BUSY, "该 DSH 会话有一条投递尚未落定",
                              occupiedBy={"wbSessionId": busy["wb_session_id"],
                                          "requestId": busy["request_id"],
                                          "sendState": busy["send_state"]},
                              remainingMs=None, expiresAt=lease.get("expires_at"))

    request, created = reqs.begin(store, wb_session_id, client_message_id, text, instance_id,
                                  dsh_session_id, lease.get("workspace_id"),
                                  lease_id=lease["lease_id"], generation=lease["generation"])
    if not created:
        return {"request": reqs.public(request, reqs.evidence_get(store, request["request_id"])),
                "replayed": True}

    prompt_request_id = "wd-%s" % request["request_id"][-18:]
    envelope_rpc_id = None
    reqs.mark_dispatching(store, request["request_id"], prompt_request_id, "")
    try:
        res = dsh_write.send(gw, dsh_session_id, text, request_id=prompt_request_id,
                             owner=wb_session_id, envelope_rpc_id=None)
        envelope_rpc_id = res.get("rpcId")
        if envelope_rpc_id:
            store.conn.execute("UPDATE request SET rpc_envelope_id=? WHERE request_id=?",
                               (envelope_rpc_id, request["request_id"]))
            store.conn.commit()
        request = reqs.mark_accepted(store, request["request_id"])
        leases.touch(store, lease["lease_id"])
        if first_send:
            # 首发已受理 → 解除三步门禁；之后按普通会话语义走
            store.prep_delete(instance_id, dsh_session_id)
            logx.log("session.first_send", "首次发送已受理，解除建会话门禁",
                     instanceId=instance_id, dshSessionId=dsh_session_id,
                     leaseId=lease["lease_id"], generation=lease["generation"])
    except errors.AppError as e:
        if e.code == errors.DSH_OFFLINE:
            reqs.mark_unknown(store, request["request_id"], "连不上 DSH：%s" % e.message)
            _notify_failure(store, request["request_id"], e.code, e.message)
            raise errors.AppError(504, errors.DELIVERY_UNKNOWN,
                                  "投递结果未知（DSH 无响应）",
                                  {"requestId": request["request_id"], "cause": e.message})
        # 2.0.9 / §3.2：失败时同一事务更新 send_state=failed、outcome=failed、upstream_error 非空
        # 2.0.9 修复：upstream_error / failure_code 取上游真值（优先 details.upstream.error），
        # 没有上游原文时才退回本次异常自带的 message/code。
        code, detail = _upstream_error_of(e)
        reqs.mark_failed(store, request["request_id"], detail, failure_code=code)
        _notify_failure(store, request["request_id"], code, detail)
        raise
    logx.log("send", "投递完成", req=request["request_id"], sid=dsh_session_id,
             lease=lease["lease_id"], source=target["source"])
    return {"request": reqs.public(request, None), "replayed": False,
            "lease": leases.public(lease)}


# ---------- 证据观察 ----------

def _observe_progress(store, request_id: str):
    try:
        row = store.conn.execute(
            "SELECT observe_before_seq, observe_scan_done FROM pending_notify "
            "WHERE request_id=?", (request_id,)).fetchone()
        return dict(row) if row is not None else None
    except Exception:  # noqa: BLE001 兼容无该表的极旧夹具
        return None


def _save_observe_progress(store, request_id: str, before_seq, scan_done: bool) -> None:
    with store.tx() as c:
        c.execute(
            "UPDATE pending_notify SET observe_before_seq=?, observe_scan_done=? "
            "WHERE request_id=?",
            (before_seq, 1 if scan_done else 0, request_id))


def _find_turn_end(events: list, admission_seq: int, turn_no):
    """找 admission 之后、确切属于 turn_no 的最早 turn/end；未知轮次不得通配。"""
    if not isinstance(turn_no, int):
        return None
    best = None
    for ev in events or []:
        if ev.get("type") != "turn/end":
            continue
        seq = ev.get("seq")
        if not isinstance(seq, int) or seq <= admission_seq:
            continue
        data = ev.get("data") or {}
        if data.get("turn") != turn_no:
            continue
        if best is None or seq < best["seq"]:
            best = ev
    return best


def _nearest_turn_start(events: list, admission_seq: int):
    """找 admission 之前最近的 turn/start（决定目标 user/message 属于哪一轮）。"""
    best = None
    for ev in events or []:
        if ev.get("type") != "turn/start":
            continue
        seq = ev.get("seq")
        if not isinstance(seq, int) or seq >= admission_seq:
            continue
        if best is None or seq > best["seq"]:
            best = ev
    return best


def _evidence_is_settled(evidence: dict) -> bool:
    """2.1.23 R-14：既有证据是否**合法配对**（可据此返回 complete）。

    判据与 `dsh_read._valid_turn_pair` 同源：turn/turnStartSeq/turnEndSeq/admissionSeq
    都必须是有效整数，且 `turnStartSeq < admissionSeq < turnEndSeq`。
    旧版误配写入的证据（两端无 turn、end 早于 admission）在这里被判为「未settled」，
    于是 observe 会重新走向上拉取与重新配对，而不是把错误终态当缓存返回。
    """
    if not isinstance(evidence, dict):
        return False
    turn = evidence.get("turn")
    start_seq = evidence.get("turnStartSeq")
    end_seq = evidence.get("turnEndSeq")
    admission = evidence.get("admissionSeq")
    if not all(isinstance(v, int) for v in (turn, start_seq, end_seq, admission)):
        return False
    return start_seq < admission < end_seq


def observe(store, request: dict, deadline: float | None = None) -> dict:
    """读事件并把 rpcId 配到轮次，写 request_evidence。不触发重发。

    deadline 为 time.monotonic() 截止时刻（恢复链分批观测用）；到期停止。
    长历史：把扫描边界存进 pending_notify，下次从该边界继续向更早翻页；
    未知轮次先向 admission 之前找最近 turn/start，找到确切 turn 后才允许匹配
    该 turn 的 turn/end，禁止用其他轮次的结束事件判定终态。
    """
    rid = request["request_id"]
    if request["send_state"] not in ("accepted", "dispatching", "unknown"):
        return {"evidence": reqs.evidence_get(store, rid), "coverage": "unavailable"}
    prompt_id = request.get("dsh_prompt_request_id")
    if not prompt_id:
        return {"evidence": reqs.evidence_get(store, rid), "coverage": "unavailable"}
    ev_existing = reqs.evidence_get(store, rid)
    # 2.1.23 R-14：只有「合法配对」的既有证据才允许直接返回 complete。
    # 旧版本可能写过 turnEndSeq 但归属不清（R-11/R-12 的误配），必须按新规则重判，
    # 不能让缓存提前返回把错误终态固化。
    if ev_existing and _evidence_is_settled(ev_existing):
        return {"evidence": ev_existing, "coverage": "complete",
                "reasonKind": (ev_existing.get("reason") or {}).get("kind")}
    gw = gateway(store, request["instance_id"])
    sid = request["dsh_session_id"]
    try:
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {"evidence": reqs.evidence_get(store, rid), "coverage": "unavailable",
                        "reason": "observe budget exhausted"}
            state = gw.session_state(sid, timeout=max(0.05, min(remaining, 15.0)))
        else:
            state = gw.session_state(sid)
        cursor = dsh_read.normalize_state(state)["cursor"]
    except errors.AppError as e:
        if e.code in (errors.DSH_REJECTED, errors.DSH_PROTOCOL_ERROR) and "not" in (e.message or "").lower():
            leases.mark_session_gone(store, request["instance_id"], sid)
            return {"evidence": reqs.evidence_get(store, rid), "coverage": "unavailable",
                    "sessionGone": True}
        raise

    def _done(events: list) -> bool:
        hits = dsh_read.find_user_messages(events, prompt_id)
        if not hits:
            return False
        paired = dsh_read.pair_turn(events, hits[0]["seq"])
        return paired.get("turnEndSeq") is not None

    # 2.0.9：按请求在事件流里的位置决定回扫深度。
    pages = OBSERVE_PAGES
    try:
        obs0 = ev_existing or {}
        start_seq = obs0.get("admissionSeq") or obs0.get("turnStartSeq")
        cursor_now = cursor or 0
        if isinstance(start_seq, int) and isinstance(cursor_now, int) and cursor_now > start_seq:
            need = int((cursor_now - start_seq) / max(1, OBSERVE_PAGE_SIZE)) + 3
            pages = max(OBSERVE_PAGES, min(need, OBSERVE_MAX_PAGES))
            logx.log("request.observe", "按跨度扩大回扫页数",
                     req=rid, span=cursor_now - start_seq, pages=pages)
    except Exception:  # noqa: BLE001 估算失败就用默认页数，不影响主流程
        pages = OBSERVE_PAGES

    progress = _observe_progress(store, rid)
    scan_done = bool(progress and progress.get("observe_scan_done"))
    start_before = None
    if progress and not scan_done and progress.get("observe_before_seq") is not None:
        start_before = progress.get("observe_before_seq")

    obs = ev_existing or {}
    admission = obs.get("admissionSeq")

    def _save_no_hit_progress(page_obj: dict, prev_before, prev_done: bool,
                              admission_floor=None):
        """无命中时推进/保存边界；扫描完成但新历史超过一批时要重新保存边界。"""
        events = page_obj.get("events") or []
        seqs = [e.get("seq") for e in events if isinstance(e.get("seq"), int)]
        if prev_done:
            if seqs and (page_obj.get("hasMore") or page_obj.get("coverage") == "partial"):
                if admission_floor is None or min(seqs) > admission_floor:
                    new_before, new_done = min(seqs), False
                else:
                    new_before, new_done = None, True
            else:
                new_before, new_done = None, True
        elif seqs and page_obj.get("hasMore"):
            if admission_floor is not None and min(seqs) <= admission_floor:
                new_before, new_done = None, True
            else:
                new_before, new_done = min(seqs), False
        elif seqs and page_obj.get("coverage") == "partial":
            new_before, new_done = min(seqs), False
        elif page_obj.get("coverage") == "partial":
            new_before, new_done = prev_before, False
        else:
            new_before, new_done = None, True
        _save_observe_progress(store, rid, new_before, new_done)
        return new_before, new_done

    # ---------- Phase 0：尚未定位目标 user/message ----------
    if not isinstance(admission, int):
        page = dsh_read.fetch_events(gw, sid, max_messages=OBSERVE_PAGE_SIZE,
                                     max_pages=pages, through_seq=cursor, stop_when=_done,
                                     deadline=deadline, before_seq=start_before)
        hits = dsh_read.find_user_messages(page["events"], prompt_id)
        if not hits:
            new_before, new_done = _save_no_hit_progress(page, start_before, scan_done)
            return {"evidence": reqs.evidence_get(store, rid),
                    "coverage": "partial", "reason": "rpcId 尚未出现在事件里",
                    "scanContinues": not new_done, "scanDone": new_done,
                    "scanBeforeSeq": new_before}
        seq = hits[0]["seq"]
        paired = dsh_read.pair_turn(page["events"], seq)
        # 2.1.23 R-10/R-11/R-12/R-13：只有合法配对才写 turnEndSeq 与 reason。
        # 归属不清（两端无 turn 号、end 早于 admission、turn/start 无轮次号）时
        # 只保留 turnStartSeq 之类的部分证据，**不写 turnEndSeq / reason**，
        # coverage 保持 partial、不落终态、不可 ACK。
        if paired.get("pairing") == "paired" and paired.get("turnEndSeq") is not None:
            ev = reqs.evidence_upsert(store, rid, seq, paired.get("turn"),
                                      paired.get("turnStartSeq"), paired.get("turnEndSeq"),
                                      paired.get("reason"),
                                      paired.get("association") or "matched")
            _save_observe_progress(store, rid, None, False)
            return {"evidence": ev, "coverage": "complete",
                    "reasonKind": paired.get("reasonKind"),
                    "providerHint": dsh_read.provider_hint(paired.get("reason"))}
        ev = reqs.evidence_upsert(store, rid, seq, paired.get("turn"),
                                  paired.get("turnStartSeq"), None, None,
                                  "unconfirmed")
        _save_observe_progress(store, rid, None, False)
        return {"evidence": ev, "coverage": "partial",
                "reason": "轮次归属不清（%s），不落终态" % (paired.get("pairing") or "unknown"),
                "pairing": paired.get("pairing")}

    # ---------- Phase A：已定位 admission，但缺 turn/start（轮次未知） ----------
    if not isinstance(obs.get("turn"), int) or obs.get("turnStartSeq") is None:
        if scan_done:
            return {"evidence": ev_existing, "coverage": "partial",
                    "reason": "turn/start 尚未确定（历史已扫完）",
                    "scanContinues": False, "scanDone": True, "scanBeforeSeq": None}
        page_start = dsh_read.fetch_events(
            gw, sid, max_messages=OBSERVE_PAGE_SIZE, max_pages=pages,
            through_seq=admission - 1,
            stop_when=lambda evs: _nearest_turn_start(evs, admission) is not None,
            deadline=deadline, before_seq=start_before)
        start_ev = _nearest_turn_start(page_start.get("events") or [], admission)
        if start_ev is None or not isinstance((start_ev.get("data") or {}).get("turn"), int):
            new_before, new_done = _save_no_hit_progress(page_start, start_before, scan_done)
            return {"evidence": reqs.evidence_get(store, rid), "coverage": "partial",
                    "reason": "turn/start 尚未出现在 admission 之前",
                    "scanContinues": not new_done, "scanDone": new_done,
                    "scanBeforeSeq": new_before}
        turn_no = (start_ev.get("data") or {}).get("turn")
        ev = reqs.evidence_upsert(store, rid, admission, turn_no, start_ev.get("seq"),
                                  None, None, obs.get("association") or "matched")
        _save_observe_progress(store, rid, None, False)
        obs = ev or {}
        scan_done = False
        start_before = None

    # ---------- Phase B：轮次已确定，只匹配确切 turn 的 turn/end ----------
    turn_no = obs.get("turn")
    admission = obs.get("admissionSeq")
    if not isinstance(turn_no, int) or not isinstance(admission, int):
        return {"evidence": reqs.evidence_get(store, rid), "coverage": "partial",
                "reason": "轮次尚未确定"}

    def _done_end(events: list) -> bool:
        return _find_turn_end(events, admission, turn_no) is not None

    page = dsh_read.fetch_events(gw, sid, max_messages=OBSERVE_PAGE_SIZE,
                                 max_pages=pages, through_seq=cursor, stop_when=_done_end,
                                 deadline=deadline, before_seq=start_before)
    end = _find_turn_end(page.get("events") or [], admission, turn_no)
    if end is not None:
        reason = ((end.get("data") or {}).get("reason"))
        ev = reqs.evidence_upsert(store, rid, admission, turn_no,
                                  obs.get("turnStartSeq"), end.get("seq"), reason,
                                  obs.get("association") or "matched")
        _save_observe_progress(store, rid, None, False)
        return {"evidence": ev, "coverage": "complete",
                "reasonKind": (reason or {}).get("kind") if isinstance(reason, dict) else None,
                "providerHint": dsh_read.provider_hint(reason)}
    new_before, new_done = _save_no_hit_progress(page, start_before, scan_done,
                                                 admission_floor=admission)
    return {"evidence": ev_existing, "coverage": "partial",
            "reason": "turn/end 尚未出现在事件里",
            "scanContinues": not new_done, "scanDone": new_done,
            "scanBeforeSeq": new_before}


# ---------- 连接与自检 ----------

def _connect_result(store, gw: DshGateway) -> dict:
    inst = instance_ensure(store, gw)
    caps = gw.capabilities()
    return {"instanceId": inst["instance_id"], "endpoint": gw.base_url,
            "verifiedAt": _now_ms(), "capabilities": caps}


def _swap_port(url: str, port: int) -> str:
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or "127.0.0.1"
    netloc = "%s:%d" % (host, port)
    return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def _fallback_connect(store, url: str, first_err) -> dict:
    """链接端口不通时：枚举 DSH 进程本机监听端口，用同一 token 逐个试一次。"""
    tried = _port_of(url)
    snap = portprobe.snapshot(exclude=(tried,))
    logx.log("connect.fallback", "链接端口不可用，尝试同 token 其它监听端口",
             level="WARN", endpoint=None, triedCount=len(snap.get("ports") or []),
             reason=snap.get("reason"))
    if snap.get("reason") != "ok":
        raise errors.AppError(first_err.http, first_err.code, first_err.message,
                              dict(first_err.details or {}, nextAction="paste_current_link",
                                   fallback={"reason": snap.get("reason"),
                                             "triedCount": 0}))
    last = first_err
    for port in snap.get("ports") or []:
        cand_url = _swap_port(url, port)
        cand = DshGateway("http://127.0.0.1:%d" % port)
        try:
            cookie_value = cand.login(cand_url)
            cand.session_list()          # 普通 200 不算成功，必须真拿到会话列表
        except errors.AppError as e:
            last = e
            logx.log("connect.candidate", "候选端口失败", level="WARN",
                     port=port, code=e.code, reason=e.message)
            continue
        authx.save(cand.base_url, cookie_value)
        logx.log("connect.fallback_ok", "候选端口连通", port=port)
        return _connect_result(store, cand)
    raise errors.AppError(last.http, last.code, last.message,
                          dict(last.details or {}, nextAction="paste_current_link",
                               fallback={"reason": "all_failed",
                                         "triedCount": len(snap.get("ports") or [])}))


def connect(store, browser_access_url: str) -> dict:
    """按粘贴的浏览器访问链接登录，并验证真的能取到会话列表。"""
    raw = (browser_access_url or "").strip()
    if not raw:
        raise errors.invalid("缺少 browserAccessUrl")
    gw = DshGateway(_prefs_base() or "http://127.0.0.1")
    try:
        authx.login(gw, raw)
        gw.session_list()
    except errors.AppError as e:
        # 链接格式错、凭据被明确拒绝：不扩散到其它端口
        if e.http == 400 or e.code in (errors.DSH_AUTH_REQUIRED, errors.DSH_PROTOCOL_UNSUPPORTED):
            raise
        return _fallback_connect(store, raw, e)
    return _connect_result(store, gw)


def _now_ms() -> int:
    from .store import now_ms
    return now_ms()


def dsh_status(store) -> dict:
    """连接状态：unconfigured / auth_required / connected / offline，只做探测不落状态。"""
    try:
        gw = gateway(store)
    except errors.AppError as e:
        state = "unconfigured" if e.code == errors.DSH_UNCONFIGURED else "auth_required"
        inst = store.instance_first()
        return {"state": state, "instanceId": (inst or {}).get("instance_id"),
                "lastOkAt": None, "error": {"code": e.code, "message": e.message}}
    inst = store.instance_first()
    try:
        gw.session_list()
    except errors.AppError as e:
        return {"state": "offline", "instanceId": (inst or {}).get("instance_id"),
                "lastOkAt": None, "error": {"code": e.code, "message": e.message}}
    return {"state": "connected", "instanceId": (inst or {}).get("instance_id"),
            "lastOkAt": _now_ms(), "error": None}
# ---------- 2.0.8：目录 / 角色 / 带选型建会话 ----------

DEFAULT_SAMPLE_TIMEOUT = 6.0   # select 后读默认模型的短时预算（秒）


def model_catalog(store, instance_id: str | None = None) -> dict:
    """读 DSH 模型目录并投影脱敏。只读，不选模型、不改默认。"""
    gw = gateway(store, instance_id)
    proj = models.fetch(gw)
    return proj


def config_roles(store) -> dict:
    """GET /v2/config 用的**有效映射**（2.1.23 ROLE-5）。

    缺 testing 键时在这里内存补默认；**不落库**、不改 revision（ROLE-3）。
    刻意只读：本函数除了读库什么都不做。
    """
    raw = (store.config() or {}).get("roles") or {}
    rolesx.log_diagnostics(raw, where="config.roles.get")
    return rolesx.effective(raw)


def patch_roles(store, raw, expected_revision: int, instance_id: str | None = None,
                extra_changes: dict | None = None) -> dict:
    """PATCH 里的 roles：按键更新、原子提交、只 +1 revision。目录不可读则不落库。

    - 合并基准取**持久化原始映射**，保证「缺键保留」而不是被有效映射的默认固化（ROLE-3/6）。
    - 只提交 {thinking,coding} 的旧客户端保存**不会**清掉已设的 testing（ROLE-11），
      因为 patch 里没出现的键一律沿用 current。
    - extra_changes 把同一次 PATCH 里的其它字段一起提交，保证 revision 只加一（ROLE-9）。
    """
    patch = rolesx.parse_patch(raw)
    current = (store.config() or {}).get("roles") or {}
    if not isinstance(current, dict):
        current = {}
    # ROLE-1 相关：缺 testing 键时 current 里没有它 → patch 里带 null 才是「显式清空」
    touched: list = []
    needs_catalog = any(value is not None for value in patch.values())
    proj = models.fetch(gateway(store, instance_id)) if needs_catalog else None
    merged = rolesx.merge(current, patch, proj, touched)
    changes = dict(extra_changes or {})
    changes["roles"] = merged
    cfg = store.config_update(expected_revision, changes)
    logx.log("config.roles", "角色绑定已更新",
             roles={k: (v or None) for k, v in merged.items()},
             touched=sorted(set(touched)),
             revision=cfg.get("revision"))
    return cfg


def _parse_selection(raw) -> dict:
    if not isinstance(raw, dict):
        raise errors.AppError(400, errors.INVALID_SELECTION,
                              "selection 必须是对象 {provider,model,reasoningEffort?}",
                              got=type(raw).__name__)
    provider = raw.get("provider")
    model = raw.get("model")
    if not isinstance(provider, str) or not provider.strip():
        raise errors.AppError(400, errors.INVALID_SELECTION, "selection.provider 必须是非空字符串")
    if not isinstance(model, str) or not model.strip():
        raise errors.AppError(400, errors.INVALID_SELECTION, "selection.model 必须是非空字符串")
    out = {"provider": provider.strip(), "model": model.strip()}
    effort = raw.get("reasoningEffort")
    if effort is not None:
        if not isinstance(effort, str) or not effort.strip():
            raise errors.AppError(400, errors.INVALID_SELECTION,
                                  "selection.reasoningEffort 必须是非空字符串，或整个省略")
        out["reasoningEffort"] = effort.strip()
    return out


def _triple(sel) -> tuple:
    sel = sel or {}
    return (sel.get("provider"), sel.get("model"), sel.get("reasoningEffort"))


def _same_selection(a, b) -> bool:
    return bool(a) and bool(b) and _triple(a) == _triple(b)


def _sample_default(gw) -> dict | None:
    """读一次目录默认模型；失败返回 None（不猜、不用 selected 伪造）。"""
    try:
        raw = gw.model_catalog()
    except errors.AppError:
        return None
    return models.resolve_default(models.project(raw))


def _default_observation(target, before, after) -> tuple:
    """(defaultChanged|null, defaultObservation)。"""
    if after is None:
        return None, "unavailable"
    if _same_selection(after, target):
        return (not _same_selection(before, target)), "matched"
    if _same_selection(after, before):
        return None, "pending"
    return None, "concurrent"


def _restore_default(gw, workspace_id: str, before: dict | None, selected: dict | None,
                     after: dict | None) -> dict:
    """把 DSH 部署默认模型还原成 before（规格 §2.6）。

    返回 {state, errorCode, errorMessage, _defaultAfter}，state ∈
    restored|failed|unavailable|notNeeded。**任何失败都不影响建会话主流程。**

    手法（实测得出，不是猜）：
      session/selectModel 会同时改「该会话模型」和「全局默认模型」；DSH 没有独立的
      「只设默认」RPC（session/modelDefault 等全部 404）。所以用一个**一次性临时会话**
      选回 before 三元组，让全局默认回落，目标会话的选型不受影响。
      实测验证：目标会话的 model/selection 事件保持 selected 不变，catalog.default 回到 before。
    """
    if not isinstance(before, dict) or not before.get("provider") or not before.get("model"):
        return {"state": "unavailable", "errorCode": None, "errorMessage": None,
                "_defaultAfter": after}
    if _same_selection(before, selected) or _same_selection(before, after):
        # 选型没改过默认，或默认本来就是这个值：无需恢复
        return {"state": "notNeeded", "errorCode": None, "errorMessage": None,
                "_defaultAfter": after}
    probe_sid = "session-wdrestore-%s" % uuid.uuid4()
    try:
        gw.session_create(workspace_id, session_id=probe_sid)
    except errors.AppError as e:
        return {"state": "failed", "errorCode": e.code,
                "errorMessage": (e.message or "")[:200], "_defaultAfter": after}
    try:
        gw.select_model(probe_sid, before["provider"], before["model"],
                        before.get("reasoningEffort"))
    except errors.AppError as e:
        return {"state": "failed", "errorCode": e.code,
                "errorMessage": (e.message or "")[:200], "_defaultAfter": after}
    # 采样确认（DSH 内部异步落盘，稍等一下再读一次）
    after2 = after
    for _ in range(6):
        time.sleep(0.4)
        after2 = _sample_default(gw)
        if _same_selection(after2, before):
            break
    ok = _same_selection(after2, before)
    logx.log("session.default_restore",
             "默认模型恢复" if ok else "默认模型恢复未生效",
             probe=probe_sid, state="restored" if ok else "failed",
             before=before.get("provider"), afterProvider=(after2 or {}).get("provider"))
    return {"state": "restored" if ok else "failed",
            "errorCode": None if ok else "RESTORE_NOT_APPLIED",
            "errorMessage": None if ok else "选回原默认后采样仍未回到原值",
            "_defaultAfter": after2}


def _first_send_gate(store, instance_id: str, dsh_session_id: str, body: dict,
                     wb_session_id: str):
    """首发门禁：返回 prep 行表示这次是绑定首发；None 表示无门禁。"""
    row = store.prep_get(instance_id, dsh_session_id)
    if not row:
        return None
    state = row.get("state") or ""
    if state != "awaiting_first_send":
        raise errors.conflict(errors.SESSION_PREPARING,
                              "该会话正在建会话/选型，暂不接受新的投递",
                              instanceId=instance_id, dshSessionId=dsh_session_id,
                              state=state, operationId=row.get("operation_id"),
                              nextAction="retry_later")
    if (row.get("wb_session_id") or "") != wb_session_id:
        raise errors.conflict(errors.SESSION_BUSY,
                              "该会话刚建好，正等它的主人发首条消息",
                              instanceId=instance_id, dshSessionId=dsh_session_id,
                              state=state, operationId=row.get("operation_id"),
                              nextAction="retry_later")
    lease_id = body.get("leaseId")
    generation = body.get("generation")
    bad = (not isinstance(lease_id, str) or not lease_id.strip() or generation is None)
    if not bad:
        try:
            bad = int(generation) != int(row.get("generation"))
        except (TypeError, ValueError):
            bad = True
        bad = bad or lease_id.strip() != (row.get("lease_id") or "")
    if bad:
        raise errors.conflict(errors.FIRST_SEND_REQUIRED,
                              "首次发送必须显式带 dshSessionId + leaseId + generation（取自建会话结果）",
                              instanceId=instance_id, dshSessionId=dsh_session_id,
                              leaseId=row.get("lease_id"), generation=row.get("generation"),
                              operationId=row.get("operation_id"))
    return row


def _upstream_error_of(exc: "errors.AppError") -> tuple:
    """从投递异常里取出 (failureCode, upstreamError) 的**真值**。

    优先级：
      1. details.upstream.error.{code,message} —— 上游原始错误对象（最常见）
      2. details.upstream.{code,message}      —— 有些路径把错误摊平一层
      3. details.body                          —— 上游返回的原始 body 文本
      4. exc.code / exc.message                —— 看门狗自己归类的码与话术
    绝不编造：全都没有真值时才退回第 4 档，且那是看门狗自己的话，不是上游原文。
    """
    details = exc.details if isinstance(exc.details, dict) else {}
    upstream = details.get("upstream")
    if isinstance(upstream, dict):
        err = upstream.get("error")
        if isinstance(err, dict):
            code, message = reqs.failure_of_evidence({"reason": {"error": err}})
            if code or message:
                return (code or exc.code), (message or exc.message)
        code = upstream.get("code")
        message = upstream.get("message")
        if isinstance(code, str) and code.strip():
            return code.strip()[:reqs.FAILURE_CODE_MAX], (
                (message.strip()[:reqs.UPSTREAM_ERROR_MAX] if isinstance(message, str)
                 and message.strip() else exc.message))
    body = details.get("body")
    if isinstance(body, str) and body.strip():
        return exc.code, body.strip()[:reqs.UPSTREAM_ERROR_MAX]
    return exc.code, exc.message


def _notify_failure(store, request_id: str, error_code: str, message: str) -> None:
    """失败通知：写 request_failure_notice + 调用方收件箱系统留言（失败不影响主流程）。

    2.0.9 修复（WD-014 后半）：通知要带真实错误内容。
    错误来源优先取证据里的 reason.error（上游原文，如 402 余额不足），
    证据还没到时退回本次异常自带的 message/code。
    """
    try:
        row = reqs.get(store, request_id)
        if not row:
            return
        code, detail = reqs.failure_of_evidence(reqs.evidence_get(store, request_id))
        failures.record(store, row,
                        code or error_code or "DELIVERY_FAILED",
                        message or "",
                        detail=detail or message or "")
    except Exception:  # noqa: BLE001 通知失败不能让原始错误被吞掉
        logx.log("failure.notice", "失败通知写入异常", level="WARN", req=request_id)


def _onboarding(store, instance_id: str, dsh_session_id, role) -> dict:
    """建会话 onboarding（规格 §5.2）。

    thinking 与 coding 都跑在 DSH 里，所以 promptUrl 恒为 /v2/prompts/dsh，与 role 无关；
    /v2/prompts/workbuddy 只供 WorkBuddy 侧调用方取用，不出现在这里。
    判据是真值：session_prep 里还有该会话的「等首发」记录 → required=true；
    首发被受理后 prep 记录被删 → required=false。查不到会话就按未首发处理（给出教材更安全）。
    """
    required = True
    if dsh_session_id:
        try:
            prep = store.prep_get(instance_id, dsh_session_id)
        except Exception:  # noqa: BLE001 查询失败按未首发处理
            prep = {"state": "unknown"}
        required = prep is not None
    return {"required": bool(required),
            "reason": "prompt_required" if required else "first_send_accepted",
            "action": "GET /v2/prompts/dsh",
            "promptUrl": "/v2/prompts/dsh",
            "role": role}


# 2.1.24 §2.4：自动改名的超时上限（秒）。手工改名仍走 session_rename 的默认 20 秒。
AUTO_TITLE_TIMEOUT_SEC = 2.0


def _try_auto_title(store, gw, sid: str, title: str, role, instance_id: str,
                    operation_id: str) -> dict:
    """尽力把冻结标题写进 DSH 会话。**任何失败都不影响建会话结果**。

    只在改名这一小范围捕获普通异常、超时、回执不符：
      - 成功（回执 title 与期望一致）→ 记 state=renamed；
      - 回执不符 → state=unknown（可能已生效，但无法确认；不重复提交）；
      - 超时 → state=timeout（可能已生效，同样不重试）；
      - 其它异常 → state=failed。
    一律只记 `session.auto_title` 日志：operationId / instanceId / sid / role /
    期望标题 / 耗时 / 错误码或类型 / 结果。日志脱敏（不含凭据、不含正文），
    且日志本身失败也不推翻建会话成功。

    超时可能已生效，所以这里**绝不重试**、也绝不后台补写。
    """
    t0 = time.monotonic()
    try:
        out = gw.session_rename(sid, title, timeout=AUTO_TITLE_TIMEOUT_SEC)
    except errors.AppError as exc:
        ms = int((time.monotonic() - t0) * 1000)
        state = "timeout" if (exc.code or "").lower().endswith("timeout") else "failed"
        _log_auto_title(state, operation_id, instance_id, sid, role, title, ms,
                        error="%s:%s" % (exc.http, exc.code))
        return {"state": state, "title": title, "ms": ms, "error": exc.code}
    except Exception as exc:  # noqa: BLE001 改名失败不许推翻建会话
        ms = int((time.monotonic() - t0) * 1000)
        state = "timeout" if isinstance(exc, TimeoutError) else "failed"
        _log_auto_title(state, operation_id, instance_id, sid, role, title, ms,
                        error=type(exc).__name__)
        return {"state": state, "title": title, "ms": ms, "error": type(exc).__name__}
    ms = int((time.monotonic() - t0) * 1000)
    got = (out or {}).get("title")
    if got != title:
        _log_auto_title("unknown", operation_id, instance_id, sid, role, title, ms,
                        error="receipt_mismatch")
        return {"state": "unknown", "title": title, "ms": ms, "error": "receipt_mismatch"}
    _log_auto_title("renamed", operation_id, instance_id, sid, role, title, ms)
    return {"state": "renamed", "title": title, "ms": ms, "error": ""}


def _log_auto_title(state: str, operation_id: str, instance_id: str, sid: str,
                    role, title: str, ms: int, error: str = "") -> None:
    """自动改名的唯一日志出口。字段固定、脱敏；日志故障不向上抛。"""
    try:
        logx.log("session.auto_title", "自动改会话标题",
                 result=state, operationId=operation_id, instanceId=instance_id,
                 sid=sid, role=role, expectedTitle=title, ms=ms, error=error)
    except Exception:  # noqa: BLE001
        pass


def create_session_selected(store, body: dict, wb_session_id: str) -> tuple:
    """POST /v2/sessions：冻结角色 → 预留 sessionId → create → selectModel → 首发保护。"""
    if not isinstance(body, dict):
        raise errors.invalid("请求体必须是对象")
    operation_id = body.get("operationId")
    if not isinstance(operation_id, str) or not operation_id.strip():
        raise errors.invalid("缺少 operationId")
    operation_id = operation_id.strip()
    workspace_id = body.get("workspaceId")
    if not isinstance(workspace_id, str) or not workspace_id.strip():
        raise errors.invalid("缺少 workspaceId")
    workspace_id = workspace_id.strip()
    role = body.get("role")
    selection_raw = body.get("selection")
    if (role is None) == (selection_raw is None):
        raise errors.invalid("role 与 selection 必须二选一")
    if role is not None:
        if not isinstance(role, str) or role.strip() not in rolesx.ROLE_KEYS:
            # 2.0.9：非法角色属于客户端输入错误 → 400（旧版曾落到 500）
            raise errors.AppError(400, errors.INVALID_ROLE, "未知角色：%r" % (role,),
                                  {"field": "role", "allowed": list(rolesx.ROLE_KEYS)})
        role = role.strip()
        selection = None
    else:
        selection = _parse_selection(selection_raw)
    instance_id_in = body.get("instanceId")
    if instance_id_in is not None and not isinstance(instance_id_in, str):
        raise errors.invalid("instanceId 必须是字符串")

    if instance_id_in:
        instance_of(store, instance_id_in)  # 未知实例 → 400
    gw = gateway(store, instance_id_in)
    instance_id = instance_ensure(store, gw)["instance_id"]

    payload = {"workspaceId": workspace_id, "role": role, "selection": selection,
               "instanceId": instance_id_in}
    ph = st.payload_hash(json.dumps(payload, sort_keys=True, ensure_ascii=False))
    intent, created, frozen = store.intent_begin_frozen(
        wb_session_id, instance_id, workspace_id, operation_id, ph,
        role=role, selection=selection)
    if not created:                        # 重放：同参回原结果，异参 409
        if intent.get("payload_hash") and intent.get("payload_hash") != ph:
            raise errors.conflict(errors.IDEMPOTENCY_CONFLICT,
                                  "同一 operationId 已用于不同参数的建会话请求",
                                  operationId=operation_id)
        outcome = intent.get("result_json")
        if outcome:
            result = json.loads(outcome)
            result["replayed"] = True
            # 2.0.9：首发状态可能已经变了（重放时重新算 onboarding，不用落库的旧值）
            sid0 = result.get("sessionId")
            result["onboarding"] = _onboarding(store, instance_id, sid0, role)
            return 200, result
        state = intent.get("state") or "creating"
        if state in ("created", "selected"):
            raise errors.conflict(errors.CREATE_IN_PROGRESS,
                                  "该 operationId 的建会话仍在进行，可轮询查询",
                                  operationId=operation_id, state=state,
                                  sessionId=intent.get("created_session_id"))
        raise errors.conflict(errors.CREATE_RESULT_UNKNOWN,
                              "该 operationId 的建会话结果未知，未自动重试",
                              operationId=operation_id, state=state,
                              sessionId=intent.get("created_session_id"),
                              nextAction="query_operation")

    target = frozen.get("selection")
    config_revision = frozen.get("revision")
    # 2.1.24 §2/§4：本次冻结的显示标题。重放走上面的分支，不重算；
    # 只传 selection 的「仅本次」调用不命名（frozen 里没有这个键）。
    display_title = (frozen.get("displayTitle") or "").strip()
    if not target:
        store.intent_update(intent["intent_id"], "failed", upstream_error="角色没有配置")
        raise errors.conflict(errors.ROLE_UNCONFIGURED, "角色没有配置供应商与模型",
                              role=role, nextAction="configure_role")

    # 目录实时校验：provider 读不到≠模型被删（走 503，不判 400、不建会话）
    # 2.1.24 §2：内部字段 `_displayTitle` 在这里就被剥掉——绝不进模型校验、
    # 绝不进上游 select 参数、也绝不进公开 selected。
    proj = models.fetch(gw)
    selection_norm = models.validate(proj, st.strip_display_title(target))

    default_before = models.resolve_default(proj)
    reserved = "session-%s" % uuid.uuid4()
    store.intent_update(intent["intent_id"], "creating")
    store.prep_begin(instance_id, reserved, wb_session_id, "preparing", operation_id)

    try:
        value = gw.session_create(workspace_id, session_id=reserved)
    except errors.AppError as e:
        msg = (e.message or "")
        if e.code in (errors.DSH_REJECTED, errors.DSH_PROTOCOL_ERROR) and "workspace" in msg.lower():
            store.intent_update(intent["intent_id"], "failed", upstream_error=msg)
            store.prep_delete(instance_id, reserved)
            raise errors.AppError(404, errors.WORKSPACE_GONE,
                                  "工作区已不存在：%s" % workspace_id,
                                  {"workspaceId": workspace_id, "upstream": msg})
        store.intent_update(intent["intent_id"], "unknown", upstream_error=msg)
        store.prep_set_state(instance_id, reserved, "unknown")
        raise errors.AppError(504, errors.CREATE_RESULT_UNKNOWN,
                              "建会话回执未知，未自动重试",
                              operationId=operation_id, sessionId=reserved,
                              nextAction="query_operation")

    sid = (value or {}).get("sessionId") or reserved
    store.intent_update(intent["intent_id"], "created", created_session_id=sid)
    if sid != reserved:
        store.prep_begin(instance_id, sid, wb_session_id, "preparing", operation_id)

    try:
        gw.select_model(sid, selection_norm["provider"], selection_norm["model"],
                        selection_norm.get("reasoningEffort"))
    except errors.AppError as e:
        store.intent_update(intent["intent_id"], "failed" if e.http < 500 else "unknown",
                            upstream_error=e.message)
        store.prep_set_state(instance_id, sid, "select_failed")
        raise errors.AppError(e.http, e.code,
                              "会话已建好，但选型失败：%s" % (e.message or ""),
                              dict(e.details or {}, operationId=operation_id, sessionId=sid,
                                   confirmedStage="create", nextAction="release_session"))

    default_after = _sample_default(gw)
    changed, observation = _default_observation(selection_norm, default_before, default_after)
    # 2.0.10 / §2.6：把 DSH 的部署默认模型还原回建会话之前的值。
    # 为什么必须用临时会话：session/selectModel 会**同时**改「本会话模型」和「全局默认模型」，
    # 直接在目标会话上选回原默认会把派活选型改坏（实测确认）。所以另起一个一次性会话
    # 选回原默认三元组，让全局默认回落，目标会话的选型保持不动。
    restore = _restore_default(gw, workspace_id, default_before, selection_norm, default_after)
    default_after_restored = restore.pop("_defaultAfter", default_after)
    default_restored = restore.get("state") == "restored"

    # 2.1.24 §2.3：选型成功、默认已恢复、prep 仍为 preparing 时，对**目标 sid** 调一次
    # session/rename，把冻结串写成 DSH 会话标题。纯尽力：失败/超时/回执不符只记日志，
    # 绝不阻断建会话，也绝不谎报上游已改。不探测 create 的 title 能力、不二次 create、
    # 不绕经对外 PATCH；手工改名接口保持原样。
    auto_title = {"state": "skipped", "title": display_title, "ms": 0, "error": ""}
    if display_title:
        auto_title = _try_auto_title(store, gw, sid, display_title, role,
                                     instance_id, operation_id)

    table = workspace_table()
    path = (table.get(workspace_id) or {}).get("path")
    # 2.1.24 §4：short_name 用第 2 节的冻结串（改名失败也用它）。
    # 无角色（只传 selection）沿用旧 fallback（leases.create_or_renew 内部取 sid 尾码）。
    lease = leases.create_or_renew(store, wb_session_id, instance_id, sid, workspace_id,
                                   workspace_path=path,
                                   short_name=(display_title or None))
    store.prep_set_state(instance_id, sid, "awaiting_first_send",
                         lease_id=lease["lease_id"], generation=lease["generation"])
    store.intent_update(intent["intent_id"], "selected")

    result = {"operationId": operation_id, "sessionId": sid, "leaseId": lease["lease_id"],
              "generation": lease["generation"], "workspaceId": workspace_id,
              "selected": selection_norm, "role": role, "configRevision": config_revision,
              "defaultBefore": default_before, "defaultAfter": default_after,
              "defaultChanged": changed,
              # 2.0.10：defaultObservation 从字符串扩展为对象（旧字符串放 legacyObservation）
              "defaultObservation": {"selectionBefore": default_before,
                                     "selectionAfter": default_after_restored,
                                     "restore": {"state": restore.get("state"),
                                                 "errorCode": restore.get("errorCode"),
                                                 "errorMessage": restore.get("errorMessage")}},
              "legacyObservation": observation,
              "defaultRestored": default_restored,
              "firstSendPending": True, "replayed": False,
              "defaultSampledAt": _now_ms(),
              # 2.0.9 / §5.2：建会话一律是 DSH 侧会话，promptUrl 恒为 /v2/prompts/dsh
              "onboarding": _onboarding(store, instance_id, sid, role)}
    store.intent_set_result(intent["intent_id"], result)
    logx.log("session.create_selected", "已建会话并按角色选型", sid=sid, role=role,
             operationId=operation_id, defaultChanged=changed, observation=observation,
             displayTitle=display_title or "-", autoTitle=auto_title.get("state"))
    return 201, result

