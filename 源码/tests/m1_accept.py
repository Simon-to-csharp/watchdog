# -*- coding: utf-8 -*-
# 管什么：M1 验收自测（5 条标准）——状态五字段、rpcId 定位与轮次配对、三种终态识别、测试会话实跑、上下文满会话终态分布。
# 不管什么：不投递消息、不改 DSH 数据、不建表；只读 + 本地断言。
"""M1 验收：python tests/m1_accept.py（需 DSH 在跑，cookie 从 dsh_bridge.json 或环境变量取）。"""

from __future__ import annotations

import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from src import dsh_gateway, dsh_read  # noqa: E402

TEST_SID = "session-e2bb055f-1ca9-41fa-b5cd-907445f2ba3d"
CTX_FULL_SID = "session-a60b1573-0d98-4ce6-802e-d64de914c495"
MAIN_SID = "session-3b4e25e4-86ac-4594-aa2f-234e0230cb0b"
PROBE_RPC = "v2probe-9348ad011b3a"


def dev_gateway():
    """开发期取连接：环境变量优先，其次 v1 的 dsh_bridge.json。打包版走 /v2/connection。"""
    base = os.environ.get("DSH_BASE", "").strip()
    cookie = os.environ.get("DSH_COOKIE", "").strip()
    if base and cookie:
        return dsh_gateway.DshGateway(base, cookie=cookie)
    # 凭据可能在三处：本层、1.0 的运行目录、旧版布局。按顺序找第一个存在的。
    candidates = [
        os.path.join(os.path.dirname(ROOT), "dsh_bridge.json"),
        os.path.join(os.path.dirname(os.path.dirname(ROOT)), "看门狗1.0-已封版", "运行", "dsh_bridge.json"),
        os.path.join(os.path.dirname(os.path.dirname(ROOT)), "程序", "dsh_bridge.json"),
    ]
    cfg = {}
    for cfg_path in candidates:
        if os.path.isfile(cfg_path):
            with open(cfg_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            break
    port = cfg.get("port") or 10119
    return dsh_gateway.DshGateway("http://127.0.0.1:%d" % port, cookie=cfg.get("cookie", ""))


def show(title, obj):
    print("\n== %s" % title)
    print(json.dumps(obj, ensure_ascii=False, indent=1)[:2400])


def check(label, ok, detail=""):
    print("  [%s] %s %s" % ("PASS" if ok else "FAIL", label, detail))
    return bool(ok)


def main():
    gw = dev_gateway()
    results = []

    # ---- 1. session/state 五字段 ----
    st_raw = gw.session_state(TEST_SID)
    st = dsh_read.normalize_state(st_raw)
    show("1. session/state（测试会话）", {"raw": st_raw, "extracted": {k: st[k] for k in dsh_read.STATE_FIELDS}})
    missing = [k for k in dsh_read.STATE_FIELDS if k not in st_raw]
    results.append(check("state 契约五字段全部存在", not missing, "missing=%s" % missing))
    results.append(check("state.cursor 是整数", isinstance(st.get("cursor"), int), "cursor=%r" % st.get("cursor")))

    # ---- 2. events 分页 + rpcId 定位 + 轮次配对 ----
    got = dsh_read.fetch_events(gw, TEST_SID, max_messages=40, max_pages=4,
                                stop_when=lambda evs: bool(dsh_read.find_user_messages(evs, PROBE_RPC)))
    hits = dsh_read.find_user_messages(got["events"], PROBE_RPC)
    pair = dsh_read.pair_turn(got["events"], hits[0]["seq"]) if hits else {}
    show("2. rpcId 定位与轮次配对（测试会话）", {
        "pages": got["pages"], "coverage": got["coverage"], "events": len(got["events"]),
        "hitSeqs": [h["seq"] for h in hits],
        "source": (hits[0]["data"].get("source") if hits else None),
        "pair": {"association": pair.get("association"), "turn": pair.get("turn"),
                 "turnStartSeq": pair.get("turnStartSeq"), "turnEndSeq": pair.get("turnEndSeq"),
                 "reasonKind": pair.get("reasonKind")},
    })
    results.append(check("按 rpcId 找到 user/message", bool(hits), "seq=%s" % [h["seq"] for h in hits]))
    results.append(check("配对到 turn/start 与 turn/end",
                         pair.get("turn") is not None and pair.get("turnEndSeq") is not None,
                         "turn=%s start=%s end=%s" % (pair.get("turn"), pair.get("turnStartSeq"), pair.get("turnEndSeq"))))

    # ---- 3. 三种终态识别（合成夹具 + 真实分布）----
    fixture = [
        {"type": "turn/end", "seq": 10, "data": {"turn": 1, "reason": {"kind": "completed"}}},
        {"type": "turn/end", "seq": 20, "data": {"turn": 2, "reason": {"kind": "error", "error": {
            "code": "CONTEXT_WINDOW_EXCEEDED", "message": "trae: context length exceeded"}}}},
        {"type": "turn/end", "seq": 30, "data": {"turn": 3, "reason": {"kind": "aborted"}}},
    ]
    kinds = dsh_read.turn_end_kinds(fixture)
    pair_err = dsh_read.pair_turn(
        [{"type": "turn/start", "seq": 15, "data": {"turn": 2}}, fixture[1]],
        16)
    show("3. 三种终态识别（夹具）", {"kinds": kinds, "errorReason": pair_err.get("reason"),
                                "providerHint": dsh_read.provider_hint(pair_err.get("reason"))})
    results.append(check("completed/error/aborted 三值全识别",
                         kinds["completed"] == 1 and kinds["error"] == 1 and kinds["aborted"] == 1,
                         str(kinds)))
    results.append(check("error.reason 原样保留 + providerHint",
                         (pair_err.get("reason") or {}).get("error", {}).get("code") == "CONTEXT_WINDOW_EXCEEDED"
                         and dsh_read.provider_hint(pair_err.get("reason")) == "trae",
                         "hint=%r" % dsh_read.provider_hint(pair_err.get("reason"))))

    # ---- 4. 测试会话实跑：turn 号 / 终态 / 错误块原文 ----
    summary4 = {"session": TEST_SID, "turn": pair.get("turn"),
                "reasonKind": pair.get("reasonKind"), "reasonRaw": pair.get("reason")}
    st_test = dsh_read.normalize_state(gw.session_state(TEST_SID))
    ev_test = dsh_read.fetch_events(gw, TEST_SID, max_messages=60, max_pages=3)
    summary4["lastTurnEnd"] = dsh_read.last_turn_end(ev_test["events"], st_test.get("cursor"))
    summary4["coverage"] = ev_test["coverage"]
    show("4. 测试会话实跑结果", summary4)
    results.append(check("测试会话终态可读出", pair.get("reasonKind") in ("completed", "error", "aborted"),
                         "kind=%s" % pair.get("reasonKind")))
    results.append(check("lastTurnEnd 在 cursor 截面内",
                         summary4["lastTurnEnd"] is not None
                         and summary4["lastTurnEnd"]["seq"] <= (st_test.get("cursor") or 0),
                         "lastEndSeq=%s cursor=%s" % ((summary4["lastTurnEnd"] or {}).get("seq"), st_test.get("cursor"))))

    # ---- 4b. 错误块原文（主会话里那条 QUOTA）----
    main_ev = dsh_read.fetch_events(gw, MAIN_SID, max_messages=400, max_pages=8,
                                    stop_when=lambda evs: dsh_read.turn_end_kinds(evs)["error"] >= 1)
    errs = []
    for ev in main_ev["events"]:
        if ev.get("type") != "turn/end":
            continue
        reason = (ev.get("data") or {}).get("reason") or {}
        if reason.get("kind") == "error":
            errs.append({"seq": ev["seq"], "turn": reason and (ev.get("data") or {}).get("turn"),
                         "reason": reason,
                         "providerHint": dsh_read.provider_hint(reason)})
    show("4b. 真实错误终态原文（主会话）", {"count": len(errs), "first": errs[:1],
                                    "coverage": main_ev["coverage"]})

    # ---- 5. 上下文满会话：最后 3 个 turn/end ----
    ctx_ev = dsh_read.fetch_events(gw, CTX_FULL_SID, max_messages=200, max_pages=6,
                                   stop_when=lambda evs: len([e for e in evs if e.get("type") == "turn/end"]) >= 3)
    ctx_st = dsh_read.normalize_state(gw.session_state(CTX_FULL_SID))
    ends = [e for e in ctx_ev["events"] if e.get("type") == "turn/end"]
    last3 = []
    for ev in ends[-3:]:
        reason = (ev.get("data") or {}).get("reason") or {}
        last3.append({"seq": ev["seq"], "turn": (ev.get("data") or {}).get("turn"),
                      "kind": reason.get("kind"),
                      "errorCode": (reason.get("error") or {}).get("code"),
                      "errorHead": ((reason.get("error") or {}).get("message") or "")[:160]})
    show("5. 上下文满会话（最后 3 个 turn/end）", {
        "session": CTX_FULL_SID, "state": {k: ctx_st[k] for k in dsh_read.STATE_FIELDS},
        "turnEndTotalRead": len(ends), "last3": last3,
        "kinds": dsh_read.turn_end_kinds(ctx_ev["events"]),
        "lastTurnEnd": dsh_read.last_turn_end(ctx_ev["events"], ctx_st.get("cursor")),
        "coverage": ctx_ev["coverage"]})
    results.append(check("上下文满会话能读出 ≥3 个终态", len(ends) >= 3, "n=%d" % len(ends)))

    print("\nM1 ACCEPTANCE: %d/%d PASS" % (sum(1 for r in results if r), len(results)))
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
