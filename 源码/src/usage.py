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
    """把一次事件观测并入会话用量摘要。

    events：本轮上游返回的事件列表（已按 seq 去重的一页或多页合并结果）；
    coverage：本轮观测覆盖标记（complete/partial/unavailable）。

    只在事件 seq > 已推进的 observed_through_seq 时累计（防同一页重复拉取重复计数）。
    2.1.18（审查-2.1.16手写改动.md 中2）：读-改-写整体包进 BEGIN IMMEDIATE 事务，
    两路并发 observe 同一会话不再互相覆盖丢计数；返回 (row, crossedStage)。
    """
    with store.tx():
        prev = store.usage_get(instance_id, dsh_session_id) or {}
        through = prev.get("observed_through_seq")
        n_new = 0
        bytes_new = 0
        max_seq = through
        first_seq = None
        last_seq = None
        first_at = None
        last_at = None
        turn_seqs = set()
        for ev in events or []:
            if not isinstance(ev, dict):
                continue
            seq = ev.get("seq")
            if not isinstance(seq, int):
                continue  # 无 seq 无法去重，不累计（宁少勿重）
            if through is not None and seq <= through:
                continue  # 已观测过的区间，跳过
            if first_seq is None or seq < first_seq:
                first_seq = seq
                first_at = ev.get("time")
            if last_seq is None or seq > last_seq:
                last_seq = seq
                last_at = ev.get("time")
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


def observe_upstream(store, instance_id: str, dsh_session_id: str,
                     max_pages: int = 30) -> dict:
    """对上游做一次受限全量翻页观测（每轮预算：max_pages 页 × 400 条）。

    翻页没走完（hasMore 仍为真）记 coverage='partial'，部分计数不当总量。
    事件有 time 字段时才填 first/last_event_at；没有可靠时间戳就不显示跨度（评估 §6-4）。
    """
    from . import dsh_read, service
    gw = service.gateway(store, instance_id)
    page = dsh_read.fetch_events(gw, dsh_session_id, max_messages=400,
                                 max_pages=max_pages)
    events = page.get("events") or []
    coverage = page.get("coverage") or "partial"
    return observe(store, instance_id, dsh_session_id, events, coverage)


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
