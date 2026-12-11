# -*- coding: utf-8 -*-
# 管什么：GET /v2/session/events 的查询参数解析、上游分页取数、在看门狗侧按 seq 过滤与投影、
#         记录数/字节数限额、系统注入标记、nextSinceSeq 游标。
# 不管什么：不做 HTTP、不发 RPC 本身（经 dsh_gateway）、不判断任务完成。
"""事件增量读取（规格 §3.4 / WD-022 / WDS-07）。

上游 session/events 只支持「往回翻」（beforeSeq / throughSeq），没有「取更新」的参数。
所以增量在本地做：取回一页后按 sinceSeq 过滤，再把游标 nextSinceSeq 交给调用方。
coverage 说明这次结果是不是完整覆盖（upstream=被上游页数/条数截断）。
"""

from __future__ import annotations

import json

from . import dsh_read, errors

# 2.1.15：默认收紧。实测"不传参"会端回 257,739 字节 / 163 条，而调用方多数只是想
# 问"有没有新消息"。全量能力保留（maxBytes=0 或传大值），但不再当默认。
DEFAULT_MAX_RECORDS = 50
DEFAULT_MAX_BYTES = 65536
MAX_RECORDS = 500
MIN_BYTES = 1024
MAX_BYTES = 1048576
FIELDS = ("seq", "type", "time", "data")
SYSTEM_INJECTION = "system-injection"
# 2.1.0 / N-006：shape 决定返回哪种形状。默认 records 保证旧调用方（2.0.8 契约）永远有 records。
SHAPES = ("records", "events", "both")
DEFAULT_SHAPE = "records"
# 上游一次能吐多少条 message 就直接要多少；本地再按 maxRecords 截
UPSTREAM_PAGE = 400
UPSTREAM_PAGES = 6


def _int_param(query: dict, key: str, lo: int, hi: int, default=None):
    raw = query.get(key)
    if isinstance(raw, list):
        raw = raw[0] if raw else None
    if raw is None or raw == "":
        return default
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        raise errors.invalid("查询参数 %s 必须是整数" % key, field=key, min=lo, max=hi)
    if value < lo or value > hi:
        raise errors.invalid("查询参数 %s 必须在 %d..%d 之间" % (key, lo, hi),
                             field=key, min=lo, max=hi)
    return value


def _str_param(query: dict, key: str):
    raw = query.get(key)
    if isinstance(raw, list):
        raw = raw[0] if raw else None
    if raw is None:
        return None
    text = str(raw).strip()
    return text or None


def parse_args(query: dict) -> dict:
    """解析并校验全部参数；任何非法值都是 400 INVALID_REQUEST（含 details）。"""
    since = _int_param(query, "sinceSeq", 0, 2 ** 62)
    before = _int_param(query, "beforeSeq", 0, 2 ** 62)
    through = _int_param(query, "throughSeq", 0, 2 ** 62)
    after_raw = _int_param(query, "afterSeq", 0, 2 ** 62)
    if after_raw is not None and since is not None:
        raise errors.invalid("afterSeq 与 sinceSeq 不能同时使用",
                             fields=["afterSeq", "sinceSeq"],
                             nextAction="use_sinceSeq_only")
    deprecated = []
    if after_raw is not None:
        since = after_raw              # 过渡期：afterSeq 等价 sinceSeq
        deprecated.append("afterSeq")

    max_records = _int_param(query, "maxRecords", 1, MAX_RECORDS, DEFAULT_MAX_RECORDS)
    # 2.1.0 / N-010：maxMessages 继续接受（不破坏既有调用），但它不参与取数——
    # 实际拉取用固定上游窗口 + maxRecords。用到了就给弃用提示，引导改 maxRecords。
    max_messages = _int_param(query, "maxMessages", 1, 10000, None)
    if max_messages is not None:
        deprecated.append("maxMessages")
        if "maxRecords" not in query:
            # 只给了 maxMessages：按它的语义等价映射到 maxRecords，避免"传了没反应"
            max_records = max(1, min(int(max_messages), MAX_RECORDS))
    # 2.1.15：maxBytes=0 表示**不限**（拿全量，与 2.1.14 及以前的行为一致）。
    # 其它值仍按 MIN_BYTES..MAX_BYTES 校验；传大值按值执行（上限 MAX_BYTES）。
    raw_bytes = query.get("maxBytes")
    if isinstance(raw_bytes, list):
        raw_bytes = raw_bytes[0] if raw_bytes else None
    unlimited_bytes = False
    if raw_bytes is not None and str(raw_bytes).strip() == "0":
        max_bytes = 0
        unlimited_bytes = True
    else:
        max_bytes = _int_param(query, "maxBytes", MIN_BYTES, MAX_BYTES, DEFAULT_MAX_BYTES)

    # 2.1.0 / N-006：返回形状。未给 = records（旧入口必有 records）。
    shape = _str_param(query, "shape") or DEFAULT_SHAPE
    if shape not in SHAPES:
        raise errors.invalid("shape 只接受 records, events, both",
                             field="shape", allowed=list(SHAPES))

    # 2.1.0 / N-014：过滤系统注入（在选页与算预算之前）
    excl_raw = _str_param(query, "excludeSystemInjection")
    exclude_sys = str(excl_raw).strip().lower() in ("1", "true", "yes") if excl_raw else False

    types_raw = _str_param(query, "types")
    types = None
    if types_raw:
        types = [t.strip() for t in types_raw.split(",") if t.strip()]
        if not types:
            raise errors.invalid("types 不能是空列表", field="types")

    fields_raw = _str_param(query, "fields")
    fields = list(FIELDS)
    if fields_raw:
        fields = [f.strip() for f in fields_raw.split(",") if f.strip()]
        bad = [f for f in fields if f not in FIELDS]
        if bad:
            raise errors.invalid("fields 只接受 seq,type,time,data",
                                 field="fields", unknown=bad, allowed=list(FIELDS))
        if not fields:
            raise errors.invalid("fields 不能是空列表", field="fields")

    return {"sinceSeq": since, "beforeSeq": before, "throughSeq": through,
            "maxRecords": max_records, "maxMessages": max_messages,
            "maxBytes": max_bytes, "types": types, "fields": fields,
            "shape": shape, "excludeSystemInjection": exclude_sys,
            "maxBytesUnlimited": unlimited_bytes,
            "deprecatedParameters": deprecated}


