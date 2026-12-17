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

    以上是既有行为，**所有旧调用方（events.py / handlers.py / service.py）保持原结果**。
    2.1.23 #14 的增量观测需要更细的「为什么没读完」信息，用下面 `fetch_batch`；
    本函数不动，避免影响既有路径。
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


# 2.1.23 #14：批量拉取的停止原因（对外进日志/证据，不进 HTTP 响应）
STOP_REACHED_CONFIRMED = "reached_confirmed"     # 本页最小 seq <= C（已确认下界）
STOP_NO_MORE = "no_more"                         # 上游说没有更早的了
STOP_MAX_PAGES = "max_pages"                     # 页数预算用尽（未触达下界）
STOP_DEADLINE = "deadline"                       # 时间预算用尽
STOP_NO_PROGRESS = "no_progress"                  # beforeSeq 没往前走（防死循环）
STOP_EMPTY_ANOMALY = "empty_anomaly"              # hasMore=true 但回来空页/非 dict
STOP_MISSING_SEQ = "missing_seq"                 # 有记录但缺 int seq（无法去重）
STOP_PAGE_ERROR = "page_error"                    # 上游报错/超时
STOP_TRIMMED = "trimmed"                          # 翻到底但没触达 C（上游裁剪/历史缺失）


def fetch_batch(gw, session_id: str, upper_seq: int | None, confirmed_seq: int | None,
                before_seq: int | None = None, max_messages: int = 400,
                max_pages: int = 8, deadline: float | None = None,
                on_page=None) -> dict:
    """2.1.23 #14：从 H 向更早方向取「一批」，凑够可达量或触达已确认边界即停。

    参数：
      upper_seq     ：本批固定上界 H（None = 首次，由调用方先取尾页得到）。
      confirmed_seq ：已确认下界 C。本页最小 seq <= C 且该页完整 → 视为触达可信下界。
      before_seq    ：上一页留下的续扫位置（断页重启时从这里继续）。
      max_pages     ：本次预算页数；用尽但未触达下界 → partial(max_pages)。
      deadline      ：time.monotonic() 截止（预算）。

    返回：
      events        ：去重后的**升序**事件（可能含 seq <= C 的边界事件，由调用方按 (C,H] 过滤）
      pages         ：实际 RPC 次数
      reached       ：是否触达可信下界（True 才能升 complete）
      stop          ：停止原因（见 STOP_*）
      next_before_seq：下次续扫位置（未完成时有效）
      min_seq / max_seq：本次拿到的序号范围
      missing_seq   ：是否出现「有记录但缺 int seq」的情况（OBS-8：不得当缺页判据，但要记录）
      dupe_dropped  ：重叠页去重掉的条数
    """
    collected: dict[int, dict] = {}
    pages = 0
    stop = STOP_MAX_PAGES
    next_before = before_seq
    dupe = 0
    missing = False
    missing_count = 0
    page_error = None
    reached = False
    min_seq = None
    max_seq = None

    while pages < max_pages:
        if deadline is not None and time.monotonic() >= deadline:
            stop = STOP_DEADLINE
            break
        kwargs = {"max_messages": max_messages, "through_seq": upper_seq,
                  "before_seq": next_before}
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                stop = STOP_DEADLINE
                break
            kwargs["timeout"] = max(0.05, min(remaining, 30.0))
        try:
            page = gw.session_events(session_id, **kwargs)
        except Exception as exc:   # noqa: BLE001 断页：记录原因，交调用方判 partial
            pages += 1
            stop = STOP_PAGE_ERROR
            page_error = "%s: %s" % (type(exc).__name__, exc)
            break
        pages += 1
        if not isinstance(page, dict):
            stop = STOP_EMPTY_ANOMALY
            break

        records = page.get("records")
        events = records_to_events(records)
        has_more = bool(page.get("hasMore"))

        if not events:
            # OBS-9：hasMore=true 但空页 = 异常空页，不得判 complete
            if has_more:
                stop = STOP_EMPTY_ANOMALY
                break
            # 空页 + hasMore=false：**不能无条件算完整**（D-B2）。
            # 已有可信下界 C 时，空页意味着「比 C 更没有事件」——对不上，属上游裁剪/历史缺失。
            if confirmed_seq is None:
                stop = STOP_NO_MORE
                reached = True
            else:
                stop = STOP_TRIMMED
                reached = False
            break

        seqs = [e.get("seq") for e in events if isinstance(e.get("seq"), int)]
        if not seqs:
            # OBS-8/OBS-9：有记录但都没有 int seq → 无法去重，不得判完整
            missing = True
            missing_count += len(events)
            stop = STOP_MISSING_SEQ
            break
        # OBS-7~10 / D-1（军师）：**一页里只要有任何一条记录缺 int seq，本页就不得判 reached**。
        # 「合法 seq 跳号」和「有事件却无可用 seq」是两回事：前者每条都有 seq、只是不连号，
        # 完全正常；后者混进来的事件会被静默漏计，若此时推进 C，它们就永久丢了。
        # 保守做法：不排除任何事件（不猜「元数据事件」），一律按缺失处理。
        if len(seqs) < len(events):
            missing = True
            missing_count += len(events) - len(seqs)
            stop = STOP_MISSING_SEQ
            reached = False
            # 关键：**不得越过坏页**。next_before 保持为进入本页之前的值，
            # 这样上游补回这条 seq 之后，下一次 observe 会重扫这一页。
            break
        page_min = min(seqs)
        for ev in events:
            seq = ev.get("seq")
            if not isinstance(seq, int):
                continue
            if seq in collected:
                dupe += 1
                continue
            collected[seq] = ev
        if min_seq is None or page_min < min_seq:
            min_seq = page_min
        page_max = max(seqs)
        if max_seq is None or page_max > max_seq:
            max_seq = page_max

        # D-3（军师要求）：OBS-10「每页成功后**在事务外做 RPC、在事务内保存**」。
        # 这里把**本页新增的**事件交给回调，由 usage.py 用一个事务把本页累积与排他边界存下来；
        # 下一轮 before_seq 用本页最小 seq 作为排他边界（不含该 seq 本身，避免重复）。
        if on_page is not None:
            page_events = []
            for ev in events:
                seq = ev.get("seq")
                if isinstance(seq, int) and page_min <= seq <= page_max:
                    page_events.append(ev)
            try:
                on_page({"events": page_events,
                         "page_min": page_min, "page_max": page_max,
                         "next_before": page_min, "pages": pages,
                         "has_more": has_more})
            except Exception as exc:   # noqa: BLE001 保存失败视同本页无效
                stop = STOP_PAGE_ERROR
                page_error = "on_page: %s: %s" % (type(exc).__name__, exc)
                break

        # 触达已确认下界：本页最小 seq <= C 且这页读完了（hasMore=false 或页内已覆盖到 C）
        if confirmed_seq is not None and page_min <= int(confirmed_seq):
            reached = True
            stop = STOP_REACHED_CONFIRMED
            break
        if not has_more:
            # D-B2 核心：翻到底**只证明没有更早的页**，不证明「(C,H] 都读到了」。
            #   · 无可信下界 C（首次观测）→ 翻到底就是完整；
            #   · C >= H（本批没有新增区间，属正常复查）→ 翻到底就是「没有更早的了」，
            #     不是裁剪（否则「已确认到最新、无新增」会被长期判成 trimmed：D25b 实踩）；
            #   · 有 C < H 但 page_min > C → 中间 (C, page_min) 缺了，是上游裁剪/历史缺失，
            #     必须判 trimmed、reached=False，绝不能升 complete（OBS-9/OBS-16）。
            no_new_range = (confirmed_seq is not None and upper_seq is not None
                            and int(confirmed_seq) >= int(upper_seq))
            if confirmed_seq is None or no_new_range:
                reached = True
                stop = STOP_NO_MORE
            else:
                reached = False
                stop = STOP_TRIMMED
            break
        # OBS-9：游标必须真的往前走，否则判「不推进」
        if next_before is not None and page_min >= int(next_before):
            stop = STOP_NO_PROGRESS
            break
        next_before = page_min

    ordered = [collected[k] for k in sorted(collected)]
    return {"events": ordered, "pages": pages, "reached": reached, "stop": stop,
            "next_before_seq": next_before, "min_seq": min_seq, "max_seq": max_seq,
            "missing_seq": missing, "missing_count": missing_count,
            "dupe_dropped": dupe, "page_error": page_error}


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


