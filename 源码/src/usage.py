# -*- coding: utf-8 -*-
# 管什么：会话用量观测（评估 §5）：按 seq 去重的增量累计、UTF-8 JSON 字节口径、turn/start 计数、
#         coverage 标记、阈值软提醒阶段推进（每会话每阶段只一次）。
# 不管什么：不复制消息正文进库、不推算 token、不硬拦发送、不判断模型上下文余量。
"""会话用量观测与软提醒（2.1.17 / 评估-协作经验收录.md §5）。

口径要点（不许偏离）：
- 增量只按 seq 去重后推进 observed_through_seq；分页失败/缺页记 coverage='partial'，
  部分计数永远不当总量展示依据。
- 字节 = 事件 JSON UTF-8 序列化后的字节数（与 /v2/session/events 返回记录同口径）。
- turn 计数 = turn/start 的去重计数。
- 阈值是「单一现网样本推得的初值」，不是模型容量结论：
    阶段 1：事件 >= 3000 或字节 >= 6 MiB
    阶段 2：事件 >= 5000 或字节 >= 10 MiB
- 每会话每阶段只提醒一次：warning_stage 持久化在 session_usage，轮询/wait 不重复。
"""

from __future__ import annotations

import json

from . import logx

MEASUREMENT_VERSION = 1

# 阈值初值：单一现网样本（session-3de7e432，5,872 事件 / 12.6MB）推得，非模型容量结论。
STAGE1_EVENTS = 3000
STAGE1_BYTES = 6 * 1024 * 1024        # 6 MiB = 6,291,456 bytes
STAGE2_EVENTS = 5000
STAGE2_BYTES = 10 * 1024 * 1024       # 10 MiB = 10,485,760 bytes

# 2.1.22 #5：单条指令长度软提示（按 text 的 UTF-8 字节计，不阻断发送）。
TEXT_HINT_BYTES = 4096
HINT_LONG_TEXT = "指令较长，建议拆成任务 + 交接摘要"
# 2.1.22 #4/#15：用量到阶段 2 时的建议（不自动开会话、不阻断发送）。
HINT_STAGE2 = "会话用量已达提醒阶段 2，建议新开会话；切换前给不超过 300 字的交接摘要"

# 提醒文案唯一实现在 ui_app.py::_usage_toast 与随包提示词（审查-2.1.16手写改动.md 低6：
# 原本三处文案并存，本版删掉这里的死代码副本，改文案只改 ui_app 一处）。


def record_bytes(event: dict) -> int:
    """事件 JSON UTF-8 序列化后的字节数（与 /v2/session/events 记录同口径）。"""
    try:
        return len(json.dumps(event, ensure_ascii=False).encode("utf-8"))
    except (TypeError, ValueError):
        return 0


def stage_for(event_count: int, payload_bytes: int) -> int:
    """按初值阈值判定阶段。任一维度达到即触发。"""
    if event_count >= STAGE2_EVENTS or payload_bytes >= STAGE2_BYTES:
        return 2
    if event_count >= STAGE1_EVENTS or payload_bytes >= STAGE1_BYTES:
        return 1
    return 0