def _record_json(record: dict) -> str:
    return json.dumps(record, ensure_ascii=False, sort_keys=False)


def project(event: dict, fields: list) -> dict:
    """按 fields 投影 + 恒定补 isSystemInjection（调用方靠它跳过系统注入）。"""
    out = {}
    for name in FIELDS:
        if name in fields:
            out[name] = event.get(name)
    # data 里的大事件只留摘要的字段也带上，避免调用方以为丢了
    for extra in ("turn", "size", "digest", "trimmed"):
        if extra in event:
            out[extra] = event.get(extra)
    out["isSystemInjection"] = event.get("type") == SYSTEM_INJECTION
    return out


def to_legacy_records(events: list) -> list:
    """把摊平的事件还原成 2.0.8 的 records 结构（旧客户端唯一认识的形状）。

    2.0.8 是把上游 session/events 的返回原样透传，形如：
      {"records": [{"type": "...", "event": {"seq":1,"type":"...","data":{...},"time":...}}],
       "hasMore": bool, "cursor": int}
    2.0.9 起响应里同时给 records（旧结构，完全不变）与 events（新结构），
    这样按 2.0.8 契约写的调用方（教材第十二节、盯单脚本、WorkBuddy 侧）不会读到 0 条。
    """
    out = []
    for ev in events or []:
        if not isinstance(ev, dict):
            continue
        item = {"seq": ev.get("seq"), "type": ev.get("type")}
        if "time" in ev:
            item["time"] = ev.get("time")
        if "data" in ev:
            item["data"] = ev.get("data")
        # 上游本来就有的字段原样带上，别丢
        for extra in ("turn", "size", "digest", "trimmed"):
            if extra in ev:
                item[extra] = ev.get(extra)
        out.append({"type": ev.get("type"), "event": item})
    return out


def _envelope_size(payload: dict) -> int:
    """2.1.0 / N-007：计量单位是**最终 UTF-8 HTTP JSON 实体**（含信封、数组、元数据）。

    与单条记录大小之和不同：JSON 的方括号/逗号、字段名重复、信封的 ok/data/traceId
    都要算。用最终序列化结果量，才能保证"我说不超过 maxBytes"是真的。
    """
    return len(json.dumps(payload, ensure_ascii=False, sort_keys=False).encode("utf-8"))


def _build_payload(kept: list, kept_raw: list, args: dict, coverage: str,
                   has_more: bool, next_since, truncated_by: str) -> dict:
    """按 shape 组装 data。shape=records 只给 records；events 只给 events；both 两份。"""
    shape = args.get("shape") or DEFAULT_SHAPE
    data = {}
    if shape in ("records", "both"):
        # records 保持 2.0.8 的 {type,event:{...}} 形状，且永不投影（旧客户端不知道 fields）
        data["records"] = to_legacy_records(kept_raw)
    if shape in ("events", "both"):
        data["events"] = kept
    data["count"] = len(kept)
    data["recordCount"] = len(kept)
    data["shape"] = shape
    data["hasMore"] = has_more
    data["nextSinceSeq"] = next_since
    data["truncatedBy"] = truncated_by
    data["coverage"] = coverage
    data["deprecatedParameters"] = list(args.get("deprecatedParameters") or [])
    return data


