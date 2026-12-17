# -*- coding: utf-8 -*-
"""假 DSH 上游：只实现看门狗用到的 5 个 RPC，让 send / events 能走真实 HTTP 全链路验收。

为什么需要它：交付验收要求在「建会话 → 带 leaseId+generation 的首发送 → 二次发送 →
旧式 events」上拿到真实 200 与真实响应原文。本机没有 DSH 凭据，又禁止碰 7790，
所以起一个只在本机回环、只服务验收脚本的假上游，用真实 `/api/{method}` 信封协议应答。

**它不冒充真 DSH**：所有验收结论都会在实测文档里标明「假上游」，不是「真 DSH 已验证」。

用法（由 tests/v209_accept.py 内部起停，不对外暴露）：
    srv = FakeDsh(port=7834, cookie="fake-cookie")
    srv.start(); ... ; srv.stop()
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

COOKIE = "dsh-auth-fakefortest"


class _State:
    """假上游的内存状态：会话、事件序列、收到的 prompt。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.sessions = {}          # sid -> {"cursor": int, "title": str}
        self.events = {}            # sid -> [record dict]
        self.accepted = []          # 收到的 session/prompt 请求
        self.calls = []             # 所有方法名，便于断言
        self.event_calls = []       # session/events 的 beforeSeq 调用记录（长历史恢复断言）
        self.fail_next = False      # 下一次 prompt 落一条 reason.kind=error（模拟 402 余额不足）
        self.hold_prompts = False   # True 时只受理 prompt，不自动写事件（恢复链在途测试）
        self.delay_sec = 0.0        # >0 时 session/state、session/events 延迟返回（观测时限测试）
        self.page_limit = 0         # >0 时 session/events 每页最多返回这么多条（长历史恢复测试）
        # 2.1.23 #14：故障注入（默认全 0 = 旧行为完全不变）
        self.events_fail_times = 0            # 前 N 次 events 调用抛错
        self.events_empty_anomaly_times = 0   # 前 N 次返回 hasMore=true 但空页
        self.events_drop_seq_times = 0        # 前 N 次把**整页**记录的 seq 抹掉
        # 2.1.23 D-1：前 N 次把**页内一条**记录的 seq 抹掉（混合页：既有正常事件又有一条缺 seq）
        self.page_missing_seq_times = 0
        self.missing_seq_victim = {}          # sid -> 被抹掉 seq 的那条事件（供「修复」用）
        # 2.1.23 D-B2：模拟上游**裁剪历史**——只保留 seq > trim_keep_after 的事件
        # （cursor 不变，所以上层仍以为有那么多历史）。0/None = 不裁剪。
        self.trim_keep_after = None
        # 2.1.23 D-B4/D-B5：模拟「上游会话被截断」——只保留 seq <= truncate_to 的事件，
        # 并把 session cursor **同步降到 truncate_to**（与真实上游截断会话一致：cursor 会掉）。
        self.truncate_to = None
        self.cursor = 0
        # 2.1.24 需求 2：session/rename 故障注入（默认 0 = 完全旧行为）
        #   rename_fail_times: 前 N 次 rename 抛上游错误（模拟拒绝改名）
        #   rename_delay_sec : rename 每次延迟多少秒（模拟超时；上层 2 秒上限）
        #   rename_echo_wrong: True 时回执里的 title 与请求不一致（模拟回执不符）
        self.rename_fail_times = 0
        self.rename_delay_sec = 0.0
        self.rename_echo_wrong = False

    def truncate(self, sid: str, keep_to: int) -> None:
        """2.1.23 D-B4/D-B5：把会话截断到 seq <= keep_to，并把 cursor 同步降下来。

        真实上游裁剪/替换会话时就是这样：事件变少，且 session/state 的 cursor 掉到新末 seq。
        不把 cursor 一起降的话，就成了「裁剪但 cursor 不变」（那是 trim_keep_after 的语义）。
        """
        self.events[sid] = [r for r in (self.events.get(sid) or [])
                            if r["event"]["seq"] <= keep_to]
        self.sessions.setdefault(sid, {"cursor": 0, "title": "假会话"})
        self.sessions[sid]["cursor"] = keep_to

    def ensure(self, sid: str) -> dict:
        if sid not in self.sessions:
            self.sessions[sid] = {"cursor": 0, "title": "假会话"}
            self.events[sid] = []
        return self.sessions[sid]

    def add_record(self, sid: str, rtype: str, data: dict) -> dict:
        self.cursor += 1
        rec = {"type": rtype,
               "event": {"type": rtype, "seq": self.cursor, "time": int(time.time() * 1000),
                         "data": data}}
        self.events.setdefault(sid, []).append(rec)
        self.sessions.setdefault(sid, {"cursor": self.cursor, "title": "假会话"})
        self.sessions[sid]["cursor"] = self.cursor
        return rec