def observe(store, instance_id: str, dsh_session_id: str, events: list,
            coverage: str) -> dict:
    """把一次**已完整**的事件集并入会话用量摘要（保留给测试与既有调用方）。

    2.1.23 #14 起，正常路径走 `observe_incremental()`（按批增量）；本函数仍保留：
    它把一批事件一次性并入（seq 去重、只累计 > 已推进边界的），语义与 2.1.22 相同，
    用于「已经拿到完整事件集」的场景与回归测试。

    2.1.18：读-改-写整体包进事务，两路并发不互相覆盖。
    """
    with store.tx():
        prev = store.usage_get(instance_id, dsh_session_id) or {}
        through = prev.get("observed_through_seq")
        n_new = 0
        bytes_new = 0
        max_seq = through
        first_at = None
        last_at = None
        have_first = False
        have_last = False
        turn_seqs = set()
        for ev in events or []:
            if not isinstance(ev, dict):
                continue
            seq = ev.get("seq")
            if not isinstance(seq, int):
                continue  # 无 seq 无法去重，不累计（宁少勿重）
            if through is not None and seq <= through:
                continue  # 已观测过的区间，跳过
            t = ev.get("time")
            if isinstance(t, int):
                if not have_first or first_at is None or t < first_at:
                    first_at = t
                    have_first = True
                if not have_last or last_at is None or t > last_at:
                    last_at = t
                    have_last = True
            n_new += 1
            bytes_new += record_bytes(ev)
            if ev.get("type") == "turn/start":
                turn_seqs.add(seq)
            if max_seq is None or seq > max_seq:
                max_seq = seq

        n_total = int(prev.get("observed_event_count") or 0) + n_new
        b_total = int(prev.get("observed_payload_bytes") or 0) + bytes_new
        t_total = int(prev.get("observed_turn_count") or 0) + len(turn_seqs)
        cov = coverage if coverage in ("complete", "partial", "unavailable") else "partial"
        row = store.usage_upsert(instance_id, dsh_session_id, {
            "observed_through_seq": max_seq,
            "observed_event_count": n_total,
            "observed_payload_bytes": b_total,
            "observed_turn_count": t_total,
            "first_event_at": first_at,
            "last_event_at": last_at,
            "last_observed_at": _now(),
            "coverage": cov,
            "measurement_version": MEASUREMENT_VERSION,
            "warning_stage": int(prev.get("warning_stage") or 0),
        })

        crossed = 0
        stage = stage_for(n_total, b_total)
        cur_stage = int(prev.get("warning_stage") or 0)
        if stage > cur_stage:
            crossed = stage
            store.usage_set_warning_stage(instance_id, dsh_session_id, stage)
            row = store.usage_get(instance_id, dsh_session_id) or row

    if crossed:
        logx.log("usage.stage", "会话用量阶段跨越", sid=dsh_session_id,
                 instance=instance_id, stage=stage, events=n_total, bytes=b_total)
    return {"row": row, "crossedStage": crossed}


def _now() -> int:
    import time
    return int(time.time() * 1000)


# ---------------------------------------------------------------- 2.1.23 #14 增量观测

# 一次显式 observe 的预算（不改 warningStage 阈值，只控页数/时间）
BATCH_MAX_PAGES = 8          # 单批最多向上游翻多少页
BATCH_PAGE_SIZE = 400        # 每页 maxMessages（与旧实现一致）
BATCH_BUDGET_SEC = 8.0       # 单批时间预算


def _digest(seqs: list) -> str:
    """锚点：会话某段的序号指纹，用于识别「会话历史被替换」（OBS-15）。"""
    import hashlib
    blob = ",".join(str(s) for s in sorted(seqs))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


ANCHOR_SLICE_SPAN = 8   # 边界切片的固定 seq 宽度：只摘要 (boundary-8, boundary] 这段

# D-2：calibrated_version 的取值语义（14 列内实现，不加列）
CALIB_LEGACY_UNCALIBRATED = -1   # 旧行（迁移时为既有 session_usage 行写入）
CALIB_REBUILDING = -2            # 旧行不可信，正在独立重建（跨轮保持）


def _anchor_slice_digest(events: list, boundary: int) -> str | None:
    """OBS-15（D-B3）：**边界切片**内容摘要。

    口径（必须与「本批拉到的窗口」无关，否则每批窗口不同就会天天误判）：
      取 `seq` 落在**固定区间** `(boundary - ANCHOR_SLICE_SPAN, boundary]` 里的事件，
      按 (seq, type, time, data 精简哈希) 算指纹。

    为什么用固定 seq 区间而不是「本批尾部 K 条」：尾部 K 条会随本批拉到多少更早事件而变
    （本单元测 B3-4 实测到：多拉到一条更早事件，摘要就变了）；固定区间只取决于
    「这一段历史的内容」，与本批窗口无关 —— 这正是「历史是否被替换」该看的东西。

    为什么不用「本批全部 seq 的集合」：每批拉到的窗口不同，集合必然不同，会天天误判
    （阶段 D 首版踩过：每批都判 anchor_mismatch，把累积清零）。
    """
    import hashlib
    import json as _json
    lo = int(boundary) - ANCHOR_SLICE_SPAN
    picked = [ev for ev in (events or [])
              if isinstance(ev.get("seq"), int)
              and lo < ev["seq"] <= int(boundary)]
    if not picked:
        return None
    picked.sort(key=lambda e: e["seq"])
    parts = []
    for ev in picked:
        data = ev.get("data")
        try:
            dblob = _json.dumps(data, sort_keys=True, ensure_ascii=False)
        except (TypeError, ValueError):
            dblob = repr(data)
        dhash = hashlib.sha256(dblob.encode("utf-8")).hexdigest()[:8]
        parts.append("%d|%s|%s|%s" % (ev["seq"], ev.get("type") or "", ev.get("time"), dhash))
    return hashlib.sha256(";".join(parts).encode("utf-8")).hexdigest()[:16]


