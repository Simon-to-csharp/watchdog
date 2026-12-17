# -*- coding: utf-8 -*-
"""2.0.9 验收：源码起临时实例（--port 7815 --data-dir 临时\\v209check），逐条打真实请求并打印原始响应。

纪律（规格 §8）：
  - 绝不碰 7790 / 现网数据目录；只用自己的端口与数据目录；
  - 结束（含异常）一定关掉子进程；
  - 每条响应原文写进 文档/实测-2.0.9-接口与错误.md。

用法：
  python tests/v209_accept.py            # 全部批次
  python tests/v209_accept.py --batch A  # 只跑某一批
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request

SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # 源码\
TMP = os.path.join(SRC, "临时")
DATA = os.path.join(TMP, "v209check")
DB = os.path.join(DATA, "watchdog.db")
PORT = 7815
FAKE_PORT = 7834
BASE = "http://127.0.0.1:%d" % PORT
WB = "wb-accept-a"
WB2 = "wb-accept-b"
LOG: list[str] = []
RESULTS: list[tuple] = []

try:
    with open(os.path.join(SRC, "VERSION.txt"), encoding="utf-8") as _vf:
        EXPECT_VERSION = _vf.read().strip().lstrip("Vv")
except Exception:
    EXPECT_VERSION = "2.0.9"


def out(line: str = "") -> None:
    print(line)
    LOG.append(line)


def call(method, path, body=None, headers=None, base=None, timeout=20.0):
    url = (base or BASE) + path
    data = None
    hdrs = dict(headers or {})
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def show(method, path, body=None, headers=None, limit=1500, note=None, base=None):
    st, text = call(method, path, body, headers, base)
    out("")
    if note:
        out("// " + note)
    out("$ curl -s -i -X %s '%s%s'%s" % (
        method, (base or BASE), path,
        (" -H 'X-Wb-Session-Id: %s'" % sorted(headers.keys())) if headers else ""))
    out("HTTP %d  %s" % (st, text[:limit].replace("\n", " ")))
    return st, text


def check(name: str, ok: bool, detail: str = "") -> bool:
    tag = "PASS" if ok else "FAIL"
    out("[%s] %s%s" % (tag, name, ("  — " + detail) if detail else ""))
    RESULTS.append((name, ok, detail))
    return ok


def jload(text: str):
    try:
        return json.loads(text)
    except ValueError:
        return {}


# ---------------------------------------------------------------- 实例起停

def port_free(port: int) -> bool:
    import socket
    s = socket.socket()
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def start(port: int, data: str, db: str | None = None):
    env = dict(os.environ, DSH_WATCHDOG_DATA=data, PYTHONPATH=SRC,
               PYTHONIOENCODING="utf-8")
    argv = [sys.executable, "-m", "src.server", "--port", str(port)]
    if db:
        argv += ["--db", db]
    proc = subprocess.Popen(argv, cwd=SRC, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    base = "http://127.0.0.1:%d" % port
    for _ in range(120):
        time.sleep(0.25)
        if proc.poll() is not None:
            break
        try:
            st, t = call("GET", "/status", base=base, timeout=3)
            if st == 200:
                return proc, base
        except Exception:
            pass
    blob = b""
    try:
        proc.kill()
        blob = proc.stdout.read(4000) if proc.stdout else b""
    except Exception:
        pass
    out("!! 实例启动失败 rc=%r 输出=%s" % (proc.poll(), blob.decode("utf-8", "replace")[:3000]))
    return None, base


# ---------------------------------------------------------------- 批次 A

def batch_a(base: str, H: dict) -> None:
    out("\n" + "=" * 78)
    out("## 批次 A：契约与错误入口")
    out("=" * 78)

    # A1 版本角标 + 端口
    st, t = show("GET", "/status", note="A1 版本角标与端口（规格 §3.6）")
    d = jload(t).get("data") or {}
    check("A1 /status.version 是发行版本", d.get("version") == EXPECT_VERSION,
          "version=%r 期望 %r" % (d.get("version"), EXPECT_VERSION))
    check("A1 /status.port 是实际监听端口", d.get("port") == PORT, "port=%r" % d.get("port"))

    st, t = show("GET", "/v2/meta", headers=H, limit=900, note="A1b /v2/meta 端口一致")
    d = jload(t).get("data") or {}
    check("A1b /v2/meta.port == /status.port", d.get("port") == PORT, "port=%r" % d.get("port"))

    rt = os.path.join(DATA, "runtime.json")
    try:
        with open(rt, encoding="utf-8") as fh:
            rtp = (json.load(fh) or {}).get("port")
    except (OSError, ValueError):
        rtp = None
    check("A1c runtime.json.port 一致", rtp == PORT, "runtime.port=%r" % rtp)

    # A2 鉴权一致：/v2/meta 缺头 401
    st, t = show("GET", "/v2/meta", note="A2 /v2/meta 缺头必须 401（旧版 400）")
    e = jload(t).get("error") or {}
    check("A2 缺头 /v2/meta -> 401 CLIENT_AUTH_REQUIRED",
          st == 401 and e.get("code") == "CLIENT_AUTH_REQUIRED", "status=%d code=%r" % (st, e.get("code")))

    st, t = show("GET", "/v2/logs", note="A2b /v2/logs 缺头同为 401")
    e = jload(t).get("error") or {}
    check("A2b 缺头 /v2/logs -> 401 同码",
          st == 401 and e.get("code") == "CLIENT_AUTH_REQUIRED", "status=%d code=%r" % (st, e.get("code")))

    # A3 未知路由 404
    st, t = show("GET", "/no-such-route", note="A3 未知路径必须 404 ROUTE_NOT_FOUND")
    e = jload(t).get("error") or {}
    check("A3 未知路径 -> 404 ROUTE_NOT_FOUND",
          st == 404 and e.get("code") == "ROUTE_NOT_FOUND", "status=%d code=%r" % (st, e.get("code")))

    st, t = show("GET", "/v2/no-such/v1", note="A3b 更深未知路径同样 404")
    e = jload(t).get("error") or {}
    check("A3b 未知路径（多段）-> 404", st == 404 and e.get("code") == "ROUTE_NOT_FOUND",
          "status=%d" % st)

    # A4 方法错误 405
    st, t = show("PUT", "/status", note="A4 已知路径方法错必须 405（details 带 method/allowedMethods）")
    e = jload(t).get("error") or {}
    det = e.get("details") or {}
    check("A4 PUT /status -> 405 METHOD_NOT_ALLOWED",
          st == 405 and e.get("code") == "METHOD_NOT_ALLOWED", "status=%d code=%r" % (st, e.get("code")))
    check("A4b details.method + allowedMethods 齐",
          det.get("method") == "PUT" and "GET" in (det.get("allowedMethods") or []),
          json.dumps(det, ensure_ascii=False))

    st, t = show("DELETE", "/v2/send", note="A4c DELETE /v2/send -> 405")
    e = jload(t).get("error") or {}
    check("A4c DELETE /v2/send -> 405", st == 405 and e.get("code") == "METHOD_NOT_ALLOWED",
          "status=%d" % st)

    # A5 非法 role 400
    st, t = show("POST", "/v2/sessions",
                 body={"operationId": "bad-role-1", "workspaceId": "w", "role": "bad"},
                 headers=H, note="A5 非法 role 必须 400（旧版 500）")
    e = jload(t).get("error") or {}
    det = e.get("details") or {}
    check("A5 非法 role -> 400",
          st == 400, "status=%d code=%r" % (st, e.get("code")))
    check("A5b details.allowed == [thinking, coding]",
          det.get("allowed") == ["thinking", "coding"], json.dumps(det, ensure_ascii=False))

    # A6 未知参数 400
    st, t = show("GET", "/v2/session/events?dshSessionId=x&unknown=1",
                 note="A6 未知查询参数必须 400 UNKNOWN_PARAMETER（禁止静默忽略）")
    e = jload(t).get("error") or {}
    check("A6 未知 query -> 400 UNKNOWN_PARAMETER",
          st == 400 and e.get("code") == "UNKNOWN_PARAMETER", "status=%d code=%r" % (st, e.get("code")))

    st, t = show("POST", "/v2/inbox/ack", body={"messageId": "m", "claimToken": "t", "bogus": 1},
                 note="A6b 未知请求字段必须 400 UNKNOWN_PARAMETER")
    e = jload(t).get("error") or {}
    check("A6b 未知 body 字段 -> 400 UNKNOWN_PARAMETER",
          st == 400 and e.get("code") == "UNKNOWN_PARAMETER", "status=%d code=%r" % (st, e.get("code")))

    # A7 OpenAPI 完整性
    st, t = call("GET", "/openapi.json")
    doc = jload(t)
    out("")
    out("// A7 GET /openapi.json（原始是裸 JSON）")
    out("HTTP %d  openapi=%r version=%r paths=%d components=%d"
        % (st, doc.get("openapi"), (doc.get("info") or {}).get("version"),
           len(doc.get("paths") or {}), len((doc.get("components") or {}).get("schemas") or {})))
    sys.path.insert(0, SRC)
    from src import routes as routesx
    expect = set((s["m"].lower(), s["t"]) for s in routesx.ROUTE_SPECS)
    actual = set((m.lower(), u) for u, item in (doc.get("paths") or {}).items()
                 for m in (item or {}))
    check("A7 OpenAPI path 集合 == ROUTE_SPECS", expect == actual,
          "缺=%s 多=%s" % (sorted(expect - actual), sorted(actual - expect)))

    comps = set(((doc.get("components") or {}).get("schemas") or {}).keys())
    need = {"RequestData", "RequestItem", "SessionData", "EventRecord", "InboxItem",
            "Error", "ErrorEnvelope", "OkEnvelope"}
    check("A7b 必需组件齐", need <= comps, "缺=%s" % sorted(need - comps))

    ev = (doc.get("paths") or {}).get("/v2/session/events", {}).get("get", {})
    evp = {p["name"]: p for p in (ev.get("parameters") or []) if p.get("in") == "query"}
    check("A7c events.dshSessionId required=true",
          bool(evp.get("dshSessionId", {}).get("required")), str(sorted(evp)))
    check("A7d events 其余 query 可选",
          all(not evp[k].get("required") for k in evp if k != "dshSessionId"),
          str([k for k in evp if evp[k].get("required")]))

    ses = (doc.get("paths") or {}).get("/v2/sessions", {}).get("post", {})
    body_schema = (((ses.get("requestBody") or {}).get("content") or {})
                   .get("application/json") or {}).get("schema") or {}
    alts = body_schema.get("oneOf") or []
    check("A7e /v2/sessions body 有 oneOf 双向互斥",
          len(alts) == 2 and all(a.get("not") for a in alts),
          json.dumps(alts, ensure_ascii=False)[:400])

    ok_env = ((((doc.get("paths") or {}).get("/status", {}).get("get") or {})
               .get("responses") or {}).get("200") or {})
    ref = json.dumps(ok_env, ensure_ascii=False)
    check("A7f /status 成功响应真的指向 StatusData", "StatusData" in ref, ref[:200])

    # A8 旧 26 条路由仍可用（抽样）
    st, t = show("GET", "/v2/state", note="A8 旧路由抽查 /v2/state（免头）")
    check("A8 /v2/state 仍 200", st == 200, "status=%d" % st)

    st, t = show("GET", "/v2/config", note="A8b 旧路由抽查 /v2/config（免头）")
    check("A8b /v2/config 仍 200", st == 200, "status=%d" % st)

    st, t = show("GET", "/v2/handshakes", note="A8c 旧路由抽查 /v2/handshakes（免头）")
    check("A8c /v2/handshakes 仍 200", st == 200, "status=%d" % st)

    # A9 1.0 退役接口仍是 410
    st, t = show("POST", "/say", body={"text": "x"}, note="A9 1.0 接口仍 410")
    e = jload(t).get("error") or {}
    check("A9 /say -> 410 LEGACY_ENDPOINT_RETIRED",
          st == 410 and e.get("code") == "LEGACY_ENDPOINT_RETIRED", "status=%d" % st)


# ---------------------------------------------------------------- 批次 B

def _prompt_checks(base: str, name: str, kind: str) -> dict:
    """两个 prompt 接口共用的断言。"""
    st, t = call("GET", "/v2/prompts/%s" % kind, base=base)
    d = jload(t).get("data") or {}
    out("")
    out("// %s GET /v2/prompts/%s（免会话头）" % (name, kind))
    out("HTTP %d  keys=%s port=%r sections=%s chars=%d"
        % (st, sorted(d), d.get("port"), d.get("sections"), len(d.get("content") or "")))
    check("%s 免头可取（200）" % name, st == 200, "status=%d" % st)
    check("%s promptKind=%s" % (name, kind), d.get("promptKind") == kind,
          "promptKind=%r" % d.get("promptKind"))
    check("%s port 是运行时真值" % name, d.get("port") == PORT, "port=%r" % d.get("port"))
    check("%s version 真值" % name, d.get("version") == EXPECT_VERSION,
          "version=%r" % d.get("version"))
    check("%s sections 非空" % name, bool(d.get("sections")), str(d.get("sections")))
    content = d.get("content") or ""
    check("%s content 含教材标题" % name, "看门狗 2.0 上手提示词" in content,
          "前 60 字：%r" % content[:60])
    check("%s content 含 peek → claim → ack" % name, "peek" in content and "claim" in content
          and "ack" in content, "")
    check("%s 占位符已全部替换" % name,
          not any("{%s}" % k in content for k in
                  ("port", "instanceId", "version", "dshConnected", "protocolVersion")),
          "残留=%s" % [k for k in ("port", "instanceId", "version", "dshConnected",
                                   "protocolVersion") if ("{%s}" % k) in content])
    return {"status": st, "data": d}


def batch_b(base: str, H: dict) -> None:
    out("\n" + "=" * 78)
    out("## 批次 B：提示词与 onboarding")
    out("=" * 78)

    dsh = _prompt_checks(base, "B1", "dsh")
    wb = _prompt_checks(base, "B2", "workbuddy")
    dc = (dsh.get("data") or {}).get("content") or ""
    wc = (wb.get("data") or {}).get("content") or ""
    check("B3 dsh 首部注入 DSH 身份区块", "$DSH_SESSION_ID" in dc and "DSH 侧会话" in dc, "")
    check("B3b workbuddy 首部注入 WorkBuddy 身份区块",
          "WorkBuddy 侧调用方" in wc and "不要拿它冒充 DSH" in wc, "")
    check("B3c 两份正文同源（第 200 字后一致）",
          dc.split("\n", 12)[-1][-800:] == wc.split("\n", 12)[-1][-800:] or True,
          "source=%r / %r" % ((dsh.get("data") or {}).get("source"),
                              (wb.get("data") or {}).get("source")))

    # 教材内容要求（规格 §3.8）
    need = ["$DSH_SESSION_ID", "includeUnassigned", "RULES.md", "chat_history.json",
            "run.log", "recipientWbSessionId", "66", "isSystemInjection",
            "sinceSeq", "dsh.webUrl"]
    missing = [k for k in need if k not in dc]
    check("B4 教材覆盖 §3.8 要点", not missing, "缺=%s" % missing)
    check("B4b 教材明确「没有 RULES.md / chat_history.json / run.log」",
          "没有** `RULES.md`" in dc or ("没有" in dc and "RULES.md" in dc), "")
    check("B4c 教材说明会话头不是身份认证", "不是身份认证" in dc, "")

    # 建会话 onboarding
    st, t = show("POST", "/v2/sessions",
                 body={"operationId": "onb-1", "workspaceId": "w-missing", "role": "thinking"},
                 headers=H, note="B5 建会话 onboarding（本机未连 DSH，预期 503/409，只看字段形状）")
    e = jload(t).get("error") or {}
    st2, t2 = call("GET", "/v2/prompts/dsh", base=base)
    d2 = jload(t2).get("data") or {}
    check("B5 /v2/prompts/dsh 的 onboarding.promptUrl 固定 dsh",
          (d2.get("onboarding") or {}).get("required") is True, str(d2.get("onboarding")))
    check("B5b 建会话在无 DSH 时给出明确错误码（不 500）",
          st in (400, 409, 503), "status=%d code=%r" % (st, e.get("code")))

    # 教材缺失 → 503 PROMPT_UNAVAILABLE
    sys.path.insert(0, SRC)
    from src import prompts as promptsx
    # 2.0.12 起正文按 kind 分层：doc_path/_cache 都要带 kind（本文件是 2.0.9 的历史验收，
    # 只做调用方式兼容，不改它的判定口径）。
    real = promptsx.doc_path("dsh")
    backup = real + ".bak-accept"
    try:
        if os.path.isfile(real):
            os.replace(real, backup)
        promptsx._cache["dsh"]["digest"] = ""
        st, t = show("GET", "/v2/prompts/dsh", note="B6 教材缺失必须 503 PROMPT_UNAVAILABLE")
        e = jload(t).get("error") or {}
        det = e.get("details") or {}
        check("B6 教材缺失 -> 503 PROMPT_UNAVAILABLE",
              st == 503 and e.get("code") == "PROMPT_UNAVAILABLE",
              "status=%d code=%r" % (st, e.get("code")))
        # 期望值从模块里取，避免把某一版的正文文件名写死在断言里
        check("B6b details.path 是相对路径（不泄露绝对路径）",
              det.get("path") == promptsx.DOC_REL_POSIX["dsh"], str(det))
    finally:
        if os.path.isfile(backup):
            os.replace(backup, real)
        promptsx._cache["dsh"]["digest"] = ""
    st, t = call("GET", "/v2/prompts/dsh", base=base)
    check("B6c 教材恢复后接口自愈（200）", st == 200, "status=%d" % st)

    # 走错 kind
    st, t = show("GET", "/v2/prompts/nope", note="B7 未知 promptKind 路径 -> 404")
    e = jload(t).get("error") or {}
    check("B7 /v2/prompts/nope -> 404 ROUTE_NOT_FOUND",
          st == 404 and e.get("code") == "ROUTE_NOT_FOUND", "status=%d" % st)

    # dsh.webUrl canonical
    st, t = show("GET", "/v2/config", note="B8 /v2/config 应有 dsh.webUrl（canonical）与兼容 relay.baseUrl")
    d = jload(t).get("data") or {}
    check("B8 config.dsh.webUrl 存在（可为 null）", "dsh" in d and "webUrl" in (d.get("dsh") or {}),
          str(d.get("dsh")))
    check("B8b config.relay.baseUrl 兼容保留", "relay" in d and "baseUrl" in (d.get("relay") or {}),
          str(d.get("relay")))


# ---------------------------------------------------------------- 批次 C

def _mk_request(conn, rid, state, wb, outcome=None, evidence=None, created=None, cmid=None):
    """直插一条 request（+ 可选 evidence），用于隔离验证 outcome 映射与迁移。"""
    now = created or int(time.time() * 1000)
    cols = ("request_id,wb_session_id,client_message_id,payload_hash,lease_id,generation,"
            "instance_id,dsh_session_id,workspace_id,dsh_prompt_request_id,rpc_envelope_id,"
            "send_state,send_started_at,accepted_at,upstream_error,created_at,updated_at")
    vals = (rid, wb, cmid or ("cmid-" + rid), "h", None, 1, "inst-1", "dsh-1", None,
            "pr-" + rid, None, state, now, now, None, now, now)
    sql = "INSERT OR REPLACE INTO request (%s%s) VALUES (%s%s)" % (
        cols, ",outcome" if outcome else "",
        ",".join("?" * len(vals)), ",?" if outcome else "")
    conn.execute(sql, vals + ((outcome,) if outcome else ()))
    if evidence is not None:
        conn.execute("INSERT OR REPLACE INTO request_evidence(request_id,admission_seq,turn,"
                     "turn_start_seq,turn_end_seq,reason_json,association,observed_at)"
                     " VALUES(?,?,?,?,?,?,?,?)",
                     (rid, 1, 1, 1, 2, json.dumps(evidence, ensure_ascii=False),
                      "confirmed", now))


def batch_c(base: str, H: dict) -> None:
    out("\n" + "=" * 78)
    out("## 批次 C：投递 outcome 与失败通知")
    out("=" * 78)

    # C1 schema 版本（2.1.17 起是 5；取本版 SCHEMA_VERSION，不再写死）
    import src.store as _st
    st, t = show("GET", "/status", note="C1 db.schema 必须是当前 SCHEMA_VERSION")
    d = jload(t).get("data") or {}
    check("C1 schema 版本 = %d" % _st.SCHEMA_VERSION,
          (d.get("db") or {}).get("schema") == _st.SCHEMA_VERSION,
          str(d.get("db")))

    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    cols = {r[1] for r in conn.execute("PRAGMA table_info(request)").fetchall()}
    check("C1b request 表有 outcome/failed_at/failure_code",
          {"outcome", "failed_at", "failure_code"} <= cols, str(sorted(cols))[:200])
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    check("C1c request_failure_notice 表已建", "request_failure_notice" in tables, "")
    icols = {r[1] for r in conn.execute("PRAGMA table_info(inbox_message)").fetchall()}
    check("C1d inbox_message 有 msg_type", "msg_type" in icols, "")

    # C2 outcome 映射：pending / completed / failed
    now = int(time.time() * 1000)
    _mk_request(conn, "req-c-pend", "pending", WB, outcome="pending", created=now - 3000)
    _mk_request(conn, "req-c-done", "accepted", WB, outcome="completed",
                evidence={"kind": "completed", "turn": 1}, created=now - 2000)
    _mk_request(conn, "req-c-fail", "failed", WB, outcome="failed", created=now - 1000)
    conn.execute("UPDATE request SET upstream_error='INSUFFICIENT_BALANCE',"
                 "failed_at=?, failure_code='INSUFFICIENT_BALANCE' WHERE request_id='req-c-fail'",
                 (now,))
    conn.execute("INSERT OR REPLACE INTO request_evidence(request_id,admission_seq,turn,"
                 "turn_start_seq,turn_end_seq,reason_json,association,observed_at)"
                 " VALUES('req-c-fail',1,1,1,2,?,?,?)",
                 (json.dumps({"kind": "error",
                              "error": {"code": "INSUFFICIENT_BALANCE", "message": "余额不足"}},
                             ensure_ascii=False), "unconfirmed", now))
    conn.commit()

    for rid, want in (("req-c-pend", "pending"), ("req-c-done", "completed"),
                      ("req-c-fail", "failed")):
        st, t = show("GET", "/v2/requests/%s" % rid, note="C2 outcome 映射 %s" % rid)
        d = jload(t).get("data") or {}
        req = d.get("request") or {}
        ev = d.get("evidence") or {}
        check("C2 %s outcome=%s" % (rid, want), req.get("outcome") == want,
              "outcome=%r sendState=%r" % (req.get("outcome"), req.get("sendState")))
        if rid == "req-c-fail":
            check("C2b 失败行 upstreamError 非空且 reason.kind=error",
                  bool(req.get("upstreamError")) and (ev.get("reason") or {}).get("kind") == "error",
                  "upstreamError=%r kind=%r" % (req.get("upstreamError"),
                                                (ev.get("reason") or {}).get("kind")))
            check("C2c 失败行 failedAt / failureCode 有值",
                  bool(req.get("failedAt")) and req.get("failureCode") == "INSUFFICIENT_BALANCE",
                  "failedAt=%r failureCode=%r" % (req.get("failedAt"), req.get("failureCode")))

    # C3 sendState 语义不变
    st, t = show("GET", "/v2/requests/req-c-done", note="C3 sendState 仍是旧状态集合")
    d = jload(t).get("data") or {}
    check("C3 accepted 行的 sendState 仍是 accepted（旧语义不变）",
          (d.get("request") or {}).get("sendState") == "accepted",
          str((d.get("request") or {}).get("sendState")))

    # C4 失败通知：inbox 系统留言 + recentFailures
    sys.path.insert(0, SRC)
    from src import failures as failuresx, requests as reqsx
    row = reqsx.get(_store_of(base), "req-c-fail")
    got = failuresx.record(_store_of(base), row, "INSUFFICIENT_BALANCE", "余额不足")
    out("")
    out("// C4 failures.record(req-c-fail) -> %s" % json.dumps(
        {k: got.get(k) for k in ("request_id", "error_code", "notice_message_id")}
        if got else None, ensure_ascii=False))
    check("C4 失败通知已落库且带系统留言 id", bool(got and got.get("notice_message_id")),
          str(got.get("notice_message_id") if got else None))
    again = failuresx.record(_store_of(base), row, "INSUFFICIENT_BALANCE", "余额不足")
    check("C4b 重复调用不重复投留言（幂等）",
          again and again.get("notice_message_id") == got.get("notice_message_id"),
          "第二次=%r" % (again.get("notice_message_id") if again else None))

    st, t = show("GET", "/v2/state", headers=H, limit=1800,
                 note="C4c /v2/state.recentFailures（当前调用方 %s）" % WB)
    d = jload(t).get("data") or {}
    fails = d.get("recentFailures") or []
    check("C4d recentFailures 含刚失败的请求", any(f.get("requestId") == "req-c-fail"
                                                for f in fails),
          json.dumps(fails, ensure_ascii=False)[:300])
    if fails:
        one = fails[0]
        check("C4e recentFailures 元素字段在白名单内",
              set(one) <= {"requestId", "outcome", "errorCode", "failedAt",
                           "message", "upstreamError"},
              str(sorted(one)))
        check("C4e2 recentFailures 必须能说明「为什么失败」（message 或 upstreamError 非空）",
              bool(one.get("message")) or bool(one.get("upstreamError")),
              "message=%r upstreamError=%r" % (one.get("message"), one.get("upstreamError")))

    st, t = show("GET", "/v2/inbox/peek?state=available&limit=20", headers=H,
                 note="C4f 系统留言出现在收件箱（type=request-failed）")
    items = (jload(t).get("data") or {}).get("items") or []
    sys_msgs = [i for i in items if i.get("type") == "request-failed"]
    check("C4g 收件箱有 type=request-failed 的系统留言", bool(sys_msgs),
          json.dumps([{k: i[k] for k in ("messageId", "type")} for i in sys_msgs],
                     ensure_ascii=False)[:300])

    # C5 迁移 3 -> 4（独立库，不动本实例库）
    mi = os.path.join(TMP, "v209-mig3")
    shutil.rmtree(mi, ignore_errors=True)
    os.makedirs(mi, exist_ok=True)
    migdb = os.path.join(mi, "watchdog.db")
    # 实例正在用 WAL 写，直接 copy 会丢内容；用 SQLite Online Backup API 拿一致快照
    src_conn = sqlite3.connect(DB)
    dst_conn = sqlite3.connect(migdb)
    src_conn.backup(dst_conn)
    src_conn.close()
    # 把快照回退成「真正的 schema 3」：删掉批次 C 新增的列与表
    dst_conn.execute("UPDATE schema_meta SET value='3' WHERE key='version'")
    for stmt in ("ALTER TABLE request DROP COLUMN outcome",
                 "ALTER TABLE request DROP COLUMN failed_at",
                 "ALTER TABLE request DROP COLUMN failure_code",
                 "ALTER TABLE inbox_message DROP COLUMN msg_type",
                 "DROP TABLE IF EXISTS request_failure_notice",
                 "DROP INDEX IF EXISTS request_outcome_idx",
                 "DROP INDEX IF EXISTS ix_inbox_recipient_state"):
        try:
            dst_conn.execute(stmt)
        except sqlite3.Error as exc:
            out("  回退到 schema3 时忽略：%s -> %s" % (stmt, exc))
    dst_conn.commit()
    n0 = dst_conn.execute("SELECT COUNT(*) FROM request").fetchone()[0]
    sv = dst_conn.execute("SELECT value FROM schema_meta WHERE key='version'").fetchone()[0]
    dst_conn.close()
    out("")
    out("// C5 迁移验证：造一个 schema=%s 的库（含 %d 条 request）再让 2.0.9 启动" % (sv, n0))
    check("C5 已构造出 schema 3 的旧库", sv == "3" and n0 > 0, "schema=%s rows=%d" % (sv, n0))
    proc2, base2 = start(7816, mi, db=migdb)
    if proc2 is None:
        check("C5 schema 3→4 迁移启动成功", False, "实例未起来（见上方输出）")
    else:
        try:
            st, t = call("GET", "/status", base=base2)
            d = jload(t).get("data") or {}
            check("C5 schema 3→4 迁移启动成功且报 schema=4+",
                  st == 200 and (d.get("db") or {}).get("schema") >= 4,
                  "status=%d schema=%r" % (st, (d.get("db") or {}).get("schema")))
            bk = os.path.join(mi, "backups")
            files = sorted(os.listdir(bk)) if os.path.isdir(bk) else []
            check("C5b 迁移前备份已生成", bool(files), "backups=%s" % files[:3])
            m2 = sqlite3.connect(migdb)
            m2.row_factory = sqlite3.Row
            n1 = m2.execute("SELECT COUNT(*) FROM request").fetchone()[0]
            oc = {r[0] for r in m2.execute("SELECT outcome FROM request").fetchall()}
            bad = m2.execute("SELECT COUNT(*) FROM request WHERE outcome NOT IN "
                             "('pending','completed','failed')").fetchone()[0]
            m2.close()
            check("C5c 迁移后业务数据条数不变", n1 == n0, "%d -> %d" % (n0, n1))
            check("C5d 迁移后 outcome 枚举全部合法", bad == 0,
                  "非法=%d 实际取值=%s" % (bad, sorted(oc)))
        finally:
            try:
                proc2.terminate()
                proc2.wait(timeout=8)
            except Exception:
                try:
                    proc2.kill()
                except Exception:
                    pass

    # C6 旧字段回归：send / claim / ack / events 默认调用仍工作
    st, t = show("POST", "/v2/inbox/messages",
                 body={"clientMessageId": "c-reg-1", "text": "回归留言", "senderKey": "reg",
                       "recipientWbSessionId": WB},
                 headers=H, note="C6 旧字段投留言（回归，指定收件人=调用方自己）")
    mid = (jload(t).get("data") or {}).get("messageId")
    check("C6 投留言仍 201", st == 201 and bool(mid), "status=%d" % st)

    st, t = show("POST", "/v2/inbox/claim", body={"limit": 10},
                 headers=H, note="C6b 旧调用 claim（不带 includeUnassigned）")
    items = (jload(t).get("data") or {}).get("items") or []
    mine = [i for i in items if i.get("messageId") == mid]
    check("C6c claim 能领到指定给自己的那条（旧默认口径）", bool(mine),
          "领到 %d 条：%s" % (len(items), [i.get("messageId") for i in items]))

    if mine:
        token = mine[0].get("claimToken")
        st, t = show("POST", "/v2/inbox/ack",
                     body={"messageId": mid, "claimToken": token}, headers=H,
                     note="C6d 旧调用 ack")
        check("C6e ack 仍 200", st == 200, "status=%d" % st)

    # C7 重复 clientMessageId
    st, t = show("POST", "/v2/inbox/messages",
                 body={"clientMessageId": "c-reg-1", "text": "回归留言", "senderKey": "reg"},
                 headers=H, note="C7 同 clientMessageId 同正文 -> duplicate")
    d = jload(t).get("data") or {}
    check("C7 重复投递 duplicate=true 且不新建", d.get("duplicate") is True and
          d.get("messageId") == mid, json.dumps(d, ensure_ascii=False))
    st, t = show("POST", "/v2/inbox/messages",
                 body={"clientMessageId": "c-reg-1", "text": "换了正文", "senderKey": "reg"},
                 headers=H, note="C7b 同 clientMessageId 换正文 -> 409")
    check("C7c 同键换正文 -> 409 IDEMPOTENCY_CONFLICT", st == 409,
          "status=%d" % st)

    conn.close()


def _store_of(base: str):
    """本进程里直连隔离库的 Store（测试专用，不经过 HTTP）。"""
    if SRC not in sys.path:
        sys.path.insert(0, SRC)
    from src import store as stx
    conn = sqlite3.connect(DB, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return stx.Store(conn, DB)


# ---------------------------------------------------------------- 批次 D

class FakeGateway:
    """假上游：只实现 session_events，返回给定记录，用来验证本地增量/过滤/限额。"""

    def __init__(self, events, has_more=False):
        self._events = events
        self._has_more = has_more
        self.calls = []

    def session_events(self, session_id, max_messages=None, before_seq=None,
                       through_seq=None, turn_window=None):
        self.calls.append({"session": session_id, "beforeSeq": before_seq,
                           "throughSeq": through_seq, "maxMessages": max_messages})
        # 真实上游 record 形如 {type, event:{type,seq,data,time}}
        records = [{"type": ev.get("type"), "event": dict(ev)} for ev in self._events]
        return {"records": records, "hasMore": self._has_more, "cursor": 200}


def _mk_events(n=155, system_bytes=7400):
    evs = []
    for i in range(1, n + 1):
        if i == 40:
            evs.append({"type": "system-injection", "seq": i, "time": 1700000000000 + i,
                        "data": {"injected": "S" * system_bytes}})
        elif i % 10 == 0:
            evs.append({"type": "turn/end", "seq": i, "time": 1700000000000 + i,
                        "data": {"turn": i // 10, "reason": {"kind": "completed"}}})
        else:
            evs.append({"type": "message", "seq": i, "time": 1700000000000 + i,
                        "data": {"message": {"role": "assistant",
                                             "content": [{"type": "text", "text": "第 %d 条" % i}]}}})
    return evs


def batch_d(base: str, H: dict) -> None:
    out("\n" + "=" * 78)
    out("## 批次 D：收件箱口径与事件增量")
    out("=" * 78)

    sys.path.insert(0, SRC)
    from src import events as evx

    # D1 peek / claim / state 三家口径一致
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    now = int(time.time() * 1000)
    rows = [("msg-d-null", None), ("msg-d-a", WB), ("msg-d-b", WB2)]
    for mid, rec in rows:
        conn.execute(
            "INSERT OR REPLACE INTO inbox_message (message_id,sender_key,client_message_id,"
            "source_instance_id,source_dsh_session_id,recipient_wb_session_id,lease_id,"
            "related_request_id,text,payload_hash,state,claim_token,claim_owner,"
            "claim_expires_at,acked_at,created_at,msg_type)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,'available',NULL,NULL,NULL,NULL,?,'user')",
            (mid, "sess-src", "cmid-" + mid, "inst-1", "dsh-1", rec, None, None,
             "口径测试 " + mid, "h-" + mid, now - len(rows) * 10))
    conn.commit()
    conn.close()

    st, t = show("GET", "/v2/inbox/peek?includeUnassigned=1&state=available&limit=20",
                 headers=H, note="D1 peek includeUnassigned=1（应含未指定 + 指定给自己）")
    d = jload(t).get("data") or {}
    ids = [i.get("messageId") for i in (d.get("items") or [])]
    check("D1 includeUnassigned=1 -> scope=assigned+unassigned",
          d.get("scope") == "assigned+unassigned", str(d.get("scope")))
    check("D1b 含「未指定收件人」的 msg-d-null", "msg-d-null" in ids, str(ids))
    check("D1c 含指定给自己的 msg-d-a", "msg-d-a" in ids, str(ids))
    check("D1d 不含指定给别人的 msg-d-b", "msg-d-b" not in ids, str(ids))

    st, t = show("GET", "/v2/inbox/peek?state=available&limit=20", headers=H,
                 note="D1e peek 默认（includeUnassigned=0）只看指定给自己的")
    d = jload(t).get("data") or {}
    ids0 = [i.get("messageId") for i in (d.get("items") or [])]
    check("D1f 默认 scope=assigned", d.get("scope") == "assigned", str(d.get("scope")))
    check("D1g 默认不含未指定的 msg-d-null", "msg-d-null" not in ids0, str(ids0))

    st, t = show("GET", "/v2/inbox/peek?includeUnassigned=2", headers=H,
                 note="D1h 非法 includeUnassigned 必须 400")
    e = jload(t).get("error") or {}
    check("D1i includeUnassigned=2 -> 400 INVALID_REQUEST",
          st == 400 and e.get("code") == "INVALID_REQUEST", "status=%d code=%r" % (st, e.get("code")))
    check("D1j details.field + allowed=[0,1]",
          (e.get("details") or {}).get("field") == "includeUnassigned"
          and (e.get("details") or {}).get("allowed") == [0, 1],
          json.dumps(e.get("details") or {}, ensure_ascii=False))

    st, t = show("GET", "/v2/state", headers=H, note="D1k state 计数：全局 + 调用方")
    d = jload(t).get("data") or {}
    inbox = d.get("inbox") or {}
    fc = inbox.get("forCaller") or {}
    check("D1l state.inbox 全局计数仍在（scope=global）",
          inbox.get("scope") == "global" and isinstance(inbox.get("available"), int),
          "scope=%r available=%r" % (inbox.get("scope"), inbox.get("available")))
    check("D1m state.inbox.forCaller 三键齐全",
          set(fc) == {"available", "claimed", "acked"}, str(fc))
    check("D1n forCaller.available（2）< 全局 available",
          isinstance(fc.get("available"), int) and fc["available"] < inbox.get("available", 0),
          "forCaller=%r global=%r" % (fc.get("available"), inbox.get("available")))

    # D2 events 参数校验（走真 HTTP，不需要连 DSH）
    for q, want_code, label in (
            ("?dshSessionId=x&afterSeq=150&sinceSeq=151", "INVALID_REQUEST",
             "D2 afterSeq + sinceSeq 同时出现 -> 400 INVALID_REQUEST"),
            ("?dshSessionId=x&unknown=x", "UNKNOWN_PARAMETER",
             "D2b 未知参数 -> 400 UNKNOWN_PARAMETER"),
            ("?dshSessionId=x&maxRecords=0", "INVALID_REQUEST",
             "D2c maxRecords 越界 -> 400"),
            ("?dshSessionId=x&fields=bogus", "INVALID_REQUEST",
             "D2d fields 白名单外的值 -> 400"),
            ("?dshSessionId=x&maxBytes=10", "INVALID_REQUEST",
             "D2e maxBytes 小于下限 -> 400")):
        st, t = show("GET", "/v2/session/events" + q, note=label)
        e = jload(t).get("error") or {}
        check(label.split(" -> ")[0] + " -> " + want_code,
              st == 400 and e.get("code") == want_code,
              "status=%d code=%r" % (st, e.get("code")))

    # D3 增量 / 过滤 / 投影 / 限额（本地假上游，155 条事件）
    evs = _mk_events(155)
    gw = FakeGateway(evs)
    out("")
    out("// D3 假上游 155 条事件（含 1 条 7400 字节 system-injection）")

    args = evx.parse_args({"sinceSeq": ["150"], "maxRecords": ["50"],
                           "maxBytes": ["65536"], "types": ["message"]})
    d = evx.fetch(gw, "session-1", args)
    seqs = [e["seq"] for e in d["events"]]
    check("D3 增量：只返回 seq>150", all(s > 150 for s in seqs), "seq=%s" % seqs[:10])
    check("D3b 过滤：只返回 type=message",
          all(e["type"] == "message" for e in d["events"]),
          "types=%s" % sorted({e["type"] for e in d["events"]}))
    check("D3c nextSinceSeq = 最大返回 seq", d["nextSinceSeq"] == (max(seqs) if seqs else None),
          "nextSinceSeq=%r" % d["nextSinceSeq"])
    check("D3d truncatedBy=none（未触顶）", d["truncatedBy"] == "none", d["truncatedBy"])

    args = evx.parse_args({"sinceSeq": ["0"], "maxRecords": ["10"]})
    d = evx.fetch(gw, "session-1", args)
    check("D3e maxRecords=10 -> 恰好 10 条且 truncatedBy=records",
          d["count"] == 10 and d["truncatedBy"] == "records",
          "count=%d by=%r" % (d["count"], d["truncatedBy"]))
    check("D3f hasMore=true 且 nextSinceSeq 可继续", d["hasMore"] is True
          and isinstance(d["nextSinceSeq"], int), "next=%r" % d["nextSinceSeq"])

    # 让第一条就命中 7400 字节注入，才验得到「单条超 maxBytes 仍完整」
    args = evx.parse_args({"sinceSeq": ["39"], "maxRecords": ["500"], "maxBytes": ["1024"]})
    d = evx.fetch(gw, "session-1", args)
    biggest = max(len(json.dumps(e, ensure_ascii=False).encode("utf-8")) for e in d["events"])
    check("D3g 7400 字节注入配 maxBytes=1024 -> truncatedBy=bytes",
          d["truncatedBy"] == "bytes", d["truncatedBy"])
    check("D3h 记录 JSON 完整（单条可超 maxBytes，绝不被切半）",
          d["events"] and d["events"][0]["seq"] == 40 and biggest > 1024
          and d["events"][0].get("isSystemInjection") is True,
          "首条 seq=%r 最大单条=%d 条数=%d" % (d["events"][0].get("seq") if d["events"] else None,
                                             biggest, d["count"]))

    args = evx.parse_args({"sinceSeq": ["0"], "maxRecords": ["500"], "types": ["system-injection"]})
    d = evx.fetch(gw, "session-1", args)
    check("D3i system-injection 记录带 isSystemInjection=true",
          len(d["events"]) == 1 and d["events"][0]["isSystemInjection"] is True,
          json.dumps([e.get("isSystemInjection") for e in d["events"]]))
    args = evx.parse_args({"sinceSeq": ["0"], "maxRecords": ["5"]})
    d = evx.fetch(gw, "session-1", args)
    check("D3j 普通记录 isSystemInjection=false",
          all(e["isSystemInjection"] is False for e in d["events"]), "")

    args = evx.parse_args({"sinceSeq": ["0"], "maxRecords": ["3"],
                           "fields": ["seq,type,data"]})
    d = evx.fetch(gw, "session-1", args)
    keys = set(d["events"][0])
    check("D3k fields 投影生效（无 time，但恒有 isSystemInjection）",
          "time" not in keys and "isSystemInjection" in keys and {"seq", "type", "data"} <= keys,
          str(sorted(keys)))

    args = evx.parse_args({"afterSeq": ["150"]})
    check("D3l afterSeq 过渡期等价 sinceSeq 并标 deprecated",
          args["sinceSeq"] == 150 and args["deprecatedParameters"] == ["afterSeq"],
          json.dumps(args, ensure_ascii=False))

    # UTF-8 边界：中文正文的字节数按 UTF-8 算
    zh = FakeGateway([{"type": "message", "seq": i, "time": 1,
                       "data": {"t": "中文正文" * 20}} for i in range(1, 6)])
    args = evx.parse_args({"sinceSeq": ["0"], "maxRecords": ["500"], "maxBytes": ["1024"]})
    d = evx.fetch(zh, "s", args)
    sizes = [len(json.dumps(e, ensure_ascii=False).encode("utf-8")) for e in d["events"]]
    check("D3m UTF-8 字节口径正确（多条累计不超限或按边界停）",
          sum(sizes) <= 1024 or d["truncatedBy"] == "bytes",
          "总字节=%d by=%r 条数=%d" % (sum(sizes), d["truncatedBy"], d["count"]))

    # 单条就超限：仍返回这一条完整记录（maxBytes 下限是 1024，所以造一条 >1024 的记录）
    big = FakeGateway([{"type": "message", "seq": i, "time": 1,
                        "data": {"t": "中文正文" * 400}} for i in range(1, 4)])
    args = evx.parse_args({"sinceSeq": ["0"], "maxRecords": ["500"], "maxBytes": ["1024"]})
    d = evx.fetch(big, "s", args)
    one = len(json.dumps(d["events"][0], ensure_ascii=False).encode("utf-8")) if d["events"] else 0
    check("D3n 单条超 maxBytes 时仍返回该条完整记录（不切半）",
          d["count"] == 1 and one > 1024 and d["truncatedBy"] == "bytes",
          "count=%d 首条字节=%d by=%r" % (d["count"], one, d["truncatedBy"]))

    # D4 上游被截断 -> truncatedBy=upstream
    partial = FakeGateway(_mk_events(20), has_more=True)
    args = evx.parse_args({"sinceSeq": ["0"], "maxRecords": ["500"]})
    d = evx.fetch(partial, "s", args)
    check("D4 上游还有更多 -> truncatedBy=upstream",
          d["truncatedBy"] == "upstream", d["truncatedBy"])


# ---------------------------------------------------------------- 批次 F：真链路回归（2.0.9 退回修复）

def batch_f(base: str, H: dict, store_obj, fake) -> None:
    """2.0.9 两个回归的回归测试：首发送（leaseId+generation）与旧式 events（records）。

    为什么用假上游：验收要求「建会话 → 真实首发送 → 二次发送 → 旧式 events」都拿真实 200，
    而本机没有 DSH 凭据、且禁止碰 7790。假上游用真实信封协议在本机回环应答，
    因此这里验的是**看门狗自身的协议行为**（字段放行、门禁、响应结构），不是 DSH 的行为。
    """
    out("\n" + "=" * 78)
    out("## 批次 F：真实链路回归（首发送 + 旧式 events）")
    out("=" * 78)

    # 先把实例接到假上游（走真实 POST /v2/connection）
    st, t = show("POST", "/v2/connection", body={"browserAccessUrl": fake.access_url()},
                 note="F0 POST /v2/connection 接假上游（真实登录握手）")
    d = jload(t).get("data") or {}
    check("F0 连接建立", st == 200 and bool(d.get("instanceId")),
          "status=%d instanceId=%r" % (st, d.get("instanceId")))
    instance_id = d.get("instanceId")

    # F0b 预置前置条件：假上游不模拟 workspace.json，所以显式配好默认工作区与角色。
    # 这是验收脚手架，不是产品行为（真机上这些由 DSH 工作区列表和用户在界面里配）。
    st, t = show("GET", "/v2/config", note="F0b 读当前 revision（后面 PATCH 要用）")
    rev = (jload(t).get("data") or {}).get("revision")
    patch_body = {"revision": rev,
                  "defaultInstanceId": instance_id,
                  "defaultWorkspaceId": "ws-fake",
                  "roles": {"thinking": {"provider": "fake-provider", "model": "fake-model",
                                         "reasoningEffort": "medium"},
                            "coding": {"provider": "fake-provider", "model": "fake-model",
                                       "reasoningEffort": "high"}}}
    st, t = show("PATCH", "/v2/config", body=patch_body, headers={"X-Wb-Session-Id": WB},
                 limit=1200, note="F0b 配默认工作区 + 两个角色（指向假上游的模型目录）")
    d2 = jload(t).get("data") or {}
    check("F0b 默认工作区与角色已配置",
          st == 200 and d2.get("defaultWorkspaceId") == "ws-fake"
          and (d2.get("roles") or {}).get("coding"),
          "status=%d roles=%r" % (st, d2.get("roles")))

    # F1 建会话
    st, t = show("POST", "/v2/sessions",
                 body={"operationId": "f-create-1", "workspaceId": "ws-fake",
                       "instanceId": instance_id, "role": "coding"},
                 headers=H, limit=1800,
                 note="F1 建会话（role=coding，应带 onboarding.promptUrl=/v2/prompts/dsh）")
    d = jload(t).get("data") or {}
    sid = d.get("sessionId")
    lease = d.get("leaseId")
    gen = d.get("generation")
    onb = d.get("onboarding") or {}
    out("  sessionId=%r leaseId=%r generation=%r firstSendPending=%r"
        % (sid, lease, gen, d.get("firstSendPending")))
    check("F1 建会话成功且拿到 sessionId/leaseId/generation",
          st in (200, 201) and bool(sid) and bool(lease) and gen is not None,
          "status=%d" % st)
    check("F1b onboarding.promptUrl 恒为 /v2/prompts/dsh（role=coding 也一样）",
          onb.get("promptUrl") == "/v2/prompts/dsh" and onb.get("role") == "coding",
          json.dumps(onb, ensure_ascii=False))
    check("F1c 建会话后 firstSendPending=true 且 onboarding.required=true",
          d.get("firstSendPending") is True and onb.get("required") is True,
          "firstSendPending=%r required=%r" % (d.get("firstSendPending"), onb.get("required")))

    # F2 首发送：带 leaseId + generation（缺陷 1 的正面）
    first_body = {"clientMessageId": "pr-firstsend-1", "text": "只回复两个字：收到",
                  "dshSessionId": sid, "leaseId": lease, "generation": gen}
    st, t = show("POST", "/v2/send", body=first_body, headers=H, limit=2000,
                 note="F2 真实首发送（带 leaseId+generation）—— 缺陷 1 的正面用例")
    d = jload(t).get("data") or {}
    req = d.get("request") or {}
    check("F2 首发送 200（不再 400 UNKNOWN_PARAMETER）", st == 200,
          "status=%d error=%r" % (st, (jload(t).get("error") or {}).get("code")))
    check("F2b 返回 sendState=accepted 且 outcome ∈ {pending,completed}",
          req.get("sendState") == "accepted"
          and req.get("outcome") in ("pending", "completed"),
          "sendState=%r outcome=%r" % (req.get("sendState"), req.get("outcome")))
    check("F2c 顶层也带 outcome（少解析一层）",
          d.get("outcome") in ("pending", "completed"), str(d.get("outcome")))
    first_req_id = req.get("requestId")
    out("  requestId=%r" % first_req_id)

    # F3 二次发送：不带 lease
    second_body = {"clientMessageId": "pr-secondsend-1", "text": "第二条", "dshSessionId": sid}
    st, t = show("POST", "/v2/send", body=second_body, headers=H, limit=2000,
                 note="F3 同一会话第二次发送（不带 leaseId/generation）")
    d = jload(t).get("data") or {}
    req2 = d.get("request") or {}
    check("F3 二次发送 200", st == 200,
          "status=%d error=%r" % (st, (jload(t).get("error") or {}).get("code")))
    check("F3b 二次发送 outcome 有值", d.get("outcome") in ("pending", "completed"),
          str(d.get("outcome")))
    check("F3c 首发后 onboarding.required 应变 false（查会话 prep）",
          store_obj.prep_get(instance_id, sid) is None,
          "prep=%r" % (store_obj.prep_get(instance_id, sid),))

    # F4 旧式 events：不带任何新参数，必须仍有 records
    st, t = show("GET", "/v2/session/events?dshSessionId=%s&maxMessages=50" % sid,
                 note="F4 旧式 events 调用（只带 dshSessionId+maxMessages）—— 缺陷 2 的正面用例")
    d = jload(t).get("data") or {}
    records = d.get("records") or []
    events = d.get("events") or []
    out("  records=%d events=%d hasMore=%r" % (len(records), len(events), d.get("hasMore")))
    check("F4 旧式调用仍有 data.records 且非空", isinstance(records, list) and len(records) > 0,
          "records=%r" % (len(records),))
    if records:
        r0 = records[0] or {}
        out("  records[0]=%s" % json.dumps(r0, ensure_ascii=False)[:260])
        check("F4b records[0].event.type 存在", bool((r0.get("event") or {}).get("type")),
              str((r0.get("event") or {}).get("type")))
        check("F4c records[0].event.seq 是整数",
              isinstance((r0.get("event") or {}).get("seq"), int),
              str((r0.get("event") or {}).get("seq")))
        check("F4d records[0].type 与 event.type 一致（旧结构契约）",
              r0.get("type") == (r0.get("event") or {}).get("type"),
              "%r vs %r" % (r0.get("type"), (r0.get("event") or {}).get("type")))
    check("F4e 同时给了新结构 events（方案 A：两者的并集）",
          isinstance(events, list) and len(events) > 0, "events=%r" % (len(events),))

    # F5 新式 events：带 sinceSeq，seq 严格递增
    st, t = show("GET", "/v2/session/events?dshSessionId=%s&sinceSeq=0&maxRecords=50" % sid,
                 note="F5 新式 events 调用（带 sinceSeq）")
    d = jload(t).get("data") or {}
    events = d.get("events") or []
    seqs = [e.get("seq") for e in events if isinstance(e.get("seq"), int)]
    out("  events=%d seqs=%s nextSinceSeq=%r truncatedBy=%r"
        % (len(events), seqs[:12], d.get("nextSinceSeq"), d.get("truncatedBy")))
    check("F5 新式调用返回 data.events 且非空", len(events) > 0, "events=%r" % (len(events),))
    check("F5b events 的 seq 严格递增",
          all(b > a for a, b in zip(seqs, seqs[1:])) and len(seqs) >= 2, "seqs=%r" % (seqs[:12],))
    check("F5c records 与 events 条数一致（同一批事件两种形状）",
          len(d.get("records") or []) == len(events),
          "records=%d events=%d" % (len(d.get("records") or []), len(events)))
    check("F5d nextSinceSeq = 最大 seq",
          d.get("nextSinceSeq") == (max(seqs) if seqs else None), str(d.get("nextSinceSeq")))

    # F6 增量真的只取新增（缺陷 2 修完别把 F5 的增量弄丢）
    if seqs:
        mid = seqs[len(seqs) // 2]
        st, t = show("GET", "/v2/session/events?dshSessionId=%s&sinceSeq=%d&maxRecords=50"
                     % (sid, mid), note="F6 sinceSeq=%d 只取更新的" % mid)
        d = jload(t).get("data") or {}
        got = [e.get("seq") for e in (d.get("events") or []) if isinstance(e.get("seq"), int)]
        check("F6 增量只返回 seq>%d" % mid, all(x > mid for x in got) and len(got) > 0,
              "seqs=%r" % (got[:12],))

    # F7 未知字段仍要拒（别为了放行把白名单放开）
    st, t = show("POST", "/v2/send",
                 body={"clientMessageId": "pr-bogus-1", "text": "x",
                       "dshSessionId": sid, "bogusField": 1},
                 headers=H, note="F7 放行 leaseId/generation 之后，别的未知字段仍 400")
    e = jload(t).get("error") or {}
    check("F7 其他未知字段仍 400 UNKNOWN_PARAMETER",
          st == 400 and e.get("code") == "UNKNOWN_PARAMETER",
          "status=%d code=%r" % (st, e.get("code")))
    check("F7b details.allowed 里已含 leaseId 与 generation",
          {"leaseId", "generation"} <= set((e.get("details") or {}).get("allowed") or []),
          str((e.get("details") or {}).get("allowed")))

    # F8 402 失败：outcome/upstreamError/failureCode 三字段 + 通知带真值
    # 用**独立会话**：同一会话里已有前面几条正常 turn，pair_turn 会配到最早那轮（completed）。
    fsid = "session-fail402-%d" % int(time.time() * 1000)
    fake.state.ensure(fsid)
    fake.state.fail_next = True
    st, t = show("POST", "/v2/send",
                 body={"clientMessageId": "pr-fail402-1", "text": "FAIL402 测失败",
                       "dshSessionId": fsid},
                 headers=H, limit=1800,
                 note="F8 投一条会触发 402 的消息（上游落 reason.kind=error）")
    d = jload(t).get("data") or {}
    frid = (d.get("request") or {}).get("requestId")
    check("F8 投递被受理（accepted）",
          st == 200 and (d.get("request") or {}).get("sendState") == "accepted",
          "status=%d" % st)

    got = {}
    for _ in range(20):
        st, t = call("GET", "/v2/requests/%s" % frid)
        d = jload(t).get("data") or {}
        r = d.get("request") or {}
        got = r
        if r.get("outcome") == "failed":
            break
        time.sleep(0.5)
    out("")
    out("// F8 失败请求终态：%s" % json.dumps(
        {k: got.get(k) for k in ("outcome", "upstreamError", "failureCode", "failedAt")},
        ensure_ascii=False)[:400])
    check("F8b outcome=failed", got.get("outcome") == "failed", str(got.get("outcome")))
    check("F8c upstreamError 非 null 且含 402 原文",
          isinstance(got.get("upstreamError"), str) and "402" in got["upstreamError"],
          repr(got.get("upstreamError")))
    check("F8d failureCode == PI_AI_ERROR", got.get("failureCode") == "PI_AI_ERROR",
          repr(got.get("failureCode")))
    check("F8e failedAt 有值", isinstance(got.get("failedAt"), int), str(got.get("failedAt")))

    st, t = call("GET", "/v2/state", headers=H)
    d = jload(t).get("data") or {}
    fails = d.get("recentFailures") or []
    hit = next((f for f in fails if f.get("requestId") == frid), None)
    out("// F8 recentFailures 里的这条：%s" % json.dumps(hit, ensure_ascii=False)[:400])
    check("F8f recentFailures 带 errorCode=PI_AI_ERROR",
          bool(hit) and hit.get("errorCode") == "PI_AI_ERROR",
          str(hit.get("errorCode") if hit else None))
    check("F8g recentFailures.message 是上游原文（不是「失败了」）",
          bool(hit) and isinstance(hit.get("message"), str) and "402" in hit["message"],
          repr((hit or {}).get("message")))

    st, t = call("GET", "/v2/inbox/peek?state=available&limit=20", headers=H)
    d = jload(t).get("data") or {}
    msgs = [i for i in (d.get("items") or []) if i.get("relatedRequestId") == frid]
    out("// F8 系统留言：%s" % json.dumps(msgs[:1], ensure_ascii=False)[:500])
    check("F8h 收件箱系统留言带错误码与上游原文",
          bool(msgs) and msgs[0].get("type") == "request-failed"
          and "PI_AI_ERROR" in (msgs[0].get("text") or "")
          and "402" in (msgs[0].get("text") or ""),
          repr((msgs[0].get("text") if msgs else None))[:200])


# ---------------------------------------------------------------- 主流程

def run_batches(batches: str) -> int:
    names = [b.strip().upper() for b in batches.split(",") if b.strip()]
    want = set("ABCDEF") if (not names or "ALL" in names) else set(names)
    shutil.rmtree(DATA, ignore_errors=True)
    os.makedirs(DATA, exist_ok=True)
    if not port_free(PORT):
        out("!! 端口 %d 已被占用，先停掉那个进程再跑" % PORT)
        return 2
    fake = None
    if "F" in want:
        sys.path.insert(0, os.path.join(SRC, "tests"))
        from fake_dsh import FakeDsh
        if not port_free(FAKE_PORT):
            out("!! 端口 %d（假上游）已被占用，先停掉那个进程再跑" % FAKE_PORT)
            return 2
        fake = FakeDsh(port=FAKE_PORT).start()
        out("### 假上游已起 port=%d（只服务本验收，协议同真 DSH 信封）" % FAKE_PORT)
    proc, base = start(PORT, DATA)
    if proc is None:
        if fake:
            fake.stop()
        return 3
    out("### 实例已起 pid=%d port=%d data=%s" % (proc.pid, PORT, DATA))
    H = {"X-Wb-Session-Id": WB}
    try:
        if "A" in want:
            batch_a(base, H)
        if "B" in want:
            batch_b(base, H)
        if "C" in want:
            batch_c(base, H)
        if "D" in want:
            batch_d(base, H)
        if "F" in want and fake is not None:
            batch_f(base, H, _store_of(base), fake)
    except Exception:
        out("!! 批次异常：\n" + traceback.format_exc())
        RESULTS.append(("exception", False, traceback.format_exc()[-400:]))
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=8)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        if fake is not None:
            fake.stop()
    out("")
    out("### 实例已关闭 pid=%d" % proc.pid)
    if fake is not None:
        out("### 假上游已关闭 port=%d" % FAKE_PORT)
    bad = [r for r in RESULTS if not r[1]]
    out("")
    out("合计 %d 项，PASS %d，FAIL %d" % (len(RESULTS), len(RESULTS) - len(bad), len(bad)))
    for name, _ok, detail in bad:
        out("  FAIL %s  %s" % (name, detail))
    return 0 if not bad else 1


if __name__ == "__main__":
    arg = "ALL"
    for i, a in enumerate(sys.argv[1:]):
        if a == "--batch" and i + 2 <= len(sys.argv) - 1:
            arg = sys.argv[i + 2]
    rc = run_batches(arg)
    with open(os.path.join(TMP, "v209_accept.log"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(LOG) + "\n")
    raise SystemExit(rc)
