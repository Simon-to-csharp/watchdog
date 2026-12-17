# -*- coding: utf-8 -*-
# 管什么：request 表状态机（pending→dispatching→accepted/failed/unknown）、幂等、request_evidence 读写。
# 不管什么：不发 RPC、不抓事件、不解析上游报文、不做 HTTP。

from __future__ import annotations

import json

from . import errors, store as st

PENDING = "pending"
DISPATCHING = "dispatching"
ACCEPTED = "accepted"
FAILED = "failed"
UNKNOWN = "unknown"

STATES = (PENDING, DISPATCHING, ACCEPTED, FAILED, UNKNOWN)

# 2.0.9 / 规格 §3.2：outcome 是投递的「最终结果」，与 sendState（入队状态）分开
OUTCOME_PENDING = "pending"
OUTCOME_COMPLETED = "completed"
OUTCOME_FAILED = "failed"
OUTCOMES = (OUTCOME_PENDING, OUTCOME_COMPLETED, OUTCOME_FAILED)

_ALLOWED = {PENDING: (DISPATCHING, FAILED),
            DISPATCHING: (ACCEPTED, FAILED, UNKNOWN),
            ACCEPTED: (),
            FAILED: (),
            UNKNOWN: ()}


def _row(row) -> dict | None:
    return dict(row) if row else None


def get(store: st.Store, request_id: str) -> dict | None:
    return _row(store.conn.execute("SELECT * FROM request WHERE request_id=?",
                                   (request_id,)).fetchone())


def get_for_caller(store: st.Store, request_id: str, wb_session_id: str) -> dict | None:
    """按 (requestId, 创建者) 联合取行。异主与不存在返回同一个 None，调用方统一 404。

    2.1.0 / N-001 N-008：详情与 wait 不能只按资源 ID 取——那等于任何人拿到 requestId
    就能读别人的投递。这里把归属条件放进 WHERE，而不是取出来再比对，避免时序上先读后判。
    """
    if not wb_session_id:
        return None
    return _row(store.conn.execute(
        "SELECT * FROM request WHERE request_id=? AND wb_session_id=?",
        (request_id, wb_session_id)).fetchone())


def require_for_caller(store: st.Store, request_id: str, wb_session_id: str) -> dict:
    row = get_for_caller(store, request_id, wb_session_id)
    if not row:
        # 异主与不存在必须不可区分，否则等于提供"这个 id 存在但不是你的"的探测面
        raise errors.AppError(404, errors.REQUEST_NOT_FOUND, "请求不存在：%s" % request_id)
    return row


def require(store: st.Store, request_id: str) -> dict:
    row = get(store, request_id)
    if not row:
        raise errors.AppError(404, errors.REQUEST_NOT_FOUND, "请求不存在：%s" % request_id)
    return row


def find_by_client(store: st.Store, wb_session_id: str, client_message_id: str) -> dict | None:
    return _row(store.conn.execute(
        "SELECT * FROM request WHERE wb_session_id=? AND client_message_id=?",
        (wb_session_id, client_message_id)).fetchone())


