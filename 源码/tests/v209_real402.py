# -*- coding: utf-8 -*-
"""真实 402 验收：用临时看门狗实例直连真的 DSH（非 7790），拿真实余额不足错误。

前置：临时数据目录里放一份 auth.json（从现网只读复制，不改原文件）。
硬约束：不碰 7790、不重启 DSH、临时实例自建自关。

用法：
    python tests/v209_real402.py
输出：
    临时/v209_real402.md    —— 可贴进实测文档的原文
"""
from __future__ import annotations

import io
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request

SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SRC)

PORT = 7821
DATA = os.path.join(SRC, "临时", "v209real")
DB = os.path.join(DATA, "watchdog.db")
BASE = "http://127.0.0.1:%d" % PORT
WB = "wb-real402"
OUT = []


def emit(line=""):
    OUT.append(line)
    print(line)


def call(method, path, body=None, headers=None, timeout=40):
    url = BASE + path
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


def j(text):
    try:
        return json.loads(text)
    except ValueError:
        return {}


def curl(method, path, body=None, headers=None, note=""):
    st, text = call(method, path, body, headers)
    emit("")
    if note:
        emit("**%s**" % note)
        emit("")
    cmd = "curl -s -i -X %s 'http://127.0.0.1:%d%s'" % (method, PORT, path)
    for k, v in (headers or {}).items():
        cmd += " -H '%s: %s'" % (k, v)
    if body is not None:
        cmd += " -H 'Content-Type: application/json' -d '%s'" % json.dumps(body, ensure_ascii=False)
    emit("```bash")
    emit(cmd)
    emit("```")
    emit("")
    emit("```json")
    emit(text)
    emit("```")
    emit("")
    emit("状态码 `HTTP %d`。" % st)
    return st, text