def observe_incremental(store, instance_id: str, dsh_session_id: str,
                        max_pages: int = BATCH_MAX_PAGES,
                        budget_sec: float = BATCH_BUDGET_SEC) -> dict:
    """2.1.23 #14：按批做增量观测（一次显式 observe 只推进一批）。

    返回结构（D-4：调用方能判断**本次**状态）：
        coverage   ：complete / partial / unavailable
        reason     ：committed / trimmed / page_error / missing_seq / no_progress /
                     cursor_backwards / anchor_mismatch / session_state_failed /
                     no_cursor / stale_boundary / not_reached:<stop>
        committed  ：本次是否真的提交了可见摘要
        pages / generation / batchEventCount / nextBeforeSeq：诊断用
    """
    import time
    from . import dsh_read, service

    if not instance_id:
        inst = store.instance_first()
        instance_id = (inst or {}).get("instance_id") or ""
    if not instance_id:
        return {"row": None, "coverage": "unavailable", "reason": "no_instance",
                "committed": False, "pages": 0}

    started = time.monotonic()
    deadline = started + max(0.5, float(budget_sec))
    gw = service.gateway(store, instance_id)

    prev_usage = store.usage_get(instance_id, dsh_session_id)
    prog = store.usage_progress_get(instance_id, dsh_session_id) or {}

    # ---- D-2：旧行/新行/重建中判别（14 列内，用 calibrated_version 取值）----
    #   0  = 新会话（正常路径）
    #  -1  = 旧行未校准（schema 7 迁移时为既有 session_usage 行建 progress 时写入）
    #  -2  = **重建中**（旧行不可信，正在独立重建；必须跨轮保持，否则第二轮就认不出）
    #  >=1 = 旧行已完成可信校准/重建；新会话**永远保持 0**
    calib = int(prog.get("calibrated_version") or 0)
    is_legacy_uncalibrated = (calib < 0)
    is_rebuilding = (calib == CALIB_REBUILDING)
    legacy_through = (prev_usage or {}).get("observed_through_seq")
    legacy_cov = (prev_usage or {}).get("coverage")
    legacy_trusted = (is_legacy_uncalibrated and not is_rebuilding and bool(prev_usage)
                      and str(legacy_cov) == "complete"
                      and isinstance(legacy_through, int))
    needs_rebuild = bool(prev_usage and not legacy_trusted
                         and (calib == CALIB_LEGACY_UNCALIBRATED or is_rebuilding))

    if is_legacy_uncalibrated:
        logx.log("usage.calibrate", "旧行待校准", sid=dsh_session_id,
                 instance=instance_id, legacyCoverage=legacy_cov,
                 legacyThrough=legacy_through, trusted=legacy_trusted,
                 rebuild=needs_rebuild)

    # ---- 1) 取上游 cursor ----
    try:
        state = gw.session_state(dsh_session_id,
                                 timeout=max(0.05, min(deadline - time.monotonic(), 15.0)))
        cursor = dsh_read.normalize_state(state)["cursor"]
    except Exception as exc:   # noqa: BLE001
        logx.log("usage.observe", "取会话状态失败，保留旧快照", level="WARN",
                 sid=dsh_session_id, err="%s: %s" % (type(exc).__name__, exc))
        return {"row": prev_usage, "coverage": "unavailable",
                "reason": "session_state_failed", "committed": False, "pages": 0}

    cur_gen = int(prog.get("scan_generation") or 0)
    base_confirmed = prog.get("confirmed_seq")
    base_upper = prog.get("batch_upper_seq")
    base_before = prog.get("next_before_seq")

    upper = base_upper
    if upper is None:
        upper = cursor if isinstance(cursor, int) else None
    if upper is None:
        return {"row": prev_usage, "coverage": "unavailable", "reason": "no_cursor",
                "committed": False, "pages": 0}

    # ---- OBS-15（D-B4）：游标倒退覆盖两种状态 ----
    cursor_backwards = False
    if isinstance(cursor, int):
        if isinstance(base_confirmed, int) and cursor < int(base_confirmed):
            cursor_backwards = True
        elif isinstance(base_upper, int) and cursor < int(base_upper):
            cursor_backwards = True
    if cursor_backwards:
        row, ok = store.usage_reset_generation(
            instance_id, dsh_session_id, int(cursor), reason="cursor_backwards",
            expect_generation=cur_gen, expect_confirmed=base_confirmed,
            expect_batch_upper=base_upper, expect_before=base_before,
            clear_summary=True)
        logx.log("usage.observe", "游标回退：一次事务完成换代+清摘要", level="WARN",
                 sid=dsh_session_id, accepted=ok, cursor=cursor)
        return {"row": store.usage_get(instance_id, dsh_session_id),
                "coverage": "partial",
                "reason": "cursor_backwards" if ok else "stale_boundary",
                "committed": False, "pages": 0,
                "generation": (row or {}).get("scan_generation")}

    # ---- D-2：旧行不可信 → 换代独立重建（不信旧 through）----
    if needs_rebuild and base_upper is None and not is_rebuilding:
        # 注意 clear_summary=False：旧快照要**一直可见**直到重建完成，
        # 完成时由 commit(replace=True) **原子替换**。提前清零会让调用方在重建期间
        # 看到空摘要（D18-1 实踩：期望旧 30 可见，实际被清成 0）。
        # D-B7：**「重建中(-2)」标记与换代必须在同一个事务**里写。早期是「先 reset（写 0）
        # → 再 save（写 -2）」两步，进程在两步之间中断就会留下 gen+1/calib=0 + 旧 partial 摘要，
        # 下一轮被当成新会话 → 不替换、直接相加 → 跨代相加（复审探针 C1：140 应为 110）。
        row, ok = store.usage_reset_generation(
            instance_id, dsh_session_id, int(upper), reason="legacy_untrusted",
            expect_generation=cur_gen, expect_confirmed=base_confirmed,
            expect_batch_upper=base_upper, expect_before=base_before,
            clear_summary=False,
            next_calibrated_version=CALIB_REBUILDING)
        if not ok:
            return {"row": prev_usage, "coverage": "partial",
                    "reason": "stale_boundary", "committed": False, "pages": 0}
        prog = row or {}
        cur_gen = int(prog.get("scan_generation") or 0)
        base_confirmed = prog.get("confirmed_seq")
        base_upper = prog.get("batch_upper_seq")
        base_before = prog.get("next_before_seq")
        calib = CALIB_REBUILDING
        is_rebuilding = True
        logx.log("usage.calibrate", "旧摘要不可信（coverage≠complete），换代并标记重建中"
                 "（同一事务，calibrated_version=-2）", level="INFO",
                 sid=dsh_session_id, generation=cur_gen, upper=upper,
                 legacyCoverage=legacy_cov, legacyThrough=legacy_through)

    # ---- 旧行可信：以旧 through 为初始 C ----
    confirmed = base_confirmed
    if confirmed is None and legacy_trusted and base_upper is None:
        confirmed = legacy_through
        row, _ok = store.usage_progress_save_batch(instance_id, dsh_session_id, {
            "confirmed_seq": confirmed,
            "batch_upper_seq": None, "next_before_seq": None,
            "batch_event_count": 0, "batch_payload_bytes": 0, "batch_turn_count": 0,
            "scan_generation": cur_gen, "anchor_digest": None,
            "calibrated_version": calib,
        }, expect_generation=cur_gen, expect_confirmed=base_confirmed,
            expect_batch_upper=base_upper, expect_before=base_before)
        if row:
            prog = row
            base_confirmed = confirmed
            base_before = row.get("next_before_seq")
        logx.log("usage.calibrate", "旧行可信（coverage=complete）：以旧 through 为初始 C",
                 sid=dsh_session_id, confirmed=confirmed)

    # D-3：**无新增区间**（C 已经覆盖到 H）且**已有锚点**时：
    # 仍要读回边界切片做一次「历史是否被替换」的比对（OBS-15），但**不累计、不提交**。
    # 没有锚点时直接按空增量返回，不翻页（否则拿上一轮遗留 before 往回翻会翻到空页被判
    # trimmed —— D25b 实踩：C=H=745、before=716）。
    if (isinstance(confirmed, int) and not is_rebuilding
            and isinstance(base_upper, int) and int(confirmed) >= int(base_upper)):
        stored_anchor = prog.get("anchor_digest")
        if not stored_anchor:
            logx.log("usage.observe", "空增量：C 已覆盖到 H，不翻页不提交",
                     sid=dsh_session_id, confirmed=confirmed, upper=base_upper)
            # OBS-D7：旧行可信（coverage=complete）且确认无新增时，这条旧摘要已经被
            # 「到 H 为止没有新事件」这一次观测核实过，顺手把校准标记置位，
            # 免得它每轮都进「旧行待校准」分支。
            if is_legacy_uncalibrated and not is_rebuilding:
                store.usage_mark_calibrated(instance_id, dsh_session_id,
                                            MEASUREMENT_VERSION)
                logx.log("usage.calibrate", "旧行可信且无新增：置校准标记", 
                         sid=dsh_session_id, version=MEASUREMENT_VERSION)
            return {"row": prev_usage,
                    "coverage": "complete",
                    "reason": "committed", "committed": False, "pages": 0,
                    "batchEventCount": 0, "generation": cur_gen,
                    "confirmedSeq": int(confirmed)}
        # 只读一小段（从 C 往上取一页），用于重算边界切片
        probe = dsh_read.fetch_batch(
            gw, dsh_session_id, upper_seq=int(base_upper), confirmed_seq=int(confirmed),
            before_seq=None, max_messages=BATCH_PAGE_SIZE,
            max_pages=1, deadline=deadline)
        probe_events = probe.get("events") or []
        now_anchor = _anchor_slice_digest(probe_events, int(confirmed))
        if (now_anchor and _slice_complete(probe_events, int(confirmed))
                and now_anchor != stored_anchor):
            row, ok = store.usage_reset_generation(
                instance_id, dsh_session_id, int(upper), reason="anchor_mismatch",
                expect_generation=cur_gen, expect_confirmed=base_confirmed,
                expect_batch_upper=base_upper, expect_before=base_before,
                clear_summary=True)
            logx.log("usage.observe", "空增量复查发现锚点不匹配，换代重建", level="WARN",
                     sid=dsh_session_id, accepted=ok)
            return {"row": store.usage_get(instance_id, dsh_session_id),
                    "coverage": "partial",
                    "reason": "anchor_mismatch" if ok else "stale_boundary",
                    "committed": False, "pages": int(probe.get("pages") or 0),
                    "generation": (row or {}).get("scan_generation")}
        logx.log("usage.observe", "空增量：锚点复查通过，不改计数", sid=dsh_session_id,
                 confirmed=confirmed, upper=base_upper)
        return {"row": prev_usage,
                "coverage": "complete" if prev_usage else "partial",
                "reason": "committed", "committed": False,
                "pages": int(probe.get("pages") or 0),
                "batchEventCount": 0, "generation": cur_gen,
                "confirmedSeq": int(confirmed)}

    # ---- 2) 逐页累积（D-3：每页一个事务保存）----
    lo = confirmed if isinstance(confirmed, int) else None
    had_batch = base_upper is not None
    floor = int(base_before) if (had_batch and isinstance(base_before, int)) else None

    acc = {"ev": int(prog.get("batch_event_count") or 0),
           "by": int(prog.get("batch_payload_bytes") or 0),
           "tu": int(prog.get("batch_turn_count") or 0),
           "first": prog.get("batch_first_event_at"),
           "last": prog.get("batch_last_event_at")}
    box = {"gen": cur_gen, "confirmed": base_confirmed,
           "upper": base_upper if base_upper is not None else int(upper),
           "before": base_before, "stale": False, "pages": 0,
           "seen": set(), "sel": []}

    if not had_batch:
        row, ok = store.usage_progress_save_batch(instance_id, dsh_session_id, {
            "confirmed_seq": base_confirmed,
            "batch_upper_seq": int(upper), "next_before_seq": None,
            "batch_event_count": acc["ev"], "batch_payload_bytes": acc["by"],
            "batch_turn_count": acc["tu"],
            "batch_first_event_at": acc["first"], "batch_last_event_at": acc["last"],
            "scan_generation": cur_gen, "anchor_digest": prog.get("anchor_digest"),
            "calibrated_version": calib,
        }, expect_generation=cur_gen, expect_confirmed=base_confirmed,
            expect_batch_upper=base_upper, expect_before=base_before)
        if ok:
            prog = row or prog
            box["before"] = (row or {}).get("next_before_seq")
        else:
            box["stale"] = True

    def on_page(page):
        """每成功取回一页：一个事务保存本页累积与排他边界（RPC 已在事务外）。"""
        if box["stale"]:
            raise RuntimeError("stale state")
        seen = box["seen"]
        added = 0
        for ev in (page.get("events") or []):
            seq = ev.get("seq")
            if not isinstance(seq, int):
                continue
            if seq > int(upper):
                continue
            if lo is not None and seq <= lo:
                continue
            if floor is not None and seq >= floor:
                continue
            if seq in seen:
                continue
            seen.add(seq)
            box["sel"].append(ev)
            acc["ev"] += 1
            acc["by"] += record_bytes(ev)
            if ev.get("type") == "turn/start":
                acc["tu"] += 1
            t = ev.get("time")
            if isinstance(t, int):
                acc["first"] = t if acc["first"] is None else min(int(acc["first"]), t)
                acc["last"] = t if acc["last"] is None else max(int(acc["last"]), t)
            added += 1
        next_before = page.get("next_before")
        row, ok = store.usage_progress_save_batch(instance_id, dsh_session_id, {
            "confirmed_seq": box["confirmed"],
            "batch_upper_seq": box["upper"],
            "next_before_seq": next_before,
            "batch_event_count": acc["ev"], "batch_payload_bytes": acc["by"],
            "batch_turn_count": acc["tu"],
            "batch_first_event_at": acc["first"], "batch_last_event_at": acc["last"],
            "scan_generation": box["gen"],
            "anchor_digest": prog.get("anchor_digest"),
            "calibrated_version": calib,
        }, expect_generation=box["gen"], expect_confirmed=box["confirmed"],
            expect_batch_upper=box["upper"], expect_before=box["before"])
        if not ok:
            box["stale"] = True
            raise RuntimeError("stale boundary on page save")
        box["before"] = next_before
        box["pages"] += 1
        logx.log("usage.page", "本页已保存（事务内）", sid=dsh_session_id,
                 pageMin=page.get("page_min"), pageMax=page.get("page_max"),
                 added=added, batchEvents=acc["ev"], nextBefore=next_before,
                 generation=box["gen"])

    batch = dsh_read.fetch_batch(
        gw, dsh_session_id, upper_seq=int(upper), confirmed_seq=confirmed,
        before_seq=base_before, max_messages=BATCH_PAGE_SIZE,
        max_pages=max_pages, deadline=deadline, on_page=on_page)

    reached = bool(batch.get("reached"))
    stop = batch.get("stop")
    pages = int(batch.get("pages") or 0)

    # D-2 第 3 条：旧行**独立重建**时，旧 through 虽不可信，但它记录了「旧摘要曾见过的范围」。
    # 重建要从 H 一路扫到**起点**才算完整；如果扫到底时的最小 seq 仍明显高于旧 through
    # （或旧 through 以下一条都没拿到），说明上游真的裁剪了缺口 → 保持 partial 并标原因，
    # 不能因为「新代 C=None、翻到底」就冒充 complete。
    # 注意：重建**跨轮**时（calib=-2，prog 里已存了 H 与累积）同样要判，
    # 否则第二轮会把「上一轮没扫到底」当成完整提交（D20 实踩：5 条被判 complete）。
    rebuild_trimmed = False
    if (needs_rebuild and reached and isinstance(legacy_through, int)):
        got_min = batch.get("min_seq")
        if got_min is None:
            # 本轮一条都没拿到（续扫到空页）：对重建而言这就是「扫不到旧 through 之前」，
            # 说明中间那段已经被上游裁掉了 → 同样是缺口，不能判完整。
            rebuild_trimmed = True
        elif int(got_min) > int(legacy_through) + 1:
            rebuild_trimmed = True
        if rebuild_trimmed:
            reached = False
            stop = dsh_read.STOP_TRIMMED
    logx.log("usage.calibrate", "重建完成度判定", level="INFO",
             sid=dsh_session_id, needsRebuild=needs_rebuild, reached=reached,
             minSeq=batch.get("min_seq"), legacyThrough=legacy_through,
             trimmed=rebuild_trimmed, calib=calib, upper=base_upper, stop=stop)
    if rebuild_trimmed:
        logx.log("usage.calibrate", "旧行重建遇到裁剪缺口（扫不到旧 through 之前），保持 partial",
                 level="WARN", sid=dsh_session_id, minSeq=batch.get("min_seq"),
                 legacyThrough=legacy_through)

    if box["stale"]:
        logx.log("usage.observe", "逐页保存遇到过期边界，本批丢弃", level="WARN",
                 sid=dsh_session_id, generation=cur_gen)
        return {"row": store.usage_get(instance_id, dsh_session_id),
                "coverage": "partial", "reason": "stale_boundary",
                "committed": False, "pages": pages}

    # ---- D-3：锚点只在**完整切片**上比对 ----
    events_all = batch.get("events") or []
    anchor_mismatch = False
    if (isinstance(confirmed, int) and reached and prog.get("anchor_digest")
            and not batch.get("missing_seq") and not batch.get("page_error")
            and _slice_complete(events_all, int(confirmed))):
        now_anchor = _anchor_slice_digest(events_all, int(confirmed))
        if now_anchor and now_anchor != prog.get("anchor_digest"):
            anchor_mismatch = True
    if anchor_mismatch:
        row, ok = store.usage_reset_generation(
            instance_id, dsh_session_id, int(upper), reason="anchor_mismatch",
            expect_generation=box["gen"], expect_confirmed=box["confirmed"],
            expect_batch_upper=box["upper"], expect_before=box["before"],
            clear_summary=True)
        logx.log("usage.observe", "锚点不匹配：一次事务完成换代+清摘要", level="WARN",
                 sid=dsh_session_id, accepted=ok)
        return {"row": store.usage_get(instance_id, dsh_session_id),
                "coverage": "partial",
                "reason": "anchor_mismatch" if ok else "stale_boundary",
                "committed": False, "pages": pages,
                "generation": (row or {}).get("scan_generation")}

    # ---- 未触达可信下界：不提交可见摘要 ----
    if not reached:
        reason = "not_reached:%s" % (stop or "unknown")
        if stop == dsh_read.STOP_PAGE_ERROR:
            reason = "page_error"
        elif stop == dsh_read.STOP_EMPTY_ANOMALY:
            reason = "empty_anomaly"
        elif stop == dsh_read.STOP_MISSING_SEQ:
            reason = "missing_seq"
        elif stop == dsh_read.STOP_NO_PROGRESS:
            reason = "no_progress"
        elif stop == dsh_read.STOP_TRIMMED:
            reason = "trimmed"
        logx.log("usage.observe", "本批未触达可信下界，保留旧摘要", level="INFO",
                 sid=dsh_session_id, stop=stop, pages=pages,
                 batchEvents=acc["ev"], reason=reason,
                 missingCount=batch.get("missing_count"))
        return {"row": store.usage_get(instance_id, dsh_session_id),
                "coverage": "partial", "reason": reason, "stop": stop,
                "committed": False, "pages": pages,
                "batchEventCount": acc["ev"], "nextBeforeSeq": box["before"],
                "generation": box["gen"]}

    # ---- 完整覆盖。空增量按正常返回，不报并发冲突（D-3 要求）----
    if acc["ev"] == 0:
        # 空增量 = 本批确实没有新事件（或会话本来就是空的），且已经触达可信下界。
        # 对外报 complete 与 2.1.17 起的既有语义一致（v217-A3）。
        # **若该会话此前没有任何摘要行**，需要落一行「已核实到 H、计数 0」的记录，
        # 否则 public(None) 会给 unavailable，调用方看不出「已核实」。
        # 这不是改计数（计数本来就是 0），只是把「已核实」这件事记下来。
        if prev_usage is None:
            store.usage_upsert(instance_id, dsh_session_id, {
                "observed_through_seq": int(upper),
                "observed_event_count": 0, "observed_payload_bytes": 0,
                "observed_turn_count": 0,
                "first_event_at": None, "last_event_at": None,
                "last_observed_at": _now(), "coverage": "complete",
                "measurement_version": MEASUREMENT_VERSION, "warning_stage": 0,
            })
        logx.log("usage.observe", "空增量：无新增，不提交不改计数", sid=dsh_session_id,
                 confirmed=confirmed, upper=upper)
        return {"row": store.usage_get(instance_id, dsh_session_id),
                "coverage": "complete",
                "reason": "committed", "committed": False, "pages": pages,
                "batchEventCount": 0, "generation": box["gen"],
                "confirmedSeq": int(upper)}

    new_anchor = _anchor_slice_digest(events_all, int(upper))
    replace_mode = bool(needs_rebuild)
    usage_row, prog_row, ok = store.usage_commit_batch(
        instance_id, dsh_session_id,
        {"event_count": acc["ev"], "payload_bytes": acc["by"], "turn_count": acc["tu"],
         "first_event_at": acc["first"], "last_event_at": acc["last"]},
        new_confirmed=int(upper), expect_generation=box["gen"],
        expect_confirmed=box["confirmed"], expect_batch_upper=box["upper"],
        expect_before=box["before"],
        anchor_digest=new_anchor, replace=replace_mode)
    if not ok:
        logx.log("usage.observe", "提交被判定过期（并发或边界已变），本次结果丢弃",
                 level="WARN", sid=dsh_session_id, generation=box["gen"],
                 upper=box["upper"], confirmed=box["confirmed"])
        return {"row": store.usage_get(instance_id, dsh_session_id),
                "coverage": "partial", "reason": "stale_boundary",
                "committed": False, "pages": pages, "generation": box["gen"]}

    # 校准标记：只有「旧行」在可信校准/重建完成这一次才置位（D-2 第 1、4 条）
    if is_legacy_uncalibrated:
        prog_row = store.usage_mark_calibrated(instance_id, dsh_session_id,
                                               MEASUREMENT_VERSION) or prog_row
        logx.log("usage.calibrate", "旧行校准完成，标记 calibrated_version",
                 sid=dsh_session_id, instance=instance_id,
                 version=MEASUREMENT_VERSION, rebuilt=replace_mode)
    logx.log("usage.observe", "本批完整覆盖，已提交摘要", sid=dsh_session_id,
             upper=upper, events=acc["ev"], bytes=acc["by"], turns=acc["tu"],
             pages=pages, stop=stop, replace=replace_mode)
    return {"row": usage_row, "progress": prog_row, "coverage": "complete",
            "reason": "committed", "stop": stop, "committed": True, "pages": pages,
            "batchEventCount": acc["ev"], "confirmedSeq": int(upper),
            "generation": (prog_row or {}).get("scan_generation")}