def begin(store: st.Store, wb_session_id: str, client_message_id: str, text: str,
          instance_id: str, dsh_session_id: str, workspace_id: str | None,
          lease_id: str | None = None, generation: int | None = None) -> tuple:
    """幂等建单：同 (wbSessionId, clientMessageId) 只建一次；正文不同 → IDEMPOTENCY_CONFLICT。

    返回 (request, created: bool)。发 RPC 之前必须先落库（先 dispatch 再发送）。
    """
    h = st.payload_hash(text)
    ts = st.now_ms()
    with store.tx() as c:
        row = c.execute("SELECT * FROM request WHERE wb_session_id=? AND client_message_id=?",
                        (wb_session_id, client_message_id)).fetchone()
        if row is not None:
            if row["payload_hash"] != h:
                raise errors.AppError(409, errors.IDEMPOTENCY_CONFLICT,
                                      "clientMessageId 已用于不同的正文",
                                      {"requestId": row["request_id"],
                                       "sendState": row["send_state"]})
            if row["outcome"] == OUTCOME_PENDING:
                # 旧 pending 若缺少通知行（例如迁移中断后的恢复），在幂等重放时补齐；
                # 既有终态不补通知，避免历史结果批量弹出。
                c.execute("INSERT OR IGNORE INTO pending_notify"
                          "(request_id,wb_session_id,created_at) VALUES(?,?,?)",
                          (row["request_id"], row["wb_session_id"], row["created_at"]))
            return dict(row), False
        rid = st.new_id("req")
        c.execute(
            "INSERT INTO request(request_id,wb_session_id,client_message_id,payload_hash,lease_id,"
            "generation,instance_id,dsh_session_id,workspace_id,dsh_prompt_request_id,"
            "rpc_envelope_id,send_state,send_started_at,accepted_at,upstream_error,created_at,"
            "updated_at,outcome) VALUES(?,?,?,?,?,?,?,?,?,NULL,NULL,'pending',NULL,NULL,NULL,?,?,?)",
            (rid, wb_session_id, client_message_id, h, lease_id, generation, instance_id,
             dsh_session_id, workspace_id, ts, ts, OUTCOME_PENDING))
        # 2.1.22：请求与待通知记录同事务登记；任一失败整体回滚，绝不发上游。
        c.execute(
            "INSERT INTO pending_notify(request_id,wb_session_id,created_at) VALUES(?,?,?)",
            (rid, wb_session_id, ts))
    return get(store, rid), True


def _outcome_for_state(to_state: str, cur_outcome: str | None) -> str:
    """sendState → outcome 的映射（规格 §3.2）。

    pending/dispatching → pending；failed/unknown → failed；
    accepted 本身不决定终态（可能已完成、也可能上游其实 403），
    保持既有 outcome，由证据侧 evidence_sync 抬到 completed。
    2.1.22：已落终态不可回退/翻案。
    """
    if cur_outcome in (OUTCOME_COMPLETED, OUTCOME_FAILED):
        return cur_outcome
    if to_state in (PENDING, DISPATCHING):
        return OUTCOME_PENDING
    if to_state in (FAILED, UNKNOWN):
        return OUTCOME_FAILED
    if to_state == ACCEPTED:
        return cur_outcome or OUTCOME_PENDING
    return cur_outcome or OUTCOME_PENDING


def _transition(store: st.Store, request_id: str, to_state: str, **fields) -> dict:
    with store.tx() as c:
        row = c.execute("SELECT * FROM request WHERE request_id=?", (request_id,)).fetchone()
        if row is None:
            raise errors.AppError(404, errors.REQUEST_NOT_FOUND, "请求不存在：%s" % request_id)
        cur = row["send_state"]
        if cur == to_state:
            return dict(row)
        if to_state not in _ALLOWED.get(cur, ()):
            raise errors.AppError(409, errors.INVALID_REQUEST,
                                  "非法状态迁移：%s → %s" % (cur, to_state),
                                  {"requestId": request_id, "sendState": cur})
        cur_outcome = row["outcome"] if "outcome" in row.keys() else None
        outcome = _outcome_for_state(to_state, cur_outcome)
        sets = ["send_state=?", "updated_at=?", "outcome=?"]
        args = [to_state, st.now_ms(), outcome]
        for key, val in fields.items():
            sets.append("%s=?" % key)
            args.append(val)
        args.append(request_id)
        c.execute("UPDATE request SET %s WHERE request_id=?" % ", ".join(sets), args)
    return get(store, request_id)


def mark_dispatching(store: st.Store, request_id: str, prompt_request_id: str,
                     envelope_rpc_id: str) -> dict:
    return _transition(store, request_id, DISPATCHING,
                       dsh_prompt_request_id=prompt_request_id,
                       rpc_envelope_id=envelope_rpc_id,
                       send_started_at=st.now_ms())


def mark_accepted(store: st.Store, request_id: str) -> dict:
    return _transition(store, request_id, ACCEPTED, accepted_at=st.now_ms())


def mark_failed(store: st.Store, request_id: str, upstream_error: str | None,
                failure_code: str | None = None) -> dict:
    """失败落库：同一事务里写 send_state/outcome/upstream_error/failed_at/failure_code。"""
    code = (failure_code or "").strip() or None
    return _transition(store, request_id, FAILED, upstream_error=upstream_error,
                       failed_at=st.now_ms(), failure_code=code)


