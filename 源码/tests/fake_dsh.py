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
        self.fail_next = False      # 下一次 prompt 落一条 reason.kind=error（模拟 402 余额不足）
        self.cursor = 0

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
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                for k, v in (extra_headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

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
                    st.ensure(sid)
                    records = list(st.events.get(sid) or [])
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
                    return {"default": {"provider": "fake-provider", "model": "fake-model",
                                        "reasoningEffort": "medium"},
                            "groups": [{"id": "fake-provider", "name": "Fake Provider",
                                        "models": [{"id": "fake-model", "name": "Fake Model",
                                                    "reasoning": {"efforts": [
                                                        {"id": "low", "name": "Low"},
                                                        {"id": "medium", "name": "Medium"},
                                                        {"id": "high", "name": "High"}]}}]}]}
                if method == "session/selectModel":
                    return {"selected": {"provider": req.get("provider"),
                                         "model": req.get("model"),
                                         "reasoningEffort": req.get("reasoningEffort")}}
                if method == "session/cancel":
                    return {"accepted": True}
                if method == "session/rename":
                    sid = req.get("sessionId")
                    st.ensure(sid)
                    st.sessions[sid]["title"] = req.get("title") or ""
                    return {"title": req.get("title"), "seq": st.sessions[sid]["cursor"]}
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