def _slice_complete(events: list, boundary: int) -> bool:
    """D-3：边界切片 (boundary-8, boundary] 是不是**完整**取得（不含半截）。

    只要切片内出现一条缺 seq 的事件、或切片下端没有被覆盖到，就不能拿它断言「历史被替换」。
    """
    lo = int(boundary) - ANCHOR_SLICE_SPAN + 1
    seqs = set()
    for ev in (events or []):
        seq = ev.get("seq")
        if isinstance(ev.get("seq"), int):
            if lo <= seq <= int(boundary):
                seqs.add(seq)
        # 有记录却没 seq，无法判断它是否落在切片内 → 保守判不完整
        elif isinstance(ev.get("type"), str):
            return False
    # 切片下端必须真的拿到（否则只是「尾部对齐」，无法比对同范围）
    return bool(seqs) and min(seqs) <= lo


def observe_upstream(store, instance_id: str, dsh_session_id: str,
                     max_pages: int = BATCH_MAX_PAGES,
                     budget_sec: float = BATCH_BUDGET_SEC) -> dict:
    """对上游做一次**按批增量**观测（2.1.23 #14 的对外入口，供 observe=1 调用）。

    只读缓存路径（observe=0 / send）**不会**调到这里。
    """
    return observe_incremental(store, instance_id, dsh_session_id,
                               max_pages=max_pages, budget_sec=budget_sec)