def mark_unknown(store: st.Store, request_id: str, upstream_error: str | None) -> dict:
    return _transition(store, request_id, UNKNOWN, upstream_error=upstream_error)


def recover_on_startup(store: st.Store) -> int:
    """进程重启恢复（禁止后台补发）。

    - pending：已登记但尚未开始投递 → 明确失败（DELIVERY_NOT_STARTED），可查可 ACK；
    - dispatching：发送中断 → unknown + outcome=failed（DELIVERY_UNKNOWN）；
    - accepted 且 outcome=pending：正常在途，不误判失败。
    """
    rows = store.conn.execute(
        "SELECT request_id, send_state FROM request "
        "WHERE send_state IN ('pending','dispatching') ORDER BY created_at, request_id").fetchall()
    recovered = 0
    for row in rows:
        rid = row["request_id"]
        state = row["send_state"]
        try:
            if state == PENDING:
                msg = "watchdog_restart: 请求已登记但尚未开始投递，未自动重发"
                mark_failed(store, rid, msg, failure_code=errors.DELIVERY_NOT_STARTED)
                mark_failure_notice(store, rid, errors.DELIVERY_NOT_STARTED,
                                    "进程重启：请求尚未开始投递，未自动重发")
            else:
                mark_unknown(store, rid, "watchdog_restart: 发送中断，结果未知")
                # 2.0.9：unknown 的 outcome 是 failed（调用方不能把 unknown 当成功）
                mark_failure_notice(store, rid, errors.DELIVERY_UNKNOWN,
                                    "进程重启：发送中断，结果未知")
            recovered += 1
        except errors.AppError:
            pass
    if recovered:
        from . import logx
        logx.log("request.recover", "重启恢复：%d 条 pending/dispatching 已落明确失败" % recovered)
    return recovered


def _set_failure_fields(store: st.Store, request_id: str, code: str, message: str) -> None:
    """补齐失败的 failed_at / failure_code（mark_* 已写过就保留原值）。"""
    ts = st.now_ms()
    with store.tx() as c:
        row = c.execute("SELECT outcome, upstream_error FROM request WHERE request_id=?",
                        (request_id,)).fetchone()
        if row is None or row["outcome"] == OUTCOME_COMPLETED:
            return
        c.execute(
            "UPDATE request SET outcome='failed', failed_at=COALESCE(failed_at,?), "
            "failure_code=COALESCE(failure_code,?), "
            "upstream_error=COALESCE(upstream_error,?), updated_at=? WHERE request_id=?",
            (ts, (code or "")[:64] or None, message, ts, request_id))


def mark_failure_notice(store: st.Store, request_id: str, code: str, message: str) -> None:
    """给重启恢复路径用：写失败字段并把通知落到调用方收件箱（幂等）。"""
    _set_failure_fields(store, request_id, code, message)
    try:
        from . import failures
        row = get(store, request_id)
        if row:
            failures.record(store, row, code, message)
    except Exception:  # noqa: BLE001
        pass


def inflight_for(store: st.Store, instance_id: str, dsh_session_id: str) -> list:
    rows = store.conn.execute(
        "SELECT * FROM request WHERE instance_id=? AND dsh_session_id=? "
        "AND send_state IN ('pending','dispatching','accepted') ORDER BY created_at",
        (instance_id, dsh_session_id)).fetchall()
    return [dict(r) for r in rows]


def _outcome_of(request: dict) -> str:
    """取落库的 outcome；老库/异常值一律按 pending 处理（不把未知当成功）。"""
    value = request.get("outcome") if hasattr(request, "get") else None
    return value if value in OUTCOMES else OUTCOME_PENDING


def outcome_of_state(send_state: str, evidence: dict | None) -> str:
    """只用证据推出来的 outcome（给还没落 outcome 的旧行/只读路径用）。"""
    kind = ((evidence or {}).get("reason") or {}).get("kind")
    if kind == "completed":
        return OUTCOME_COMPLETED
    if kind == "error":
        return OUTCOME_FAILED
    if send_state in (FAILED, UNKNOWN):
        return OUTCOME_FAILED
    return OUTCOME_PENDING


UPSTREAM_ERROR_MAX = 500
FAILURE_CODE_MAX = 64