def port_free(port):
    s = socket.socket()
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def start(app_dir: str | None = None):
    """app_dir 给了就跑那个目录里的发布包 exe，否则从源码起。"""
    env = dict(os.environ, DSH_WATCHDOG_DATA=os.path.abspath(DATA), PYTHONPATH=SRC,
               PYTHONIOENCODING="utf-8")
    if app_dir:
        exe = os.path.join(app_dir, "DSH看门狗.exe")
        if not os.path.isfile(exe):
            emit("!! 没找到 %s" % exe)
            return None
        argv = [exe, "--port", str(PORT), "--no-tray"]
        cwd = app_dir
    else:
        argv = [sys.executable, "-m", "src.server", "--port", str(PORT)]
        cwd = SRC
    p = subprocess.Popen(argv, cwd=cwd, env=env,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    for _ in range(140):
        time.sleep(0.25)
        if p.poll() is not None:
            break
        try:
            st, _t = call("GET", "/status", timeout=3)
            if st == 200:
                return p
        except Exception:
            pass
    blob = b""
    try:
        p.kill()
        blob = p.stdout.read(3000) if p.stdout else b""
    except Exception:
        pass
    emit("!! 实例未起来：%s" % blob.decode("utf-8", "replace")[:1500])
    return None


def main():
    if not port_free(PORT):
        emit("!! 端口 %d 被占用" % PORT)
        return 2
    auth = os.path.join(DATA, "auth.json")
    if not os.path.isfile(auth):
        emit("!! 缺 %s（先把现网 auth.json 只读复制过来）" % auth)
        return 3

    app_dir = sys.argv[1] if len(sys.argv) > 1 else None
    proc = start(app_dir)
    if proc is None:
        return 4
    H = {"X-Wb-Session-Id": WB}
    try:
        emit("# 2.0.9 WD-014 真实 402 验收（原文）")
        emit("")
        emit("> 被测实例：`python -m src.server --port %d --data-dir 临时\\v209real`。" % PORT)
        emit("> 上游：**真的 DSH**（`http://127.0.0.1:10119`）。凭据是从现网 `auth.json` "
             "**只读复制**到临时数据目录的，原文件未改动。")
        emit("> 现网 7790 全程未访问、未重启。")

        st, t = curl("GET", "/status", note="0. 探活")
        d = j(t).get("data") or {}
        inst = d.get("instanceId")
        emit("> `version=%r` `dsh.state=%r` `hasCredential=%r` `instanceId=%r`。"
             % (d.get("version"), (d.get("dsh") or {}).get("state"),
                d.get("hasCredential"), inst))

        st, t = curl("GET", "/v2/models", headers=H, note="1. 读模型目录（看哪些供应商不可用）")
        d = j(t).get("data") or {}
        groups = d.get("groups") or []
        failures = d.get("failures") or []
        emit("> providers=%s；failures=%s"
             % ([g.get("id") for g in groups], json.dumps(failures, ensure_ascii=False)[:400]))

        st, t = curl("GET", "/v2/sessions", headers=H, note="2. 列老会话（挑一个投一条）")
        d = j(t).get("data") or {}
        items = d.get("items") or []
        emit("> 会话数=%d" % len(items))
        if not items:
            emit("!! 没有可用会话，无法继续")
            return 5
        # 挑一个**真的会 402** 的会话。
        # 依据：现网库（只读查询）里 session-b28a25f0 的 request_evidence 显示
        #   {"kind":"error","error":{"code":"PI_AI_ERROR",
        #    "message":"402: {\"code\":30001,\"message\":\"Sorry, your account balance is insufficient\"}"}}
        # 这类会话钉了余额不足的供应商，发一条就能复现真 402。
        # 优先用空闲（active=False 且 queue 为空）的失败会话，否则消息会排队、事件迟迟不落。
        TARGET = os.environ.get("WD_402_SESSION") or "session-60eab028-680b-40cf-9365-cbe8a4ae2f98"
        pick = next((it for it in items
                     if (it.get("sessionId") or it.get("id")) == TARGET), None)
        if pick is None:
            pick = items[0]
            emit("> 注意：目标会话 %s 不在列表里，退回第一条" % TARGET)
        sid = pick.get("id") or pick.get("dshSessionId") or pick.get("sessionId")
        emit("> 选中会话：`%s`（title=%r）" % (sid, pick.get("title")))

        st, t = curl("POST", "/v2/send",
                     body={"clientMessageId": "real402-%d" % int(time.time() * 1000),
                           "text": "只回复两个字：收到",
                           "dshSessionId": sid},
                     headers=H, note="3. 往该会话投递（余额不足时应落到 failed）")
        d = j(t).get("data") or {}
        req = d.get("request") or {}
        rid = req.get("requestId")
        emit("> requestId=%r sendState=%r outcome=%r" % (rid, req.get("sendState"),
                                                         req.get("outcome")))

        # 轮询等证据落定。
        # 注意：DSH 的 prompt 在会话被上一轮占住时会先排队（session/state.queue），
        # 此时事件流里还没有这条 user/message，evidence 必然为空——要等它真正被消费。
        # 实测 402 从投递到 turn/end 落事件约 10~60 秒，这里给 180 秒。
        deadline = time.time() + 180
        last = None
        while time.time() < deadline:
            st, t = call("GET", "/v2/requests/%s" % rid)
            d = j(t).get("data") or {}
            r = d.get("request") or {}
            ev = (d.get("evidence") or {}).get("reason")
            last = (r.get("outcome"), ev)
            if r.get("outcome") == "failed" or (
                    isinstance(ev, dict) and ev.get("kind") == "error"):
                break
            time.sleep(5)
        emit("> 轮询结束时的状态：`outcome=%r`，`reason=%s`"
             % (last[0], json.dumps(last[1], ensure_ascii=False)[:200] if last[1] else None))

        # 再查一次，触发 observe 重新读上游（真实调用，不改任何数据）
        st, t = call("GET", "/v2/requests/%s" % rid)
        st, t = curl("GET", "/v2/requests/%s" % rid, note="4. 查这条请求（关键：三个字段原文）")
        d = j(t).get("data") or {}
        r = d.get("request") or {}
        emit("> **判定**：`outcome=%r`，`upstreamError=%r`，`failureCode=%r`，`failedAt=%r`。"
             % (r.get("outcome"), r.get("upstreamError"), r.get("failureCode"),
                r.get("failedAt")))
        ev = d.get("evidence") or {}
        reason = ev.get("reason") or {}
        emit("> 证据：`reason.kind=%r`，`reason.error.code=%r`。"
             % (reason.get("kind"), (reason.get("error") or {}).get("code")))

        st, t = curl("GET", "/v2/state", headers=H, note="5. state.recentFailures（通知也带真值）")
        d = j(t).get("data") or {}
        fails = d.get("recentFailures") or []
        emit("> recentFailures=%s" % json.dumps(fails[:3], ensure_ascii=False)[:800])

        st, t = curl("GET", "/v2/inbox/peek?state=available&limit=10", headers=H,
                     note="6. 收件箱系统留言")
        d = j(t).get("data") or {}
        msgs = [i for i in (d.get("items") or []) if i.get("type") == "request-failed"]
        emit("> 系统留言=%s" % json.dumps(msgs[:2], ensure_ascii=False)[:800])
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=10)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    emit("")
    emit("### 临时实例已关闭（pid=%d）" % proc.pid)
    path = os.path.join(SRC, "临时", "v209_real402.md")
    io.open(path, "w", encoding="utf-8", newline="\n").write("\n".join(OUT) + "\n")
    print("\n写出：%s" % path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