def public(row: dict | None) -> dict:
    """store 行 → 响应里的 usage 对象（camelCase，与既有契约风格一致）。"""
    if not row:
        return {
            "instanceId": None, "dshSessionId": None,
            "observedThroughSeq": None, "observedEventCount": 0,
            "observedPayloadBytes": 0, "observedTurnCount": 0,
            "firstEventAt": None, "lastEventAt": None, "lastObservedAt": None,
            "coverage": "unavailable", "measurementVersion": MEASUREMENT_VERSION,
            "warningStage": 0,
        }
    return {
        "instanceId": row.get("instance_id"),
        "dshSessionId": row.get("dsh_session_id"),
        "observedThroughSeq": row.get("observed_through_seq"),
        "observedEventCount": int(row.get("observed_event_count") or 0),
        "observedPayloadBytes": int(row.get("observed_payload_bytes") or 0),
        "observedTurnCount": int(row.get("observed_turn_count") or 0),
        "firstEventAt": row.get("first_event_at"),
        "lastEventAt": row.get("last_event_at"),
        "lastObservedAt": row.get("last_observed_at"),
        "coverage": row.get("coverage") or "partial",
        "measurementVersion": int(row.get("measurement_version") or 1),
        "warningStage": int(row.get("warning_stage") or 0),
    }


def send_snapshot(store, instance_id: str | None, dsh_session_id: str | None) -> dict:
    """2.1.22 #4：给 /v2/send 响应用的只读缓存快照，不触发任何上游翻页。

    无样本时返回全 0 + coverage=unavailable（并补上实际会话标识）；有样本时原样沿用
    usage.public 的字段与覆盖度（partial 不被抹平成 complete）。
    """
    row = None
    if instance_id and dsh_session_id:
        row = store.usage_get(instance_id, dsh_session_id)
    obj = public(row)
    if row is None:
        obj = dict(obj, instanceId=instance_id, dshSessionId=dsh_session_id)
    return obj
