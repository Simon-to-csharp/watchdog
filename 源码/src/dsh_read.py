# -*- coding: utf-8 -*-
# 管什么：读侧语义 —— 状态五字段提取、事件向后分页、按 rpcId 定位 user/message、
#         配对 turn/start→turn/end、提取终态 reason、超大事件只留摘要（D4）。
# 不管什么：不投递、不建会话、不落库、不解释错误含义（原样保留）。
"""DSH 读侧：state / events 分页 / rpcId 配对 / 终态提取。"""

from __future__ import annotations

import hashlib
import json
import time

from . import errors, logx

STATE_FIELDS = ("cursor", "active", "running", "queue", "pendingInput")
BIG_EVENT_BYTES = 8192  # D4：> 8 KB 不入库，只留 {type,seq,turn,size,digest}
DEFAULT_PAGE = 400      # maxMessages 量的是 message 条数，实际 record 会更多


def normalize_state(raw: dict) -> dict:
    """保留 DSH 原字段，同时把契约要求的 5 个字段提出来（缺失给 null/空数组）。"""
    raw = raw or {}
    out = {"cursor": raw.get("cursor"),
           "active": raw.get("active"),
           "running": raw.get("running"),
           "queue": raw.get("queue") if isinstance(raw.get("queue"), list) else [],
           "pendingInput": raw.get("pendingInput") if isinstance(raw.get("pendingInput"), list) else [],
           "raw": raw}
    return out


def event_turn(event: dict) -> int | None:
    """turn/start、turn/end、assistant/message 等把 turn 放在 data.turn。"""
    data = event.get("data") or {}
    turn = data.get("turn")
    return turn if isinstance(turn, int) else None


def event_bytes(event: dict) -> int:
    try:
        return len(json.dumps(event.get("data"), ensure_ascii=False).encode("utf-8"))
    except (TypeError, ValueError):
        return 0


def event_digest(event: dict) -> str:
    try:
        blob = json.dumps(event.get("data"), ensure_ascii=False, sort_keys=True).encode("utf-8")
    except (TypeError, ValueError):
        blob = b""
    return hashlib.sha256(blob).hexdigest()[:16]


def summarize_event(event: dict) -> dict:
    """> 8 KB 的事件只留摘要；全文由调用方按 seq 回源（D4）。"""
    size = event_bytes(event)
    item = {"type": event.get("type"), "seq": event.get("seq"), "turn": event_turn(event),
            "size": size}
    if size > BIG_EVENT_BYTES:
        item["digest"] = event_digest(event)
        item["trimmed"] = True
        return item
    item["data"] = event.get("data")
    item["trimmed"] = False
    return item


def records_to_events(records: list) -> list:
    """record 形如 {type, event:{type,seq,data,time}}；取 event 本体，seq 补到 event 上。"""
    out = []
    for rec in records or []:
        ev = (rec or {}).get("event")
        if not isinstance(ev, dict):
            continue
        ev = dict(ev)
        if ev.get("seq") is None and rec.get("seq") is not None:
            ev["seq"] = rec.get("seq")
        # 上游若把 type 放在 record 层（event 里没有），补到事件上——
        # 否则按 types 过滤、按 type 判系统注入都会失效（2.0.9 加固）
        if not ev.get("type") and rec.get("type"):
            ev["type"] = rec.get("type")
        out.append(ev)
    return out


def fetch_events(gw, session_id: str, max_messages: int = DEFAULT_PAGE,
                 max_pages: int = 30, through_seq: int | None = None,
                 stop_when=None, deadline: float | None = None,
                 before_seq: int | None = None) -> dict:
    """向后分页读事件：固定 throughSeq，用本页最小 seq 作下一次 beforeSeq。

    stop_when(events_so_far) 返回 True 时提前结束（用于找某个 rpcId）。
    deadline 为 time.monotonic() 截止时刻；到期停止翻页，coverage 标 partial。
    before_seq 可从上一次扫描的边界继续向更早翻页（长历史恢复用）。
    返回 {events, hasMore, pages, cursor, coverage}。
    """
    collected: dict[int, dict] = {}
    cursor = None
    pages = 0
    has_more = True
    full = False
    for _ in range(max_pages):
        kwargs = {"max_messages": max_messages, "before_seq": before_seq,
                  "through_seq": through_seq}
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            kwargs["timeout"] = max(0.05, min(remaining, 30.0))
        page = gw.session_events(session_id, **kwargs)
        pages += 1
        if not isinstance(page, dict):
            raise errors.AppError(502, errors.DSH_PROTOCOL_ERROR, "session/events 返回值异常", {})
        if page.get("cursor") is not None:
            cursor = page.get("cursor")
        events = records_to_events(page.get("records"))
        if not events:
            has_more = False
            full = True
            break
        for ev in events:
            seq = ev.get("seq")
            if isinstance(seq, int):
                collected[seq] = ev
        has_more = bool(page.get("hasMore"))
        if not has_more:
            full = True
            break
        seqs = [e.get("seq") for e in events if isinstance(e.get("seq"), int)]
        if not seqs:
            break
        next_before = min(seqs)
        if before_seq is not None and next_before >= before_seq:
            break  # 游标没有前进，防死循环
        before_seq = next_before
        if stop_when is not None and stop_when(list(collected.values())):
            break
    ordered = [collected[k] for k in sorted(collected)]
    coverage = "complete" if full else "partial"
    logx.log("dsh.events", "读事件", sid=session_id, pages=pages, n=len(ordered),
             coverage=coverage)
    return {"events": ordered, "hasMore": has_more, "pages": pages,
            "cursor": cursor, "coverage": coverage}