def fetch(gw, session_id: str, args: dict) -> dict:
    """取事件 → 过滤 → 选页 → 按整响应体算预算 → 按 shape 组装。

    2.1.0 行为变化（N-005 / N-006 / N-007 / N-013 / N-014）：
    - 没有 sinceSeq：取**最新**且容得下的一页（旧实现按 seq 升序截头，留下的是最旧的）；
    - 有 sinceSeq：从最小未读序号往前取，避免跳读；
    - 默认 shape=records，只有显式 shape=events/both 才出投影后的 events；
    - maxBytes 按最终序列化实体算，不是单条记录大小之和；
    - 空增量原样回填传入的 sinceSeq（不再把 nextSinceSeq 置 None 让调用方回退）；
    - excludeSystemInjection 在选页与算预算之前过滤。
    """
    page = dsh_read.fetch_events(gw, session_id, max_messages=UPSTREAM_PAGE,
                                 max_pages=UPSTREAM_PAGES,
                                 through_seq=args["throughSeq"])
    raw_events = page.get("events") or []
    upstream_coverage = page.get("coverage") or "unavailable"

    selected = []
    for ev in raw_events:
        seq = ev.get("seq")
        if not isinstance(seq, int):
            continue
        if args["sinceSeq"] is not None and seq <= args["sinceSeq"]:
            continue
        if args["beforeSeq"] is not None and seq >= args["beforeSeq"]:
            continue
        if args["throughSeq"] is not None and seq > args["throughSeq"]:
            continue
        if args.get("excludeSystemInjection") and ev.get("type") == SYSTEM_INJECTION:
            continue
        if args["types"] and ev.get("type") not in args["types"]:
            continue
        selected.append(ev)
    selected.sort(key=lambda e: e.get("seq") or 0)

    incremental = args["sinceSeq"] is not None
    # N-005：无游标时优先保留**较新**的记录。上游按 seq 升序返回，所以要倒着挑再翻回来。
    candidates = list(selected) if incremental else list(reversed(selected))

    truncated_by = "none"
    max_records = int(args["maxRecords"])
    # 2.1.15：maxBytes=0 表示"要全量"，此时**不再按 maxRecords 截断**——
    # 否则传 0 只拿到 50 条，与"拿全量"的语义矛盾。
    unlimited_bytes_early = bool(args.get("maxBytesUnlimited")) or int(args["maxBytes"]) <= 0
    trimmed_by_records = (not unlimited_bytes_early) and len(candidates) > max_records
    if trimmed_by_records:
        candidates = candidates[:max_records]
        truncated_by = "records"

    budget = int(args["maxBytes"])
    unlimited = bool(args.get("maxBytesUnlimited")) or budget <= 0
    kept, kept_raw = [], []
    used = 0
    for ev in candidates:
        rec = project(ev, args["fields"])
        trial_raw = kept_raw + [ev]
        trial = kept + [rec]
        # 2.1.15：maxBytes=0（不限）时不做字节预算，但仍受 maxRecords 限制；
        # 这条路径要保留旧的"全量"能力。
        if unlimited:
            kept = trial
            kept_raw = trial_raw
            continue
        payload = _build_payload(trial, trial_raw, args, upstream_coverage,
                                 True, None, truncated_by)
        cost = _envelope_size(payload)
        if kept and cost > budget:
            truncated_by = "bytes" if truncated_by == "none" else truncated_by
            break
        if not kept and cost > budget:
            # 单条独自就超限：不无限重试、也不把 JSON 切半，明确告诉调用方这条太大。
            seq = ev.get("seq")
            raise errors.AppError(
                413, "EVENT_TOO_LARGE",
                "单条事件超过 maxBytes，无法返回完整记录",
                {"seq": seq, "maxBytes": budget,
                 "nextAction": "raise_maxBytes_or_narrow_fields"})
        kept = trial
        kept_raw = trial_raw
        used = cost

    if incremental:
        # 从最小未读往前取：交付顺序仍是升序，游标取最大 seq
        kept.sort(key=lambda e: e.get("seq") or 0)
        kept_raw.sort(key=lambda e: e.get("seq") or 0)
    else:
        # 最新一页：恢复升序交付
        kept.sort(key=lambda e: e.get("seq") or 0)
        kept_raw.sort(key=lambda e: e.get("seq") or 0)

    upstream_hit = bool(page.get("hasMore")) and upstream_coverage != "complete"
    if truncated_by == "none" and upstream_hit:
        truncated_by = "upstream"

    # N-013：空集要原样回填传入的 sinceSeq，否则调用方会以为游标丢了而从头扫。
    next_since = None
    if kept:
        seqs = [r.get("seq") for r in kept if isinstance(r.get("seq"), int)]
        if seqs:
            next_since = max(seqs)
    if next_since is None and incremental:
        next_since = args["sinceSeq"]

    has_more = truncated_by != "none"
    data = _build_payload(kept, kept_raw, args, upstream_coverage,
                          has_more, next_since, truncated_by)
    # 2.1.15：显式给一个布尔，调用方不用自己推 truncatedBy。
    # truncated = 这一页被任何原因截断了（records / bytes / upstream）。
    data["truncated"] = bool(has_more)
    # 截断时必须给 nextSinceSeq，指向"已返回最后一条之后"；
    # 若 kept 为空但被 upstream 截断，回填传入的 sinceSeq（沿用 N-013 口径）。
    if data["truncated"] and data.get("nextSinceSeq") is None:
        data["nextSinceSeq"] = args["sinceSeq"] if incremental else None
    data["maxBytesUnlimited"] = bool(args.get("maxBytesUnlimited"))
    data["maxRecords"] = int(args["maxRecords"])
    data["maxBytes"] = int(args["maxBytes"])
    return data