class FakeDsh:
    def __init__(self, port: int = 7834, token: str = "faketoken"):
        self.port = int(port)
        self.token = token
        self.state = _State()
        self.httpd = None
        self.thread = None

    # ---------- 生命周期 ----------

    def start(self):
        st = self.state
        port = self.port

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                return

            def _json(self, status, payload, extra_headers=None):
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    for k, v in (extra_headers or {}).items():
                        self.send_header(k, v)
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    # 客户端已超时断开（恢复链预算测试会主动掐断慢请求）
                    return

            def do_GET(self):
                path = urlparse(self.path).path
                # 「浏览器访问」链接：带 token 才发 cookie（模拟 DSH 登录）
                if path in ("/", "/login", "/index.html"):
                    if ("token=%s" % FakeDsh_token) in self.path:
                        return self._json(200, {"ok": True},
                                          {"Set-Cookie": "%s=x; Path=/; HttpOnly" % COOKIE})
                    return self._json(401, {"ok": False, "error": "no token"})
                if path == "/api/session/state":
                    return self._json(200, {"ok": True})
                return self._json(404, {"ok": False, "error": "no route"})

            def do_POST(self):
                path = urlparse(self.path).path
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    envelope = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    return self._json(400, {"ok": False, "error": "bad json"})
                method = envelope.get("method") or ""
                args = (envelope.get("payload") or {}).get("args") or {}
                rpc_id = envelope.get("rpcId") or str(uuid.uuid4())
                st.calls.append(method)
                # 除登录外都要 cookie
                cookie = self.headers.get("Cookie") or ""
                if "dsh-auth-" not in cookie:
                    return self._json(401, {"ok": False, "error": "unauthorized"})
                value = self._dispatch(method, args)
                # 真实信封：{"result": {"ok": true, "value": ...}}
                return self._json(200, {"type": "client-response", "rpcId": rpc_id,
                                        "result": {"ok": True, "value": value}})

            def _dispatch(self, method, args):
                if st.delay_sec and method in ("session/state", "session/events"):
                    time.sleep(st.delay_sec)
                req = args.get("request") or {}
                if method == "session/list":
                    return {"items": [{"id": sid, "title": v["title"]}
                                      for sid, v in st.sessions.items()]}
                if method == "session/state":
                    sid = req.get("sessionId")
                    s = st.ensure(sid)
                    return {"cursor": s["cursor"], "active": True, "running": False,
                            "queue": [], "pendingInput": []}
                if method == "session/events":
                    sid = (req.get("address") or {}).get("sessionId")
                    st.event_calls.append({"sessionId": sid,
                                           "beforeSeq": req.get("beforeSeq"),
                                           "throughSeq": req.get("throughSeq")})
                    st.ensure(sid)
                    # 2.1.23 #14：可注入的故障（不传就是完全旧行为）
                    #   events_fail_times: 前 N 次 events 调用抛错（断页/超时）
                    #   events_empty_anomaly_times: 前 N 次返回 hasMore=true 但 records=[]
                    #   events_drop_seq_times: 前 N 次把记录的 seq 抹掉（模拟缺必要序号）
                    if st.events_fail_times > 0:
                        st.events_fail_times -= 1
                        raise RuntimeError("injected session/events failure")
                    if st.events_empty_anomaly_times > 0:
                        st.events_empty_anomaly_times -= 1
                        return {"records": [], "hasMore": True,
                                "cursor": st.sessions[sid]["cursor"]}
                    records = list(st.events.get(sid) or [])
                    # 2.1.23 D-B2：模拟上游裁剪（历史被删，但 cursor/序号不倒退）
                    if st.trim_keep_after is not None:
                        records = [r for r in records
                                   if r["event"]["seq"] > int(st.trim_keep_after)]
                    through = req.get("throughSeq")
                    if isinstance(through, int):
                        records = [r for r in records if r["event"]["seq"] <= through]
                    before = req.get("beforeSeq")
                    has_more = False
                    if isinstance(before, int):
                        older = [r for r in records if r["event"]["seq"] < before]
                        has_more = len(older) > 0
                        records = older
                    max_messages = req.get("maxMessages")
                    if isinstance(max_messages, int) and max_messages > 0:
                        # 上游按「message 条数」截断，这里近似成按记录数截
                        if len(records) > max_messages * 3:
                            records = records[-max_messages * 3:]
                            has_more = True
                    if st.page_limit and len(records) > st.page_limit:
                        records = records[-st.page_limit:]
                        has_more = True
                    if st.events_drop_seq_times > 0:
                        st.events_drop_seq_times -= 1
                        stripped = []
                        for r in records:
                            r2 = {"type": r.get("type"), "event": dict(r.get("event") or {})}
                            r2["event"].pop("seq", None)
                            stripped.append(r2)
                        return {"records": stripped, "hasMore": has_more,
                                "cursor": st.sessions[sid]["cursor"]}
                    if st.page_missing_seq_times > 0 and records:
                        # 2.1.23 D-1：**混合页**——只抹掉其中一条记录的 seq，
                        # 模拟「这一页里有事件缺必要序号」。
                        st.page_missing_seq_times -= 1
                        mixed = []
                        victim = len(records) // 2
                        for idx, r in enumerate(records):
                            r2 = {"type": r.get("type"),
                                  "event": dict(r.get("event") or {})}
                            if idx == victim:
                                r2["event"].pop("seq", None)
                                st.missing_seq_victim[sid] = dict(r.get("event") or {})
                            mixed.append(r2)
                        return {"records": mixed, "hasMore": has_more,
                                "cursor": st.sessions[sid]["cursor"]}
                    return {"records": records, "hasMore": has_more,
                            "cursor": st.sessions[sid]["cursor"]}
                if method == "session/prompt":
                    sid = req.get("sessionId")
                    st.ensure(sid)
                    req_id = req.get("requestId")
                    text = ""
                    for item in req.get("content") or []:
                        if item.get("type") == "text":
                            text = item.get("text") or ""
                    st.accepted.append({"sessionId": sid, "requestId": req_id, "text": text})
                    if st.hold_prompts:
                        return {"accepted": True, "requestId": req_id}
                    # 模拟真 DSH 的 402：上游**接受**了 prompt（HTTP 200、accepted=true），
                    # 但在事件流里落一条 reason.kind=error，与实测样本一致。
                    if st.fail_next or ("FAIL402" in text):
                        st.fail_next = False
                        # 真实 DSH 的顺序：turn/start 先落，user/message 在其后（实测 seq 1890→1893）
                        turn_no = len(st.accepted)
                        st.add_record(sid, "turn/start", {"turn": turn_no})
                        st.add_record(sid, "user/message",
                                      {"role": "user",
                                       "source": {"kind": "user", "rpcId": req_id},
                                       "content": [{"type": "text", "text": text}]})
                        st.add_record(sid, "turn/end",
                                      {"turn": turn_no,
                                       "reason": {"kind": "error",
                                                  "error": {"code": "PI_AI_ERROR",
                                                            "message": "402: {\"code\":30001,"
                                                                       "\"message\":\"Sorry, your "
                                                                       "account balance is "
                                                                       "insufficient\"}"}}})
                        return {"accepted": True, "requestId": req_id}
                    # 落一条 user/message（带 source.rpcId）+ 一条 turn/end，模拟真实一轮
                    turn_no = len(st.accepted)
                    st.add_record(sid, "turn/start", {"turn": turn_no})
                    st.add_record(sid, "user/message",
                                  {"role": "user",
                                   "source": {"kind": "user", "rpcId": req_id},
                                   "content": [{"type": "text", "text": text}]})
                    st.add_record(sid, "message",
                                  {"message": {"role": "assistant",
                                               "content": [{"type": "text", "text": "收到"}]}})
                    st.add_record(sid, "turn/end",
                                  {"turn": turn_no,
                                   "reason": {"kind": "completed"}})
                    return {"accepted": True, "requestId": req_id}
                if method == "session/create":
                    sid = req.get("sessionId") or ("session-%s" % uuid.uuid4())
                    st.ensure(sid)
                    return {"sessionId": sid}
                if method == "session/modelCatalog":
                    # 真实结构：groups[].id + models[].id + reasoning.efforts[]{id,name}
                    # 2.1.23 #3：目录里补上 testing 的默认选型（magpie/workbuddy-ai/hy4flash-free，
                    # 与真 DSH 目录同名）和另一组可选型，否则 PATCH role=testing 会被
                    # 目录校验判 400 INVALID_SELECTION（那是正确行为，但测不到角色逻辑）。
                    return {"default": {"provider": "fake-provider", "model": "fake-model",
                                        "reasoningEffort": "medium"},
                            "groups": [
                                {"id": "fake-provider", "name": "Fake Provider",
                                 "models": [{"id": "fake-model", "name": "Fake Model",
                                             "reasoning": {"efforts": [
                                                 {"id": "low", "name": "Low"},
                                                 {"id": "medium", "name": "Medium"},
                                                 {"id": "high", "name": "High"}]}}]},
                                {"id": "magpie", "name": "Magpie",
                                 "models": [
                                     {"id": "workbuddy-ai/hy4flash-free",
                                      "name": "Hy4 flash (FREE) · WorkBuddy AI"},
                                     {"id": "workbuddy/hy4flash-free",
                                      "name": "Hy4 flash (FREE) · WorkBuddy"}]},
                                {"id": "trae", "name": "Trae",
                                 "models": [
                                     {"id": "deepseek-v4.1-flash",
                                      "name": "DeepSeek V4.1 Flash",
                                      "reasoning": {"efforts": [
                                          {"id": "high", "name": "High"},
                                          {"id": "extra_high", "name": "Extra High"}]}},
                                     {"id": "deepseek-v4", "name": "DeepSeek V4"}]},
                                {"id": "beichen", "name": "Beichen",
                                 "models": [{"id": "gpt-6.3-astra", "name": "GPT-6.3 Astra",
                                             "reasoning": {"efforts": [
                                                 {"id": "low", "name": "Low"},
                                                 {"id": "medium", "name": "Medium"},
                                                 {"id": "high", "name": "High"}]}}]},
                            ]}
                if method == "session/selectModel":
                    return {"selected": {"provider": req.get("provider"),
                                         "model": req.get("model"),
                                         "reasoningEffort": req.get("reasoningEffort")}}
                if method == "session/cancel":
                    return {"accepted": True}
                if method == "session/rename":
                    sid = req.get("sessionId")
                    st.ensure(sid)
                    if st.rename_delay_sec:
                        time.sleep(float(st.rename_delay_sec))
                    if st.rename_fail_times > 0:
                        st.rename_fail_times -= 1
                        raise RuntimeError("injected session/rename failure")
                    title = req.get("title") or ""
                    st.sessions[sid]["title"] = title
                    echo = (title + "-mismatch") if st.rename_echo_wrong else title
                    return {"title": echo, "seq": st.sessions[sid]["cursor"]}
                return {}

        FakeDsh_token = self.token
        self.httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       name="fake-dsh", daemon=True)
        self.thread.start()
        return self

    def stop(self):
        try:
            if self.httpd:
                self.httpd.shutdown()
                self.httpd.server_close()
        except Exception:
            pass

    # ---------- 便利 ----------

    def access_url(self) -> str:
        return "http://127.0.0.1:%d/?token=%s" % (self.port, self.token)

    def seed(self, sid: str, n: int = 12):
        """预置 n 条事件（含 turn/end），供旧式 events 验收。"""
        st = self.state
        st.ensure(sid)
        for i in range(1, n + 1):
            if i % 4 == 0:
                st.add_record(sid, "turn/end", {"turn": i // 4, "reason": {"kind": "completed"}})
            else:
                st.add_record(sid, "message",
                              {"message": {"role": "assistant",
                                           "content": [{"type": "text", "text": "第 %d 条" % i}]}})