def failure_of_evidence(evidence: dict | None) -> tuple:
    """从 evidence.reason.error 里提取 (failureCode, upstreamError)。

    规格 §3.2 / WD-014：失败时 upstreamError 必须是**真值**，不能是 null。
    上游把真实错误放在 evidence.reason.error.{code,message} 里，例如：
        {"kind":"error","error":{"code":"PI_AI_ERROR",
          "message":"402: {\"code\":30001,\"message\":\"...balance is insufficient\"}"}}
    返回 (code, message)：code 截断 64 字符，message 截断 500 字符（保留原文前缀）。
    证据里没有 error 对象时返回 (None, None)——**不编造**，宁可是 null 也不填假值。
    """
    if not isinstance(evidence, dict):
        return None, None
    reason = evidence.get("reason")
    if not isinstance(reason, dict):
        return None, None
    err = reason.get("error")
    if not isinstance(err, dict):
        # 有些上游只给 reason.kind + reason.message
        if reason.get("kind") == "error" and isinstance(reason.get("message"), str):
            text = reason["message"].strip()
            return (None, text[:UPSTREAM_ERROR_MAX] or None) if text else (None, None)
        return None, None
    code = err.get("code")
    message = err.get("message")
    code_out = None
    if isinstance(code, str) and code.strip():
        code_out = code.strip()[:FAILURE_CODE_MAX]
    elif isinstance(code, int):
        code_out = str(code)[:FAILURE_CODE_MAX]
    msg_out = None
    if isinstance(message, str) and message.strip():
        # 截断到 500 字符以内，保留原文前缀（不加省略号，免得改变原文）
        msg_out = message.strip()[:UPSTREAM_ERROR_MAX]
    elif isinstance(message, dict):
        blob = json.dumps(message, ensure_ascii=False)
        msg_out = blob[:UPSTREAM_ERROR_MAX]
    return code_out, msg_out


def _acked_at(store: st.Store, request_id: str):
    try:
        arow = store.conn.execute(
            "SELECT acked_at FROM pending_notify WHERE request_id=?", (request_id,)).fetchone()
        return arow["acked_at"] if arow is not None else None
    except Exception:  # noqa: BLE001 旧库/异常结构不阻断原有同步逻辑
        return None


def _acked_at_conn(c, request_id: str):
    arow = c.execute("SELECT acked_at FROM pending_notify WHERE request_id=?",
                     (request_id,)).fetchone()
    return arow["acked_at"] if arow is not None else None


def _evidence_dict(row) -> dict | None:
    if not row:
        return None
    d = dict(row)
    reason = None
    if d.get("reason_json"):
        try:
            reason = json.loads(d["reason_json"])
        except ValueError:
            reason = {"raw": d["reason_json"]}
    return {"requestId": d["request_id"], "admissionSeq": d["admission_seq"],
            "turn": d["turn"], "turnStartSeq": d["turn_start_seq"],
            "turnEndSeq": d["turn_end_seq"], "reason": reason,
            "association": d["association"], "observedAt": d["observed_at"]}


def _evidence_rank(evidence: dict | None) -> int:
    """证据强度：终态原因 > 有 turnEnd > 部分证据 > 空弱证据。

    2.1.23 R-14：**归属不合法的证据一律按最弱算**（rank 0）。
    旧版本可能因两端 `turn` 均为 None、或 `turn/end` 早于 admission 而误写
    `turn_end_seq` + `reason`（rank 3），那种证据会把后续正确的 partial 结果挡在外面，
    等于把错误终态永久固化。这里让非法配对失去强度，允许被重判结果覆盖。
    """
    if not evidence:
        return -1
    if not _evidence_pairing_valid(evidence):
        return 0  # 非法配对：不算强证据，可被覆盖
    reason = evidence.get("reason")
    kind = reason.get("kind") if isinstance(reason, dict) else None
    if evidence.get("turnEndSeq") is not None and kind in ("completed", "error", "aborted"):
        return 3
    if evidence.get("turnEndSeq") is not None:
        return 2
    if kind is not None or evidence.get("turnStartSeq") is not None:
        return 1
    return 0


