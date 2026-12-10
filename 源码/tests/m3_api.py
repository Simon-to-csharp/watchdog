# -*- coding: utf-8 -*-
"""M3 全链路自测：起真实 HTTP 服务（临时数据目录），逐个打 16 个接口 + 错误路径。

用法：python tests/m3_api.py
依赖：本机 DSH 在跑、..\..\..\看门狗1.0-已封版\运行\dsh_bridge.json（或环境变量指向的凭据）里有可用 cookie。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = os.path.join(os.path.dirname(ROOT), "临时")
sys.path.insert(0, ROOT)

DATA = os.path.join(TMP, "m3_data")
if os.path.isdir(DATA):
    shutil.rmtree(DATA, ignore_errors=True)
os.makedirs(DATA, exist_ok=True)
os.environ["DSH_WATCHDOG_DATA"] = DATA

from src import auth as authx          # noqa: E402
from src import errors, leases, requests as reqs, server, store as st  # noqa: E402

TEST_SID = "session-e2bb055f-1ca9-41fa-b5cd-907445f2ba3d"
WORKSPACE = "638fc020-1429-46ca-8a10-cf245bfd6eb4"
WB1, WB2 = "wb-m3-A", "wb-m3-B"
DB = os.path.join(DATA, "watchdog.db")

TRACE_FILE = os.path.join(TMP, "test_sessions.txt")
PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  PASS " if cond else "  FAIL ") + name + (("  " + str(extra)) if extra else ""))


def bridge_cookie():
    for cand in (os.path.join(ROOT, "..", "dsh_bridge.json"),
                 os.path.join(ROOT, "..", "..", "看门狗1.0-已封版", "运行", "dsh_bridge.json"),
                 os.path.join(ROOT, "..", "..", "程序", "dsh_bridge.json")):
        if os.path.isfile(cand):
            p = cand
            break
    with open(p, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data.get("cookie") or "", data.get("port")


BASE = ""


def track_session(sid: str, note: str = "") -> None:
    """测试建的会话必须留痕并改成一眼能认出的名字，别在用户的 DSH 里留无名垃圾。"""
    if not sid:
        return
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        os.makedirs(os.path.dirname(TRACE_FILE), exist_ok=True)
        with open(TRACE_FILE, "a", encoding="utf-8") as f:
            f.write("%s\t%s\t%s\n" % (sid, stamp, note))
    except OSError:
        pass
    try:
        from src.dsh_gateway import DshGateway
        cookie, port = bridge_cookie()
        gw = DshGateway("http://127.0.0.1:%s" % port, cookie=cookie)
        gw.rpc("session/rename",
               {"request": {"sessionId": sid,
                            "title": "[TEST] m3-%s" % time.strftime("%m%d-%H%M%S")}}, timeout=20)
    except Exception as e:  # noqa: BLE001 - 留痕比改名重要，改名失败只提示不中断
        print("  !! 改名失败（会话仍在，见 %s）：%s" % (TRACE_FILE, e))


def call(method, path, body=None, wb=None, expect=None, timeout=90):
    url = BASE + path
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if wb:
        req.add_header("X-Wb-Session-Id", wb)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read()
    try:
        payload = json.loads(raw.decode("utf-8"))
    except ValueError:
        payload = {"raw": raw.decode("utf-8", "replace")}
    if expect is not None and status != expect:
        print("  !! %s %s -> %s %s" % (method, path, status, json.dumps(payload, ensure_ascii=False)[:300]))
    return status, payload


def errcode(payload):
    return ((payload or {}).get("error") or {}).get("code")


def fresh_instance_status():
    """M5 复核 ①：全新空数据目录 + 只有 auth.json（从没走过 /v2/connection）
    → GET /status 顶层 instanceId 必须非空，且与 dsh.instanceId 一致。
    第一屏死锁就是这么来的：顶层为 null → UI 跳过工作区加载 → 选不了工作区 → 发不出第一条。
    """
    cookie, port = bridge_cookie()
    fresh = os.path.join(TMP, "m5_fresh")
    if os.path.isdir(fresh):
        shutil.rmtree(fresh, ignore_errors=True)
    os.makedirs(fresh, exist_ok=True)
    with open(os.path.join(fresh, "auth.json"), "w", encoding="utf-8") as f:
        json.dump({"baseUrl": "http://127.0.0.1:%s" % port, "cookie": cookie,
                   "savedAt": int(time.time() * 1000)}, f, ensure_ascii=False)
    old_env = os.environ.get("DSH_WATCHDOG_DATA")
    os.environ["DSH_WATCHDOG_DATA"] = fresh
    srv2 = None
    try:
        srv2 = server.start(port=None, db_path=os.path.join(fresh, "watchdog.db"))
        threading.Thread(target=srv2.serve_forever, daemon=True).start()
        url = "http://127.0.0.1:%d/status" % srv2.port
        with urllib.request.urlopen(url, timeout=20) as resp:
            status, raw = resp.status, resp.read()
        payload = json.loads(raw.decode("utf-8"))
        d = payload.get("data") or {}
        top = d.get("instanceId")
        dsh_inst = (d.get("dsh") or {}).get("instanceId")
        check("全新目录仅 auth.json → /status 顶层 instanceId 非空（与 dsh.instanceId 一致）",
              status == 200 and bool(top) and top == dsh_inst, "top=%s dsh=%s" % (top, dsh_inst))
    except Exception as e:  # noqa: BLE001 - 自测脚本要把异常说出来
        check("全新目录仅 auth.json → /status 顶层 instanceId 非空", False, repr(e))
    finally:
        if srv2 is not None:
            srv2.shutdown()
            srv2.server_close()
        if old_env is None:
            os.environ.pop("DSH_WATCHDOG_DATA", None)
        else:
            os.environ["DSH_WATCHDOG_DATA"] = old_env


def main():
    global BASE
    cookie, port = bridge_cookie()
    print("== 准备：数据目录 %s，DSH 端口 %s ==" % (DATA, port))
    authx.save("http://127.0.0.1:%s" % port, cookie)

    srv = server.start(port=None, db_path=DB)
    BASE = "http://127.0.0.1:%d" % srv.port
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    print("== 服务已起 %s ==" % BASE)
    side = st.Store(st.connect(DB), DB)
    try:
        run(side, srv)
    except Exception:  # noqa: BLE001 - 自测脚本必须把异常说出来，不能吞
        traceback.print_exc()
        FAIL.append("run() 抛出未捕获异常（见上方堆栈）")
    finally:
        srv.shutdown()
        srv.server_close()
        side.close()
    try:
        fresh_instance_status()
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        FAIL.append("fresh_instance_status() 抛出未捕获异常")
    print("\n== 结果：PASS %d / FAIL %d ==" % (len(PASS), len(FAIL)))
    if FAIL:
        print("失败项：" + "; ".join(FAIL))
    return 0 if not FAIL else 1


def run(side, srv):
    # 1 GET /status
    s, p = call("GET", "/status", expect=200)
    d = p.get("data") or {}
    check("GET /status 有凭据且 schema=1", s == 200 and d.get("hasCredential") is True
          and (d.get("db") or {}).get("schema") == 1, d.get("dsh"))

    # 2 GET /v2/state（首次无实例 → 由 gateway 就近登记）
    s, p = call("GET", "/v2/state", expect=200)
    d = p.get("data") or {}
    inst = (d.get("relay") or {}).get("instanceId")
    check("GET /v2/state connected 且带回 instanceId",
          s == 200 and (d.get("dsh") or {}).get("state") == "connected" and bool(inst), inst)
    check("GET /v2/state 带 protocolVersion/relay/inbox/config",
          d.get("protocolVersion") == "2" and isinstance(d.get("inbox"), dict)
          and isinstance(d.get("config"), dict))

    # 3 GET /v2/config + PATCH
    s, p = call("GET", "/v2/config", expect=200)
    rev = (p.get("data") or {}).get("revision")
    check("GET /v2/config 返回 revision", s == 200 and isinstance(rev, int), rev)
    s, p = call("PATCH", "/v2/config",
                {"revision": rev, "idleTimeoutMinutes": 45,
                 "defaultWorkspaceId": WORKSPACE, "defaultSessionId": TEST_SID}, expect=200)
    d = p.get("data") or {}
    check("PATCH /v2/config 生效（revision+1、idle=45）",
          s == 200 and d.get("revision") == rev + 1 and d.get("idleTimeoutMinutes") == 45
          and d.get("defaultSessionId") == TEST_SID, d.get("revision"))
    s, p = call("PATCH", "/v2/config", {"revision": rev, "idleTimeoutMinutes": 30}, expect=409)
    check("PATCH /v2/config 旧 revision → 409 CONFIG_CONFLICT",
          s == 409 and errcode(p) == "CONFIG_CONFLICT"
          and ((p.get("error") or {}).get("details") or {}).get("currentRevision") == rev + 1)

    # 4 工作区 / 会话列表
    s, p = call("GET", "/v2/workspaces?instanceId=%s" % inst, expect=200)
    items = (p.get("data") or {}).get("items") or []
    titles = [i.get("title") for i in items]
    check("GET /v2/workspaces 含「工具空间」", s == 200 and "工具空间" in titles, titles)
    s, p = call("GET", "/v2/sessions?instanceId=%s&workspaceId=%s" % (inst, WORKSPACE), expect=200)
    sits = (p.get("data") or {}).get("items") or []
    check("GET /v2/sessions 按工作区过滤且字段收敛",
          s == 200 and sits and all(i.get("workspaceId") == WORKSPACE for i in sits)
          and all("cwd" not in i for i in sits), len(sits))

    # 5 鉴权 / 参数校验
    s, p = call("POST", "/v2/send", {"clientMessageId": "x", "text": "hi"}, expect=401)
    check("POST /v2/send 无 X-Wb-Session-Id → 401 CLIENT_AUTH_REQUIRED",
          s == 401 and errcode(p) == "CLIENT_AUTH_REQUIRED")
    s, p = call("POST", "/v2/send", {"clientMessageId": "x"}, wb=WB1, expect=400)
    check("POST /v2/send 缺 text → 400 INVALID_REQUEST",
          s == 400 and errcode(p) == "INVALID_REQUEST")
    s, p = call("POST", "/v2/send",
                {"clientMessageId": "x", "text": "hi", "dshSessionId": TEST_SID,
                 "newSession": {"fromLeaseId": "nope"}}, wb=WB1, expect=400)
    check("POST /v2/send 互斥参数 → 400", s == 400 and errcode(p) == "INVALID_REQUEST")

    # 6 投递 + 幂等
    s, p = call("POST", "/v2/send",
                {"clientMessageId": "m3-a1", "text": "[m3 自测 A1] 只回一个字：好",
                 "dshSessionId": TEST_SID}, wb=WB1, expect=200)
    d = p.get("data") or {}
    request = d.get("request") or {}
    lease = d.get("lease") or {}
    rid = request.get("requestId")
    check("POST /v2/send 首次投递 accepted",
          s == 200 and request.get("sendState") == "accepted"
          and request.get("dshPromptRequestId", "").startswith("wd-")
          and lease.get("leaseId"), (request.get("sendState"), rid))
    s, p = call("POST", "/v2/send",
                {"clientMessageId": "m3-a1", "text": "[m3 自测 A1] 只回一个字：好",
                 "dshSessionId": TEST_SID}, wb=WB1, expect=200)
    d = p.get("data") or {}
    check("POST /v2/send 同 clientMessageId 幂等回原 Request",
          s == 200 and d.get("replayed") is True
          and (d.get("request") or {}).get("requestId") == rid)
    s, p = call("POST", "/v2/send",
                {"clientMessageId": "m3-a1", "text": "改了正文",
                 "dshSessionId": TEST_SID}, wb=WB1, expect=409)
    check("POST /v2/send 同 ID 不同正文 → 409 IDEMPOTENCY_CONFLICT",
          s == 409 and errcode(p) == "IDEMPOTENCY_CONFLICT")

    # 7 409 SESSION_BUSY（另一 WB 留一条未落定的投递）
    seed, _ = reqs.begin(side, WB2, "m3-busy-seed", "占位", inst, TEST_SID, WORKSPACE)
    s, p = call("POST", "/v2/send",
                {"clientMessageId": "m3-a2", "text": "[m3 自测 A2]", "dshSessionId": TEST_SID},
                wb=WB1, expect=409)
    occ = ((p.get("error") or {}).get("details") or {}).get("occupiedBy") or {}
    check("POST /v2/send 同会话在飞 → 409 SESSION_BUSY 带占用者",
          s == 409 and errcode(p) == "SESSION_BUSY" and occ.get("requestId") == seed["request_id"],
          occ)
    reqs.mark_failed(side, seed["request_id"], "自测占位释放")

    # 8 证据（等 turn/end 落定）
    ev = None
    for _ in range(60):
        s, p = call("GET", "/v2/requests/%s" % rid, expect=200, timeout=30)
        d = p.get("data") or {}
        ev = d.get("evidence")
        if ev and ev.get("turnEndSeq"):
            break
        time.sleep(0.5)
    check("GET /v2/requests/{id} 配到轮次与终态",
          s == 200 and bool(ev) and isinstance(ev.get("turn"), int)
          and isinstance(ev.get("turnEndSeq"), int)
          and ev.get("association") in ("matched", "shared_turn", "unconfirmed"),
          (ev or {}).get("turn"), )
    if ev:
        print("     证据：turn=%s start=%s end=%s reason=%s assoc=%s" % (
            ev.get("turn"), ev.get("turnStartSeq"), ev.get("turnEndSeq"),
            json.dumps(ev.get("reason"), ensure_ascii=False), ev.get("association")))
    s, p = call("GET", "/v2/requests/m3-nope", expect=404)
    check("GET /v2/requests 不存在 → 404 REQUEST_NOT_FOUND",
          s == 404 and errcode(p) == "REQUEST_NOT_FOUND")

    # 9 握手列表 / 改超时 / 代次校验
    s, p = call("GET", "/v2/handshakes?wbSessionId=%s" % WB1, expect=200)
    items = (p.get("data") or {}).get("items") or []
    lid = lease.get("leaseId")
    gen = lease.get("generation")
    got = [i for i in items if i.get("leaseId") == lid]
    check("GET /v2/handshakes 列出本 WB 的活跃握手",
          s == 200 and got and got[0].get("state") == "active"
          and isinstance(got[0].get("remainingMs"), int), len(items))
    s, p = call("PATCH", "/v2/handshakes/%s" % lid,
                {"generation": gen, "idleTimeoutMinutes": 60}, expect=200)
    check("PATCH 握手改超时 → idleTimeoutMinutes=60",
          s == 200 and (p.get("data") or {}).get("idleTimeoutMinutes") == 60)
    s, p = call("PATCH", "/v2/handshakes/%s" % lid,
                {"generation": gen - 1, "idleTimeoutMinutes": 20}, expect=409)
    check("PATCH 握手旧代次 → 409 STALE_GENERATION",
          s == 409 and errcode(p) == "STALE_GENERATION")
    s, p = call("PATCH", "/v2/handshakes/%s" % lid,
                {"generation": gen, "idleTimeoutMinutes": 5000}, expect=400)
    check("PATCH 握手超时越界 → 400", s == 400 and errcode(p) == "INVALID_REQUEST")

    # 10 收件箱
    s, p = call("POST", "/v2/inbox/messages",
                {"clientMessageId": "m3-in-1", "text": "留言一", "sourceInstanceId": inst,
                 "sourceDshSessionId": TEST_SID, "recipientWbSessionId": WB1}, expect=201)
    d = p.get("data") or {}
    mid = d.get("messageId")
    check("POST /v2/inbox/messages → 201 带 messageId",
          s == 201 and bool(mid) and d.get("recipientWbSessionId") == WB1, mid)
    s, p = call("POST", "/v2/inbox/messages",
                {"clientMessageId": "m3-in-1", "text": "留言一", "sourceInstanceId": inst,
                 "sourceDshSessionId": TEST_SID, "recipientWbSessionId": WB1}, expect=201)
    check("POST /v2/inbox/messages 重复 → 同 messageId",
          s == 201 and (p.get("data") or {}).get("messageId") == mid
          and (p.get("data") or {}).get("duplicate") is True)
    s, p = call("POST", "/v2/inbox/claim", {"limit": 10}, wb=WB1, expect=200)
    citems = (p.get("data") or {}).get("items") or []
    mine = [i for i in citems if i.get("messageId") == mid]
    token = (mine[0] or {}).get("claimToken") if mine else None
    check("POST /v2/inbox/claim 领到留言并给 claimToken",
          s == 200 and mine and token and isinstance(mine[0].get("claimExpiresAt"), int))
    s, p = call("POST", "/v2/inbox/ack",
                {"messageId": mid, "claimToken": "wrong"}, wb=WB1, expect=409)
    check("POST /v2/inbox/ack 错凭据 → 409 CLAIM_EXPIRED",
          s == 409 and errcode(p) == "CLAIM_EXPIRED")
    s, p = call("POST", "/v2/inbox/ack", {"messageId": mid, "claimToken": token},
                wb=WB1, expect=200)
    check("POST /v2/inbox/ack 正确凭据 → ackedAt",
          s == 200 and isinstance((p.get("data") or {}).get("ackedAt"), int))
    s, p = call("POST", "/v2/inbox/ack", {"messageId": mid, "claimToken": token},
                wb=WB1, expect=200)
    check("POST /v2/inbox/ack 重复确认幂等", s == 200)

    # 11 会话状态 / 事件透传
    s, p = call("GET", "/v2/session/state?instanceId=%s&dshSessionId=%s" % (inst, TEST_SID),
                expect=200)
    d = p.get("data") or {}
    stt = d.get("state") or {}
    check("GET /v2/session/state 五字段齐全",
          s == 200 and all(k in stt for k in
                           ("cursor", "active", "running", "queue", "pendingInput"))
          and d.get("eventCoverage") in ("complete", "partial", "unavailable"), d.get("eventCoverage"))
    check("GET /v2/session/state 带 lastTurnEnd",
          isinstance(d.get("lastTurnEnd"), dict) and "seq" in d["lastTurnEnd"])
    s, p = call("GET", "/v2/session/events?instanceId=%s&dshSessionId=%s&maxMessages=20"
                % (inst, TEST_SID), expect=200)
    d = p.get("data") or {}
    check("GET /v2/session/events 原样透传 cursor/records/hasMore",
          s == 200 and "cursor" in d and isinstance(d.get("records"), list)
          and "hasMore" in d, (d.get("cursor"), len(d.get("records") or [])))
    s, p = call("GET", "/v2/session/state?instanceId=%s&dshSessionId=session-nope"
                % inst, expect=404)
    check("GET /v2/session/state 未知会话 → 404 SESSION_NOT_FOUND",
          s == 404 and errcode(p) == "SESSION_NOT_FOUND")

    # 12 newSession（从活跃握手派生新会话）
    s, p = call("POST", "/v2/send",
                {"clientMessageId": "m3-new-1", "text": "[m3 自测 新会话] 只回一个字：好",
                 "newSession": {"fromLeaseId": lid}}, wb=WB1, expect=200)
    d = p.get("data") or {}
    nlease = d.get("lease") or {}
    new_sid = nlease.get("dshSessionId")
    check("POST /v2/send newSession 真建出会话与新握手",
          s == 200 and new_sid and new_sid != TEST_SID
          and (d.get("request") or {}).get("sendState") == "accepted", new_sid)
    if new_sid:
        track_session(new_sid, "m3 自测 newSession 派生")
        s, p = call("GET", "/v2/session/state?instanceId=%s&dshSessionId=%s" % (inst, new_sid),
                    expect=200)
        check("新建会话可读状态", s == 200 and "cursor" in ((p.get("data") or {}).get("state") or {}))

    # 13 释放（手动）与幂等
    s, p = call("POST", "/v2/handshakes/%s/release" % lid, {"generation": gen}, expect=200)
    d = p.get("data") or {}
    check("POST release → state=released reason=manual",
          s == 200 and d.get("state") == "released" and d.get("releaseReason") == "manual", d.get("state"))
    s, p = call("POST", "/v2/handshakes/%s/release" % lid, {"generation": gen}, expect=200)
    check("POST release 同代重复 → 原结果", s == 200 and (p.get("data") or {}).get("state") == "released")
    s, p = call("POST", "/v2/handshakes/%s/release" % lid, {"generation": gen - 1}, expect=409)
    check("POST release 旧代次 → 409 STALE_GENERATION",
          s == 409 and errcode(p) == "STALE_GENERATION")
    s, p = call("POST", "/v2/send",
                {"clientMessageId": "m3-rel-1", "text": "x",
                 "newSession": {"fromLeaseId": lid}}, wb=WB1, expect=409)
    check("已释放握手建会话 → 409 STALE_GENERATION",
          s == 409 and errcode(p) == "STALE_GENERATION")

    # 14 过期回收（直接改库触发，再验证不活跃）
    lease2 = leases.require(side, nlease.get("leaseId"))
    side.conn.execute("UPDATE handshake SET expires_at=? WHERE lease_id=?",
                      (st.now_ms() - 1000, lease2["lease_id"]))
    side.conn.commit()
    n = leases.expire_due(side)  # 返回被回收的 lease_id 列表
    again = leases.get(side, lease2["lease_id"])
    check("过期回收把握手转 expired/idle_timeout",
          len(n) >= 1 and again["state"] == "expired" and again["release_reason"] == "idle_timeout",
          again["state"])
    s, p = call("GET", "/v2/handshakes", expect=200)
    ids = [i.get("leaseId") for i in ((p.get("data") or {}).get("items") or [])]
    check("GET /v2/handshakes 不含已过期握手", again["lease_id"] not in ids)

    # 15 默认路由（不给 dshSessionId，只剩默认设置这条路）
    s, p = call("POST", "/v2/send",
                {"clientMessageId": "m3-def-1", "text": "[m3 自测 默认路由] 只回一个字：好"},
                wb=WB1, expect=200)
    d = p.get("data") or {}
    check("POST /v2/send 走默认设置路由到默认会话",
          s == 200 and (d.get("request") or {}).get("dshSessionId") == TEST_SID,
          (d.get("request") or {}).get("dshSessionId"))
    s, p = call("PATCH", "/v2/config",
                {"revision": ((p.get("data") or {}).get("config") or {}).get("revision") or
                 (call("GET", "/v2/config")[1].get("data") or {}).get("revision"),
                 "resetRouteFor": WB1}, expect=200)
    check("PATCH /v2/config resetRouteFor 清路由", s == 200)

    # 16 POST /v2/connection（补测：缺参数与连不上两种失败路径；成功路径需真 token 链接，留给手工验收）
    s, p = call("POST", "/v2/connection", {}, expect=400)
    check("POST /v2/connection 缺 browserAccessUrl → 400",
          s == 400 and errcode(p) == "INVALID_REQUEST")
    s, p = call("POST", "/v2/connection", {"browserAccessUrl": "http://127.0.0.1:1/?token=nope"},
                expect=None)
    check("POST /v2/connection 连不上 → 502/503 且不吞错",
          s in (502, 503) and errcode(p) in ("DSH_OFFLINE", "DSH_REJECTED", "DSH_AUTH_REQUIRED"),
          "%s %s" % (s, errcode(p)))

    # 17 legacy 与未知路由
    s, p = call("GET", "/inbox", expect=410)
    check("老接口 /inbox → 410 LEGACY_ENDPOINT_RETIRED",
          s == 410 and errcode(p) == "LEGACY_ENDPOINT_RETIRED")
    s, p = call("GET", "/v2/nope", expect=404)
    check("未知接口 → 404 INVALID_REQUEST", s == 404 and errcode(p) == "INVALID_REQUEST")
    s, p = call("GET", "/v2/workspaces", expect=200)
    d = p.get("data") or {}
    check("GET /v2/workspaces 缺 instanceId → 200 且回退到活跃实例",
          s == 200 and bool(d.get("instanceId")) and len(d.get("items") or []) > 0,
          "%s items=%d inst=%s" % (s, len(d.get("items") or []), d.get("instanceId")))
    s, p = call("GET", "/v2/sessions", expect=200)
    d = p.get("data") or {}
    check("GET /v2/sessions 缺 instanceId → 200 且不报 400",
          s == 200 and bool(d.get("instanceId")), "%s inst=%s" % (s, d.get("instanceId")))
    s, p = call("GET", "/v2/workspaces?instanceId=inst-nope", expect=400)
    check("GET /v2/workspaces 未知实例 → 400", s == 400)

    # 18 M5 复核回归（WorkBuddy 2026-12-09 FAIL 三项的防再犯断言）
    s, p = call("POST", "/v2/send", {"clientMessageId": "m5-notarget-%d" % int(time.time()),
                                    "text": "无目标投递"}, wb="wb-m5-C", expect=None)
    check("POST /v2/send 不带目标 → 非 500（503/400 可接受）",
          s != 500, "%s %s" % (s, errcode(p)))
    s, p = call("POST", "/v2/send", {"clientMessageId": "m5-boolns-%d" % int(time.time()),
                                     "text": "x", "newSession": True}, wb="wb-m5-C", expect=400)
    check("POST /v2/send newSession=true → 400 不是 500",
          s == 400 and errcode(p) == "INVALID_REQUEST", "%s %s" % (s, errcode(p)))
    s, p = call("POST", "/v2/send", {"clientMessageId": "m5-emptyns-%d" % int(time.time()),
                                     "text": "x", "newSession": {}}, wb="wb-m5-C", expect=400)
    check("POST /v2/send newSession={} → 400 不是 500",
          s == 400 and errcode(p) == "INVALID_REQUEST", "%s %s" % (s, errcode(p)))
    s, p = call("POST", "/v2/send", {"clientMessageId": "m5-strsid-%d" % int(time.time()),
                                     "text": "x", "dshSessionId": 123}, wb="wb-m5-C", expect=400)
    check("POST /v2/send dshSessionId 非字符串 → 400",
          s == 400 and errcode(p) == "INVALID_REQUEST", "%s %s" % (s, errcode(p)))

    # 19 V2.0.2 回归：串握手（P0）/ 未分配留言（P1）/ 默认空闲 10 分钟（P1）
    sid2 = new_sid or TEST_SID
    with side.tx() as c:   # 腾干净：这个会话上的活跃握手除 wb-v2-A 外全部放掉，保证下面测的是「A 独占」
        c.execute("UPDATE handshake SET state='released',release_reason='manual' "
                  "WHERE state='active' AND dsh_session_id=? AND wb_session_id<>'wb-v2-A'", (sid2,))
    la = leases.create_or_renew(side, "wb-v2-A", inst, sid2, WORKSPACE, idle_timeout_ms=600000)
    la_id = la.get("leaseId") or la.get("lease_id")
    la_gen = la.get("generation")
    s, p = call("POST", "/v2/send", {"clientMessageId": "v2-cross-%d" % int(time.time()),
                                     "text": "抢", "dshSessionId": sid2}, wb="wb-v2-B", expect=None)
    det = ((p.get("error") or {}).get("details") or {})
    check("串握手：B 借用 A 的活跃握手投递 → 409 SESSION_BUSY + 带占用者",
          s == 409 and errcode(p) == "SESSION_BUSY" and det.get("owner") == "wb-v2-A"
          and det.get("leaseId") == la_id and isinstance(det.get("remainingMs"), int),
          "%s %s %s" % (s, errcode(p), det))
    res = leases.resolve(side, "wb-v2-A", {"dshSessionId": sid2})
    rl = res.get("lease") or {}
    check("同一 WB 再来 → 复用原代次，不新起租约",
          res.get("kind") == "lease"
          and (rl.get("leaseId") or rl.get("lease_id")) == la_id
          and rl.get("generation") == la_gen,
          "%s %s gen=%s" % (res.get("kind"), rl.get("lease_id"), rl.get("generation")))
    adopt_blocked = False
    try:
        leases.create_or_renew(side, "wb-v2-B", inst, sid2, WORKSPACE)
    except errors.AppError as e:
        adopt_blocked = (getattr(e, "http", getattr(e, "status", None)) == 409
                         and e.code == errors.SESSION_BUSY)
    check("adopt 路径（create_or_renew）也挡别的 WB → 409 SESSION_BUSY", adopt_blocked)

    s, p = call("POST", "/v2/inbox/messages",
                {"clientMessageId": "v2-un-%d" % int(time.time()), "text": "无人握手的留言",
                 "instanceId": inst, "dshSessionId": "session-v2-none-9999"},
                wb="wb-v2-D", expect=201)
    d = p.get("data") or {}
    mid_u = d.get("messageId") or ""
    check("inbox 缺 recipient → 201 且 recipientWbSessionId=null",
          s == 201 and bool(mid_u) and d.get("recipientWbSessionId") is None, "%s %s" % (s, d))
    s, p = call("POST", "/v2/inbox/claim", {"limit": 50}, wb="wb-v2-E", expect=200)
    ids = [i.get("messageId") for i in ((p.get("data") or {}).get("items") or [])]
    check("claim 默认只领自己的 → 未分配留言不在里面", s == 200 and mid_u not in ids, len(ids))
    s, p = call("POST", "/v2/inbox/claim", {"limit": 50, "includeUnassigned": True},
                wb="wb-v2-E", expect=200)
    got = [i for i in ((p.get("data") or {}).get("items") or []) if i.get("messageId") == mid_u]
    check("claim includeUnassigned=true → 领到未分配留言", bool(got), len(got))
    s, p = call("POST", "/v2/inbox/claim", {"limit": 50}, wb="wb-v2-F", expect=200)
    ids2 = [i.get("messageId") for i in ((p.get("data") or {}).get("items") or [])]
    check("领取后接收者固定为领取者，别的 WB 拿不到", mid_u not in ids2)

    fresh = st.Store(path=os.path.join(DATA, "fresh_v202.db"))
    try:
        check("新库默认空闲 10 分钟", fresh.config()["idleTimeoutMinutes"] == 10,
              fresh.config().get("idleTimeoutMinutes"))
    finally:
        fresh.close()


if __name__ == "__main__":
    raise SystemExit(main())