def _valid_turn_pair(start, end, admission_seq: int) -> bool:
    """2.1.23 R-10/R-11/R-12：有效轮次配对的唯一判据。

    必须同时满足：
      - turn/start 与 turn/end 的 `turn` 都是**有效整数**（两端 None 不算配对，R-11）
      - turn/start.seq < admission_seq < turn/end.seq（R-10/R-12）
      - start 与 end 的 turn 号相等（否则不是同一轮）
    """
    if start is None or end is None:
        return False
    if not isinstance(admission_seq, int):
        return False
    turn_start = event_turn(start)
    turn_end = event_turn(end)
    if not isinstance(turn_start, int) or not isinstance(turn_end, int):
        return False  # R-11：两端（任一）无 turn 号 → 不算配对
    if turn_start != turn_end:
        return False
    start_seq = start.get("seq")
    end_seq = end.get("seq")
    if not isinstance(start_seq, int) or not isinstance(end_seq, int):
        return False
    # R-10/R-12：必须严格夹住 admission；end 早于或等于输入都不算本轮结束
    return start_seq < admission_seq < end_seq


def pair_turn(events: list, target_seq: int) -> dict:
    """把某条输入配到它所在的轮次：seq 之前最近的 turn/start，之后最近的 turn/end。

    2.1.23 R 修复：配对必须满足 `_valid_turn_pair`（有效整数轮次 + start < admission < end）。
    归属不清时只给 `unconfirmed`，**不写 turnEndSeq / reason**，调用方不得据此落终态。
    """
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
                "turnEnd": None, "turnEndSeq": None, "reasonKind": None, "reason": None,
                "userInputsInTurn": 0, "pairing": "no_turn_start"}
    start_turn = event_turn(start)
    # 轮次号无效（turn/start 本身没带有效整数 turn）→ 无法确定归属
    if not isinstance(start_turn, int):
        return {"association": "unconfirmed", "turn": None,
                "turnStartSeq": start["seq"], "turnEnd": None, "turnEndSeq": None,
                "reasonKind": None, "reason": None, "userInputsInTurn": 0,
                "pairing": "turn_start_without_turn_no"}
    end = None
    for ev in ordered:
        if ev["seq"] <= start["seq"]:
            continue
        if ev.get("type") == "turn/end" and event_turn(ev) == start_turn:
            end = ev
            break
    # R-10/R-12：候选 end 必须严格在 admission 之后；否则视为「尚未结束」
    if end is not None and not _valid_turn_pair(start, end, target_seq):
        end = None
    # 过滤掉「seq 在 start 与 end 之间」之外的输入时，未配对就不该把 end 当边界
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
    association = "matched" if end is not None else "unconfirmed"
    if end is not None and inputs > 1:
        association = "shared_turn"
    reason = ((end or {}).get("data") or {}).get("reason") if end else None
    return {"association": association,
            "turn": start_turn,
            "turnStartSeq": start["seq"],
            "turnEnd": end,
            "turnEndSeq": (end or {}).get("seq"),
            "reasonKind": (reason or {}).get("kind") if isinstance(reason, dict) else None,
            "reason": reason,
            "userInputsInTurn": inputs,
            "pairing": "paired" if end is not None else "turn_end_not_after_admission"}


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