def _evidence_pairing_valid(evidence: dict | None) -> bool:
    """2.1.23 R-10/R-11/R-12：证据里的轮次是否满足 `start < admission < end` 且为整数。"""
    if not isinstance(evidence, dict):
        return False
    turn = evidence.get("turn")
    start_seq = evidence.get("turnStartSeq")
    end_seq = evidence.get("turnEndSeq")
    admission = evidence.get("admissionSeq")
    if end_seq is None:
        # 还没有 end 的证据不受这条约束（partial 证据本就不该被这条否掉）
        return True
    if not all(isinstance(v, int) for v in (turn, start_seq, end_seq, admission)):
        return False
    return start_seq < admission < end_seq


def _sync_outcome_tx(store: st.Store, c, request_id: str):
    """在调用方事务内重读 request/evidence/ACK 并同步 outcome。

    终态一旦落定不可回退/翻案；已确认的通知不改写。返回 (row, changed_outcome)。

    2.1.23 R-14 的最小放宽：**只有**「已确认（acked）一律冻结」这一条绝对；
    若现有终态是**基于非法配对证据**误落的（两端无 turn / end 早于 admission），
    允许按新证据重判一次。已确认的历史通知仍然不动（R-16：不批量改写历史 ACK）。
    """
    row = c.execute("SELECT * FROM request WHERE request_id=?", (request_id,)).fetchone()
    if row is None:
        return None, None
    ev = _evidence_dict(c.execute(
        "SELECT * FROM request_evidence WHERE request_id=?", (request_id,)).fetchone())
    cur = _outcome_of(dict(row))
    acked = _acked_at_conn(c, request_id)
    if acked is not None:
        # 已确认：outcome / 证据 / ackedAt 全部冻结（不改写历史 ACK）
        return dict(row), None
    if cur in (OUTCOME_COMPLETED, OUTCOME_FAILED):
        if _evidence_pairing_valid(ev):
            if cur == OUTCOME_FAILED:
                code, message = failure_of_evidence(ev)
                if code or message:
                    c.execute(
                        "UPDATE request SET upstream_error=COALESCE(upstream_error,?),"
                        "failure_code=COALESCE(failure_code,?),updated_at=? "
                        "WHERE request_id=?",
                        (message, code, st.now_ms(), request_id))
            new_row = dict(c.execute("SELECT * FROM request WHERE request_id=?",
                                     (request_id,)).fetchone())
            return new_row, None
        # 非法配对落下的终态：允许翻案，继续往下重新判定
    target = outcome_of_state(row["send_state"], ev)
    if target == cur:
        return dict(row), None
    ts = st.now_ms()
    if target == OUTCOME_FAILED:
        code, message = failure_of_evidence(ev)
        c.execute(
            "UPDATE request SET outcome=?,updated_at=?,failed_at=COALESCE(failed_at,?),"
            "upstream_error=COALESCE(upstream_error,?),"
            "failure_code=COALESCE(failure_code,?) WHERE request_id=?",
            (target, ts, ts, message, code, request_id))
    elif target == OUTCOME_COMPLETED:
        c.execute("UPDATE request SET outcome=?,updated_at=? WHERE request_id=?",
                  (target, ts, request_id))
    else:
        # 翻案回 pending：清掉误落的时间戳痕迹（failed_at 只在 failed 有意义）
        c.execute("UPDATE request SET outcome=?,updated_at=? WHERE request_id=?",
                  (target, ts, request_id))
    new_row = dict(c.execute("SELECT * FROM request WHERE request_id=?",
                             (request_id,)).fetchone())
    return new_row, (target if target in (OUTCOME_COMPLETED, OUTCOME_FAILED) else None)


def sync_outcome(store: st.Store, request_id: str) -> dict | None:
    """证据写入后同步 request.outcome（受保护事务内重读、只升不降）。"""
    with store.tx() as c:
        row, _changed = _sync_outcome_tx(store, c, request_id)
    if row is None:
        return None
    # 失败通知在事务提交后写，避免嵌套事务/长时间持锁。
    if row.get("outcome") == OUTCOME_FAILED:
        ev = evidence_get(store, request_id)
        code, message = failure_of_evidence(ev)
        _notice(store, request_id, code or row.get("failure_code"),
                message or row.get("upstream_error"))
    return get(store, request_id)


def _notice(store: st.Store, request_id: str, code: str | None, message: str | None) -> None:
    """写失败通知（幂等，失败不影响调用方的主流程）。"""
    try:
        from . import failures
        row = get(store, request_id)
        if not row:
            return
        failures.record(store, row, code or "DELIVERY_FAILED", message or "",
                        detail=message or "")
    except Exception:  # noqa: BLE001
        pass


