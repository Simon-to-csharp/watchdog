# -*- coding: utf-8 -*-
# 管什么：16 个 /v2 接口的请求校验与响应组装（参数→service/store 调用→契约对象）。
# 不管什么：不做 HTTP 传输、不做路由匹配、不发 DSH RPC（全部经 service 层）。
"""接口处理器。每个 handler 签名统一：(ctx, params, query, body) -> (status, data)。"""

from __future__ import annotations

from . import auth as authx
from . import dsh_read, errors, events, failures, inbox as inbx, leases, logx, models, notifications, requests as reqs
from . import roles as rolesx, service, store as st, usage as usagex

APP_VERSION_FALLBACK = "0.0.0"
PROTOCOL_VERSION = "2"


# ---------- 小工具 ----------

def _q(query: dict, key: str):
    v = query.get(key)
    return v[0] if isinstance(v, list) and v else v


def _need_str(value, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise errors.invalid("%s 不能为空" % name)
    return value.strip()


def _int(value, name: str, default=None):
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        raise errors.invalid("%s 必须是整数" % name)


def _int_range(value, name: str, default: int, lo: int, hi: int) -> int:
    n = _int(value, name, default)
    if n is None or n < lo or n > hi:
        raise errors.invalid("%s 必须在 %d..%d" % (name, lo, hi))
    return n


def _bool_arg(value, name: str, default: bool) -> bool:
    if value is None or value == "":
        return default
    text = str(value).strip().lower()
    if text in ("1", "true", "yes"):
        return True
    if text in ("0", "false", "no"):
        return False
    raise errors.invalid("%s 必须是 0/1 或 true/false" % name)


def _instance_arg(store, raw) -> str:
    """instanceId 可选（M5 复核 §2）：显式给了用给的；省略则按 默认实例 → 唯一实例 → 最近活跃 逐级回退。
    多实例时不报 400，避免再次把 UI 卡死；响应里带回实际使用值，调用方可自查。"""
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    cfg = store.config()
    if cfg.get("defaultInstanceId"):
        return cfg["defaultInstanceId"]
    rows = store.instance_all()
    if not rows:
        raise errors.AppError(503, errors.DSH_UNCONFIGURED, "还没有可用的 DSH 实例")
    return rows[0]["instance_id"]


def _require_caller(ctx) -> str:
    """2.1.0 / N-001：调用方身份的唯一来源是请求头 X-Wb-Session-Id。

    路由声明 auth=session 后，server 已经拦掉了缺头请求；这里再兜一次，
    防止有人漏改路由声明时静默退化成匿名身份。
    """
    caller = (ctx.get("wb_session_id") or "").strip()
    if not caller:
        raise errors.AppError(401, errors.CLIENT_AUTH_REQUIRED,
                              "缺少调用方身份：请求头 X-Wb-Session-Id")
    return caller


def _wb(ctx, body=None) -> str:
    """历史辅助函数：仍供不属 N-001 范围的内部调用使用，但不允许再回退成匿名。"""
    return _require_caller(ctx)


# ---------- 状态 / 配置 ----------

def h_state(ctx, params, query, body):
    store = ctx["store"]
    cfg = store.config()
    inst = store.instance_first()
    dsh = service.dsh_status(store)
    # 2.0.9 / 规格 §3.3：全局计数保留（scope=global），另给调用方自己的计数
    counts = {"available": len(inbx.list_by_state(store, "available", limit=1000)),
              "claimed": len(inbx.list_by_state(store, "claimed", limit=1000)),
              "scope": "global"}
    caller = ctx.get("wb_session_id") or _q(query, "wbSessionId") or "__local__"
    counts["forCaller"] = inbx.counts_for(store, caller)
    web = (inst or {}).get("last_verified_endpoint")
    return 200, {"protocolVersion": PROTOCOL_VERSION,
                 "relay": {"instanceId": (inst or {}).get("instance_id"),
                           "baseUrl": web},
                 "dsh": dict(dsh or {}, webUrl=web), "inbox": counts,
                 "config": {"revision": cfg["revision"],
                            "defaultInstanceId": cfg["defaultInstanceId"],
                            "defaultWorkspaceId": cfg["defaultWorkspaceId"],
                            "defaultSessionId": cfg["defaultSessionId"],
                            "idleTimeoutMinutes": cfg["idleTimeoutMinutes"]},
                 # 2.0.9：最近 20 条当前调用方失败投递（只含稳定字段）
                 "recentFailures": failures.recent_failures(store, caller)}


CONFIG_KEYS = ("revision", "defaultInstanceId", "defaultWorkspaceId",
              "defaultSessionId", "idleTimeoutMinutes", "roles")


def _dsh_web_url(store) -> str | None:
    """DSH Web GUI 的地址（最近一次验证通过的端点）。不是看门狗自己的地址。"""
    inst = store.instance_first()
    return (inst or {}).get("last_verified_endpoint") or None


def _config_public(cfg, store=None):
    """GET/PATCH /v2/config 的统一回包：默认设置 + 角色绑定。

    2.1.23 #3：roles 现在是三个键（thinking/coding/testing）。这里返回**有效映射**——
    缺 testing 键时补用户指定的默认选型（内存补，不落库、不改 revision，ROLE-1/3/5）。
    与建会话冻结（store.intent_create 用 rolesx.effective）共用同一份规则。

    2.0.9 / WDS-05：DSH 网页地址的 canonical 字段是 dsh.webUrl；
    旧字段 relay.baseUrl 保留一版（含义同样是 DSH 网页地址），供旧客户端回读。
    """
    out = {k: cfg[k] for k in CONFIG_KEYS if k in cfg}
    raw_roles = out.get("roles")
    rolesx.log_diagnostics(raw_roles, where="config.roles.get")
    out["roles"] = rolesx.effective(raw_roles)
    if store is not None:
        web = _dsh_web_url(store)
        out["dsh"] = {"webUrl": web}
        out["relay"] = {"baseUrl": web}
    return out


def h_config_get(ctx, params, query, body):
    return 200, _config_public(ctx["store"].config(), ctx["store"])


def h_config_patch(ctx, params, query, body):
    store = ctx["store"]
    if not isinstance(body, dict):
        raise errors.invalid("请求体必须是 JSON 对象")
    if "revision" not in body or body.get("revision") is None or body.get("revision") == "":
        raise errors.invalid("必须带 revision（乐观锁）")
    revision = _int(body.get("revision"), "revision")
    changes = {}
    for key in ("defaultInstanceId", "defaultWorkspaceId", "defaultSessionId",
                "idleTimeoutMinutes"):
        if key in body:
            changes[key] = body[key]
    reset = body.get("resetRouteFor")
    if reset is not None:
        wbs = reset if isinstance(reset, list) else [reset]
        for wb in wbs:
            if not isinstance(wb, str) or not wb.strip():
                raise errors.invalid("resetRouteFor 必须是 wbSessionId 或数组")
        for wb in wbs:
            leases.route_set(store, wb.strip(), last_lease_id=None, pending_new_intent_id=None)
    if "roles" in body:
        # 角色与其它字段同一次提交：只 +1 revision，任一失败整体不落库
        cfg = service.patch_roles(store, body.get("roles"), revision,
                                  _instance_arg(store, _q(query, "instanceId")),
                                  extra_changes=changes)
        logx.log("config.patch", "配置已更新",
                 changes=sorted(list(changes.keys()) + ["roles"]), revision=cfg["revision"])
        return 200, _config_public(cfg, store)
    if not changes:
        if "resetRouteFor" in body:
            logx.log("config.patch", "已重置路由", changes=["resetRouteFor"],
                     revision=store.config()["revision"])
        return 200, _config_public(store.config(), store)
    cfg = store.config_update(revision, changes)
    logx.log("config.patch", "配置已更新", changes=sorted(changes.keys()),
             revision=cfg["revision"])
    return 200, _config_public(cfg, store)


# ---------- 模型目录 / 建会话（2.0.8） ----------

def h_models(ctx, params, query, body):
    """GET /v2/models：投影 session/modelCatalog，只读不选模型。"""
    store = ctx["store"]
    instance_id = _instance_arg(store, _q(query, "instanceId"))
    service.instance_of(store, instance_id)
    data = service.model_catalog(store, instance_id)
    logx.log("models.list", "模型目录已读取",
             instanceId=instance_id, count=len(data.get("groups") or []),
             failures=len(data.get("failures") or []))
    return 200, data


def h_sessions_create(ctx, params, query, body):
    """POST /v2/sessions：按角色或显式选型建会话（create→selectModel→首发保护）。"""
    wb = ctx.get("wb_session_id")
    if not wb:
        raise errors.AppError(401, "CLIENT_AUTH_REQUIRED",
                              "缺少调用方身份：请求头 X-Wb-Session-Id")
    if not isinstance(body, dict):
        raise errors.invalid("请求体必须是 JSON 对象")
    return service.create_session_selected(ctx["store"], body, wb)


# ---------- 发现 ----------

def h_workspaces(ctx, params, query, body):
    instance_id = _instance_arg(ctx["store"], _q(query, "instanceId"))
    service.instance_of(ctx["store"], instance_id)
    return 200, {"instanceId": instance_id, "items": service.list_workspaces()}


def h_sessions(ctx, params, query, body):
    instance_id = _instance_arg(ctx["store"], _q(query, "instanceId"))
    service.instance_of(ctx["store"], instance_id)
    wid = _q(query, "workspaceId")
    items = service.list_sessions(ctx["store"], wid)
    for it in items:
        for k in ("cwd", "running", "updatedAt"):
            it.pop(k, None)
    return 200, {"instanceId": instance_id, "items": items}


# ---------- 握手 ----------

def h_handshakes(ctx, params, query, body):
    items = leases.list_active(ctx["store"])
    wb = _q(query, "wbSessionId")
    if wb:
        items = [x for x in items if x["wb_session_id"] == wb]
    return 200, {"items": [leases.public(x) for x in items],
                 "observedAt": st.now_ms()}


def h_handshake_release(ctx, params, query, body):
    lease_id = params["leaseId"]
    body = body if isinstance(body, dict) else {}
    gen = _int(body.get("generation"), "generation")
    lease = leases.release(ctx["store"], lease_id, gen)
    logx.log("handshake.release", "握手已释放", lease=lease_id, generation=gen)
    return 200, leases.public(lease)


def h_handshake_patch(ctx, params, query, body):
    lease_id = params["leaseId"]
    if not isinstance(body, dict):
        raise errors.invalid("请求体必须是 JSON 对象")
    gen = _int(body.get("generation"), "generation")
    mins = _int(body.get("idleTimeoutMinutes"), "idleTimeoutMinutes")
    if mins is None or mins <= 0 or mins > 1440:
        raise errors.invalid("idleTimeoutMinutes 必须在 1..1440")
    lease = leases.set_idle_timeout(ctx["store"], lease_id, gen, mins)
    return 200, leases.public(lease)


# ---------- 投递 ----------

def _send_meta(store, body: dict, out: dict) -> None:
    """2.1.22 #4/#5/#15：/v2/send 成功响应附加只读用量快照与软提示。

    只读 session_usage 缓存，不翻上游；任何摘要/提示异常都不能影响原发送结果。
    """
    req = out.get("request") or {}
    inst = req.get("instanceId")
    sid = req.get("dshSessionId")
    try:
        snap = usagex.send_snapshot(store, inst, sid)
    except Exception:  # noqa: BLE001 摘要失败时仍返回结构化 unavailable
        snap = dict(usagex.public(None), instanceId=inst, dshSessionId=sid)
    out["sessionUsage"] = snap
    hints = []
    try:
        text = body.get("text")
        if isinstance(text, str) and len(text.encode("utf-8")) > usagex.TEXT_HINT_BYTES:
            hints.append(usagex.HINT_LONG_TEXT)
    except Exception:  # noqa: BLE001 长度提示失败不影响发送
        pass
    try:
        if int(snap.get("warningStage") or 0) >= 2:
            hints.append(usagex.HINT_STAGE2)
    except Exception:  # noqa: BLE001
        pass
    out["hints"] = hints


def h_send(ctx, params, query, body):
    if not ctx.get("wb_session_id"):
        raise errors.AppError(401, errors.CLIENT_AUTH_REQUIRED,
                              "缺少调用方身份：请求头 X-Wb-Session-Id")
    if not isinstance(body, dict):
        raise errors.invalid("请求体必须是 JSON 对象")
    out = service.send(ctx["store"], body, ctx["wb_session_id"])
    # 2.0.9：顶层再给一次 outcome，便于「先发后查」的调用方少解析一层
    req = out.get("request") or {}
    out["outcome"] = req.get("outcome") or "pending"
    _send_meta(ctx["store"], body, out)
    return 200, out


def h_request(ctx, params, query, body):
    """2.1.0 / N-001 N-008：详情按 (requestId, 创建者) 联合取行，异主与不存在同为 404。"""
    store = ctx["store"]
    caller = _require_caller(ctx)
    row = reqs.require_for_caller(store, params["requestId"], caller)
    evidence = reqs.evidence_get(store, row["request_id"])
    coverage = "unavailable"
    try:
        obs = service.observe(store, row)
        evidence = obs.get("evidence") or evidence
        coverage = obs.get("coverage") or coverage
        row = reqs.require_for_caller(store, row["request_id"], caller)
    except errors.AppError as e:
        logx.log("request.observe", "证据观察失败（不影响查询）", req=row["request_id"],
                 code=e.code)
        coverage = "unavailable"
    return 200, {"request": reqs.public(row, evidence), "evidence": evidence,
                 "coverage": coverage}


# ---------- 2.1.22 恢复链通知 ----------

def h_notifications_pending(ctx, params, query, body):
    caller = _require_caller(ctx)
    limit = _int_range(_q(query, "limit"), "limit", 20, 1, 100)
    observe_limit = _int_range(_q(query, "observeLimit"), "observeLimit", 5, 1, 20)
    budget_ms = _int_range(_q(query, "observeBudgetMs"), "observeBudgetMs", 1500, 50, 5000)
    observe = _bool_arg(_q(query, "observe"), "observe", True)
    cursor = _q(query, "cursor")
    if cursor is not None and not isinstance(cursor, str):
        raise errors.invalid("cursor 必须是字符串")
    return 200, notifications.pending(
        ctx["store"], caller, limit=limit, cursor=cursor, observe=observe,
        observe_limit=observe_limit, observe_budget_ms=budget_ms)


def h_notification_ack(ctx, params, query, body):
    caller = _require_caller(ctx)
    return 200, notifications.ack(ctx["store"], params["requestId"], caller)


# ---------- 收件箱 ----------

def h_inbox_post(ctx, params, query, body):
    store = ctx["store"]
    if not isinstance(body, dict):
        raise errors.invalid("请求体必须是 JSON 对象")
    cid = _need_str(body.get("clientMessageId"), "clientMessageId")
    text = _need_str(body.get("text"), "text")
    # 规格 §3 inbox/messages 写的是 instanceId / dshSessionId；source* 是本实现早期叫法，两者都收
    src_inst = body.get("sourceInstanceId") or body.get("instanceId")
    src_sid = body.get("sourceDshSessionId") or body.get("dshSessionId")
    sender_key = body.get("senderKey") or ("%s:%s" % (src_inst or "-", src_sid or "-"))
    recipient = body.get("recipientWbSessionId")
    lease_id = body.get("leaseId")
    if not recipient and src_sid:
        for row in leases.list_active(store):
            if src_sid == row["dsh_session_id"] and (not src_inst or src_inst == row["instance_id"]):
                recipient, lease_id = row["wb_session_id"], row["lease_id"]
                break
    # 没有活跃握手也不报错：存成「未分配」（recipient_wb_session_id=NULL），
    # 等有权限的人 claim(includeUnassigned=true) 认领后固定接收者（规格 §3 inbox/messages）
    msg, created = inbx.post(store, sender_key, cid, text, src_inst, src_sid,
                             recipient, lease_id, body.get("relatedRequestId"))
    return 201, {"messageId": msg["message_id"], "receivedAt": msg["created_at"],
                 "recipientWbSessionId": msg["recipient_wb_session_id"],
                 "duplicate": not created}


def h_inbox_claim(ctx, params, query, body):
    """2.1.0 / N-001：调用方身份只来自 X-Wb-Session-Id（路由 auth=session 已保证非空）。

    删掉 wbSessionId 请求体字段与 __local__ 回退：那两者让调用方可以自称任意身份，
    也让缺头请求落到一个共享的本地身份上，等于没有归属。
    """
    body = body if isinstance(body, dict) else {}
    owner = _require_caller(ctx)
    items = inbx.claim(ctx["store"], owner, limit=_int(body.get("limit"), "limit", 10),
                       include_unassigned=bool(body.get("includeUnassigned", False)))
    return 200, {"items": [{"messageId": m["message_id"],
                            "sourceInstanceId": m["source_instance_id"],
                            "sourceDshSessionId": m["source_dsh_session_id"],
                            "text": m["text"],
                            "type": m.get("msg_type") or "user",
                            "state": m.get("state"),
                            "leaseId": m["lease_id"],
                            "relatedRequestId": m["related_request_id"],
                            "claimToken": m["claim_token"],
                            "claimExpiresAt": m["claim_expires_at"],
                            "createdAt": m["created_at"]} for m in items],
                 "owner": owner}


def h_inbox_ack(ctx, params, query, body):
    if not isinstance(body, dict):
        raise errors.invalid("请求体必须是 JSON 对象")
    mid = _need_str(body.get("messageId"), "messageId")
    token = _need_str(body.get("claimToken"), "claimToken")
    msg = inbx.ack(ctx["store"], mid, token, _require_caller(ctx))
    return 200, {"messageId": msg["message_id"], "ackedAt": msg["acked_at"]}


# ---------- 会话观测 ----------

def h_session_state(ctx, params, query, body):
    store = ctx["store"]
    instance_id = _instance_arg(store, _q(query, "instanceId"))
    sid = _need_str(_q(query, "dshSessionId"), "dshSessionId")
    service.instance_of(store, instance_id)
    gw = service.gateway(store, instance_id)
    raw_state = gw.session_state(sid)
    state = dsh_read.normalize_state(raw_state)
    last_end, coverage = None, "unavailable"
    try:
        page = dsh_read.fetch_events(gw, sid, max_messages=200, max_pages=3,
                                     through_seq=state["cursor"])
        last_end = dsh_read.last_turn_end(page["events"], state["cursor"])
        coverage = page["coverage"]
    except errors.AppError as e:
        logx.log("session.state", "事件读取失败", sid=sid, code=e.code)
    return 200, {"instanceId": instance_id, "dshSessionId": sid,
                 "observedAt": st.now_ms(), "state": state,
                 "lastTurnEnd": last_end, "eventCoverage": coverage}


def h_session_events(ctx, params, query, body):
    """2.0.9 / 规格 §3.4：支持 sinceSeq 增量、types 过滤、fields 投影、maxRecords/maxBytes 限额。

    上游只给「往回翻」，所以增量与限额都在本地做（events.fetch）。
    未带任何新参数的旧请求仍然走原来的上游翻页，结果形状保持兼容。
    """
    store = ctx["store"]
    sid = _need_str(_q(query, "dshSessionId"), "dshSessionId")
    args = events.parse_args(query)
    if args["maxMessages"] is not None and args["maxMessages"] < 1:
        raise errors.invalid("maxMessages 必须 ≥ 1", field="maxMessages")
    instance_id = _instance_arg(store, _q(query, "instanceId"))
    service.instance_of(store, instance_id)
    gw = service.gateway(store, instance_id)
    data = events.fetch(gw, sid, args)
    logx.log("session.events", "读事件增量",
             sid=sid, since=args["sinceSeq"], count=data["count"],
             truncatedBy=data["truncatedBy"], coverage=data["coverage"])
    return 200, data


def h_session_usage(ctx, params, query, body):
    """2.1.17 / GET /v2/sessions/usage：会话用量观测，只读。

    默认只读库内摘要，不发上游请求（轮询/wait 场景零成本、零重复提醒）。
    observe=1 时先做一次上游增量观测（全量预算受限翻页）再返回，供 UI 手动刷新与实测。
    响应是纯结构化 usage 对象，不塞自然语言句子。
    """
    store = ctx["store"]
    sid_raw = _q(query, "dshSessionId")
    instance_arg = _q(query, "instanceId")
    do_observe = str(_q(query, "observe") or "").strip().lower() in ("1", "true")
    observed_at = st.now_ms()

    if sid_raw:
        sid = _need_str(sid_raw, "dshSessionId")
        instance_id = _instance_arg(store, instance_arg)
        service.instance_of(store, instance_id)
        observation = None
        if do_observe:
            # D-4：observe=1 时把**本次**观测结果原样带出，别丢掉再只读缓存——
            # 否则裁剪/断页/离线时调用方在 HTTP 里只看到上次快照的 complete，
            # 无法判断「当次到底成没成」。
            obs = usagex.observe_upstream(store, instance_id, sid)
            observation = {
                "coverage": (obs or {}).get("coverage") or "unavailable",
                "reason": (obs or {}).get("reason") or "unknown",
                "committed": bool((obs or {}).get("committed")),
            }
            for k_src, k_dst in (("pages", "pages"), ("generation", "generation"),
                                 ("batchEventCount", "batchEventCount"),
                                 ("nextBeforeSeq", "nextBeforeSeq")):
                if (obs or {}).get(k_src) is not None:
                    observation[k_dst] = obs[k_src]
            # 有有效页才算「本次看到过上游」；失败时**不伪造** lastObservedAt
        row = store.usage_get(instance_id, sid)
        usage_obj = usagex.public(row)
        if row is None:
            # 尚未观测过的会话：结构化给全 0 + coverage=unavailable，不给编造的计数
            usage_obj = dict(usagex.public(None), instanceId=instance_id,
                             dshSessionId=sid, lastObservedAt=None)
        out = {"observedAt": observed_at, "items": [usage_obj], "usage": usage_obj}
        if observation is not None:
            out["usageObservation"] = observation
        return 200, out

    items = [usagex.public(r) for r in store.usage_all()]
    return 200, {"observedAt": observed_at, "items": items,
                 "usage": (items[0] if items else usagex.public(None))}


# ---------- 连接 ----------

def h_connection(ctx, params, query, body):
    if not isinstance(body, dict):
        raise errors.invalid("请求体必须是 JSON 对象")
    url = _need_str(body.get("browserAccessUrl"), "browserAccessUrl")
    out = service.connect(ctx["store"], url)
    logx.log("connection", "DSH 连接已建立", instance=out["instanceId"], endpoint=out["endpoint"])
    return 200, out


def h_status(ctx, params, query, body):
    """只读自检，给运维和启动脚本用。"""
    store = ctx["store"]
    # 顺序是关键：dsh_status() 内部走 gateway()，首次运行只有 auth.json 时会顺手登记 dsh_instance。
    # 先读 instance_first() 会拿到 None → 顶层 instanceId=null 而 dsh.instanceId 有值（新机首屏死锁根因）。
    dsh = service.dsh_status(store)
    inst = store.instance_first()
    return 200, {"protocolVersion": PROTOCOL_VERSION,
                 "version": ctx.get("version") or APP_VERSION_FALLBACK,
                 "bootId": ctx.get("boot_id"),
                 "port": ctx.get("port"),
                 "instanceId": dsh.get("instanceId") or (inst or {}).get("instance_id"),
                 "hasCredential": bool(authx.cookie()),
                 "dsh": dsh,
                 # 2.0.10 / §2.4：机器可读契约入口，省得调用方猜路径
                 "docsUrl": routes.CONTRACT_URL,
                 "db": {"path": ctx.get("db_path"), "schema": st.SCHEMA_VERSION}}


# ---------- 路由表（唯一来源：routes.ROUTE_SPECS） ----------
from . import handlers_ops, handlers_prompts, handlers_v210, routes  # noqa: E402  末尾导入，避免循环依赖

LEGACY_PATHS = {"/inbox", "/say", "/reply", "/ask", "/pending", "/ui/state",
                "/ui/workspace", "/ui/session", "/ui/notify", "/ui/send", "/channels"}

# 1.0 → 2.0 的替代路径映射（410 的 details.replacement 直接给值，省得调用方猜）
REPLACEMENTS = {
    "/inbox": "GET /v2/inbox/peek + POST /v2/inbox/claim",
    "/say": "POST /v2/inbox/messages",
    "/reply": "POST /v2/send",
    "/ask": "POST /v2/send + 轮询 GET /v2/requests/{requestId}（2.0 无阻塞等待）",
    "/pending": "GET /v2/state 的 inbox + GET /v2/inbox/peek",
    "/ui/state": "GET /v2/state",
    "/ui/workspace": "GET /v2/workspaces",
    "/ui/session": "GET /v2/sessions",
    "/ui/notify": "POST /v2/inbox/messages",
    "/ui/send": "POST /v2/send",
    "/channels": "GET /v2/meta 的 capabilities",
}


def _collect_handlers():
    table = {}
    for name, obj in list(globals().items()):
        if name.startswith("h_") and callable(obj):
            table[name] = obj
    table.update(handlers_ops.HANDLERS)
    table.update(handlers_prompts.HANDLERS)
    table["h_update_check"] = handlers_v210.h_update_check
    table["h_update_download"] = handlers_v210.h_update_download
    table["h_update_install"] = handlers_v210.h_update_install
    table["h_update_status"] = handlers_v210.h_update_status
    table["h_maintenance_cleanup"] = handlers_v210.h_maintenance_cleanup
    table.update(handlers_v210.HANDLERS)
    return table


HANDLERS = _collect_handlers()
# 路由集合与 ROUTE_SPECS 完全一致：spec 里声明的每个处理器都必须存在。
ROUTES = [(spec["m"], spec["t"], HANDLERS[spec["h"]]) for spec in routes.ROUTE_SPECS]


def resolve(name):
    """按 HANDLERS 名取处理器（没有则 None）。"""
    return HANDLERS.get(name)


def match(method, path):
    """返回 (spec, handler, params)；没有匹配返回 (None, None, {})。"""
    spec, params = routes.match(method, path)
    if spec is None:
        return None, None, {}
    return spec, HANDLERS.get(spec["h"]), params or {}