def find_user_messages(events: list, rpc_id: str) -> list:
    """按 rpcId 找真人输入：type=user/message 且 data.source.kind=='user' 且 rpcId 相同。

    注意：user/message 的 data 就是 message 本体（content/source/role/id），不是 {turn,message}。
    """
    hits = []
    for ev in events or []:
        if ev.get("type") != "user/message":
            continue
        source = (ev.get("data") or {}).get("source") or {}
        if source.get("kind") != "user":
            continue
        if rpc_id and source.get("rpcId") == rpc_id:
            hits.append(ev)
    return hits


def pair_turn(events: list, target_seq: int) -> dict:
    """把某条输入配到它所在的轮次：seq 之前最近的 turn/start，之后最近的 turn/end。"""
    ordered = sorted((e for e in events or [] if isinstance(e.get("seq"), int)),
                     key=lambda e: e["seq"])
    start = None
    for ev in ordered:
        if ev["seq"] >= target_seq:
            break
        if ev.get("type") == "turn/start":
            start = ev
    if start is None:
        return {"association": "unconfirmed", "turn": None, "turnStartSeq": None,
                "turnEnd": None, "reasonKind": None, "reason": None,
                "userInputsInTurn": 0}
    end = None
    for ev in ordered:
        if ev["seq"] <= start["seq"]:
            continue
        if ev.get("type") == "turn/end" and event_turn(ev) == event_turn(start):
            end = ev
            break
    inputs = 0
    boundary_end = end["seq"] if end else None
    for ev in ordered:
        if ev["seq"] <= start["seq"]:
            continue
        if boundary_end is not None and ev["seq"] >= boundary_end:
            break
        if ev.get("type") == "user/message":
            src = (ev.get("data") or {}).get("source") or {}
            if src.get("kind") == "user" and src.get("rpcId"):
                inputs += 1
    association = "matched"
    if inputs > 1:
        association = "shared_turn"
    reason = ((end or {}).get("data") or {}).get("reason") if end else None
    return {"association": association,
            "turn": event_turn(start),
            "turnStartSeq": start["seq"],
            "turnEnd": end,
            "turnEndSeq": (end or {}).get("seq"),
            "reasonKind": (reason or {}).get("kind") if isinstance(reason, dict) else None,
            "reason": reason,
            "userInputsInTurn": inputs}


def last_turn_end(events: list, cursor: int | None = None) -> dict | None:
    """状态 cursor 截面以内最近的一条 turn/end。"""
    best = None
    for ev in events or []:
        if ev.get("type") != "turn/end":
            continue
        seq = ev.get("seq")
        if not isinstance(seq, int):
            continue
        if cursor is not None and seq > cursor:
            continue
        if best is None or seq > best["seq"]:
            best = ev
    if best is None:
        return None
    data = best.get("data") or {}
    reason = data.get("reason") if isinstance(data.get("reason"), dict) else {}
    return {"seq": best["seq"], "turn": data.get("turn"),
            "reasonKind": reason.get("kind"), "reason": reason or None}


def provider_hint(reason: dict | None) -> str | None:
    """唯一允许的加工（D3）：从 error.message 前缀猜供应商线索，不做错误码判断表。"""
    if not isinstance(reason, dict):
        return None
    err = reason.get("error")
    if not isinstance(err, dict):
        return None
    msg = (err.get("message") or "").strip()
    if not msg:
        return None
    head = msg.split(":", 1)[0].strip()
    if 0 < len(head) <= 24 and " " not in head:
        return head
    return None


def reason_kind_label(kind: str | None) -> str:
    """只暴露上游三种值，不改写语义。"""
    return kind if kind in ("completed", "error", "aborted") else (kind or "unknown")


def turn_end_kinds(events: list) -> dict:
    counts = {"completed": 0, "error": 0, "aborted": 0, "other": 0}
    for ev in events or []:
        if ev.get("type") != "turn/end":
            continue
        kind = ((ev.get("data") or {}).get("reason") or {}).get("kind")
        counts[kind if kind in counts else "other"] += 1
    return counts