# ---------- evidence ----------

def evidence_upsert(store: st.Store, request_id: str, admission_seq: int | None,
                    turn: int | None, turn_start_seq: int | None, turn_end_seq: int | None,
                    reason: dict | None, association: str) -> dict:
    """证据与 outcome 在同一受保护事务内更新；弱/迟到证据不覆盖终态与已确认快照。"""
    ts = st.now_ms()
    reason_json = json.dumps(reason, ensure_ascii=False) if reason is not None else None
    # 2.1.23 R-14：rank 判定需要 turn 与 admissionSeq 才能核 `start < admission < end`，
    # 只带 turnEndSeq 的 new_ev 会被判成「非法配对」而挡住合法写入（B 阶段踩过）。
    new_ev = {"turn": turn, "admissionSeq": admission_seq,
              "turnEndSeq": turn_end_seq, "turnStartSeq": turn_start_seq, "reason": reason}
    with store.tx() as c:
        req = c.execute("SELECT * FROM request WHERE request_id=?", (request_id,)).fetchone()
        existing = _evidence_dict(c.execute(
            "SELECT * FROM request_evidence WHERE request_id=?", (request_id,)).fetchone())
        acked = _acked_at_conn(c, request_id)
        cur_outcome = _outcome_of(dict(req)) if req is not None else None
        ignore = False
        if acked is not None:
            ignore = True  # 已确认通知的 outcome/证据/ackedAt 一律冻结
        elif cur_outcome in (OUTCOME_COMPLETED, OUTCOME_FAILED):
            ignore = True  # 终态不可被迟到证据改写/翻案
        elif existing is not None and _evidence_rank(existing) > _evidence_rank(new_ev):
            ignore = True  # 弱证据不得覆盖更完整证据
        if not ignore:
            c.execute(
                "INSERT INTO request_evidence(request_id,admission_seq,turn,turn_start_seq,"
                "turn_end_seq,reason_json,association,observed_at) VALUES(?,?,?,?,?,?,?,?) "
                "ON CONFLICT(request_id) DO UPDATE SET admission_seq=excluded.admission_seq,"
                "turn=excluded.turn,turn_start_seq=excluded.turn_start_seq,"
                "turn_end_seq=excluded.turn_end_seq,reason_json=excluded.reason_json,"
                "association=excluded.association,observed_at=excluded.observed_at",
                (request_id, admission_seq, turn, turn_start_seq, turn_end_seq, reason_json,
                 association, ts))
        row = None
        if req is not None:
            row, _changed = _sync_outcome_tx(store, c, request_id)
    ev_after = evidence_get(store, request_id)
    if row is not None and row.get("outcome") == OUTCOME_FAILED:
        code, message = failure_of_evidence(ev_after)
        _notice(store, request_id, code or row.get("failure_code"),
                message or row.get("upstream_error"))
    return ev_after


def evidence_get(store: st.Store, request_id: str) -> dict | None:
    row = store.conn.execute("SELECT * FROM request_evidence WHERE request_id=?",
                             (request_id,)).fetchone()
    return _evidence_dict(row)


def public(request: dict | None, evidence: dict | None = None) -> dict | None:
    if not request:
        return None
    keys = request.keys()
    out = {"requestId": request["request_id"],
           "clientMessageId": request["client_message_id"],
           "leaseId": request["lease_id"],
           "generation": request["generation"],
           "instanceId": request["instance_id"],
           "dshSessionId": request["dsh_session_id"],
           "workspaceId": request["workspace_id"],
           "dshPromptRequestId": request["dsh_prompt_request_id"],
           "sendState": request["send_state"],
           # 2.0.9：outcome 是新增字段，sendState 语义不变（旧客户端忽略即可）
           "outcome": _outcome_of(request),
           "acceptedAt": request["accepted_at"],
           "upstreamError": request["upstream_error"],
           "failedAt": request["failed_at"] if "failed_at" in keys else None,
           "failureCode": request["failure_code"] if "failure_code" in keys else None,
           "createdAt": request["created_at"]}
    if evidence is not None:
        out["evidence"] = evidence
    return out
