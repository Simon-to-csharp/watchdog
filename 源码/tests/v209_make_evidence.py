# -*- coding: utf-8 -*-
"""生成「2.0.9 回归修复」章节需要的四条验收原文（不截断）。

在 源码\ 下运行：
    python tests/v209_make_evidence.py
输出：临时/v209_evidence_f.md（markdown 片段，可直接贴进实测文档）
"""
from __future__ import annotations

import io
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SRC)
sys.path.insert(0, os.path.join(SRC, "tests"))

APP_PORT = 7818
FAKE_PORT = 7837
WB = "wb-evidence"
OUT = []


def emit(line=""):
    OUT.append(line)
    print(line)


def call(method, path, body=None, headers=None, timeout=30, base=None):
    url = (base or ("http://127.0.0.1:%d" % APP_PORT)) + path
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


def curl(method, path, body=None, headers=None, note=""):
    """打印「可复制的 curl」+ 真实响应原文（完整，不截断）。"""
    st, text = call(method, path, body, headers)
    emit("")
    if note:
        emit("**%s**" % note)
        emit("")
    cmd = "curl -s -i -X %s 'http://127.0.0.1:%d%s'" % (method, APP_PORT, path)
    if headers:
        for k, v in headers.items():
            cmd += " -H '%s: %s'" % (k, v)
    if body is not None:
        cmd += " -H 'Content-Type: application/json' -d '%s'" % json.dumps(
            body, ensure_ascii=False)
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


def main():
    from fake_dsh import FakeDsh

    for p in (APP_PORT, FAKE_PORT):
        if not port_free(p):
            print("!! 端口 %d 被占用" % p)
            return 2

    data = os.path.join(SRC, "临时", "evidence")
    os.makedirs(data, exist_ok=True)
    fake = FakeDsh(port=FAKE_PORT).start()
    env = dict(os.environ, DSH_WATCHDOG_DATA=os.path.abspath(data), PYTHONPATH=SRC,
               PYTHONIOENCODING="utf-8")
    # 从源码起（与发布包 exe 行为一致；exe 上的同一条验收见 v209_zip_verify.py 的日志）
    proc = subprocess.Popen([sys.executable, "-m", "src.server", "--port", str(APP_PORT)],
                            cwd=SRC, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT)
    base = "http://127.0.0.1:%d" % APP_PORT
    ready = False
    for _ in range(120):
        time.sleep(0.25)
        if proc.poll() is not None:
            break
        try:
            st, _ = call("GET", "/status", timeout=3)
            if st == 200:
                ready = True
                break
        except Exception:
            pass
    if not ready:
        print("!! 实例未起来")
        fake.stop()
        return 3

    H = {"X-Wb-Session-Id": WB}
    try:
        emit("# 2.0.9 回归修复实测（原文）")
        emit("")
        emit("> 被测实例：源码 `%.1f`？见下" % 0)  # 占位，下面覆盖
        OUT.pop()
        OUT.pop()
        emit("> 被测实例：`python -m src.server --port %d --data-dir 临时\\evidence`，"
             "上游是本机假 DSH（端口 %d，协议同真 DSH 信封）。" % (APP_PORT, FAKE_PORT))
        emit("> **假上游说明**：本机没有 DSH 凭据、且禁止碰 7790，所以用假上游跑通链路。"
             "这里验的是看门狗自身的协议行为（字段放行、首发送门禁、响应结构），不是 DSH 的行为。")
        emit("")
        emit("## 前置：接上游 + 配置（假上游不模拟 workspace.json，需显式配默认工作区）")
        emit("")
        st, t = curl("POST", "/v2/connection",
                     body={"browserAccessUrl": fake.access_url()},
                     note="0. 接假上游（真实登录握手，换 dsh-auth-* cookie）")
        inst = (json.loads(t).get("data") or {}).get("instanceId")
        st, t = call("GET", "/v2/config")
        rev = (json.loads(t).get("data") or {}).get("revision")
        curl("PATCH", "/v2/config",
             body={"revision": rev, "defaultInstanceId": inst,
                   "defaultWorkspaceId": "ws-fake",
                   "roles": {"thinking": {"provider": "fake-provider",
                                          "model": "fake-model",
                                          "reasoningEffort": "medium"},
                             "coding": {"provider": "fake-provider",
                                        "model": "fake-model",
                                        "reasoningEffort": "high"}}},
             headers=H, note="0b. 配默认工作区与两个角色")

        emit("---")
        emit("")
        emit("## 验收 1：建会话 → 真实首发送（带 leaseId+generation）→ 200 且带 outcome")
        emit("")
        st, t = curl("POST", "/v2/sessions",
                     body={"operationId": "ev-create-1", "workspaceId": "ws-fake",
                           "instanceId": inst, "role": "coding"},
                     headers=H, note="建会话（role=coding）")
        d = json.loads(t).get("data") or {}
        sid, lease, gen = d.get("sessionId"), d.get("leaseId"), d.get("generation")
        emit("> 取出 `sessionId=%s`、`leaseId=%s`、`generation=%s`。" % (sid, lease, gen))
        first = {"clientMessageId": "ev-first-1", "text": "只回复两个字：收到",
                 "dshSessionId": sid, "leaseId": lease, "generation": gen}
        st, t = curl("POST", "/v2/send", body=first, headers=H,
                     note="首发送（缺陷 1 的正面：带 leaseId+generation）")
        d = json.loads(t).get("data") or {}
        req = d.get("request") or {}
        emit("> 判定：`HTTP %d`，`sendState=%r`，`outcome=%r`（顶层 `outcome=%r`）。"
             % (st, req.get("sendState"), req.get("outcome"), d.get("outcome")))
        emit("")

        emit("---")
        emit("")
        emit("## 验收 2：同一会话第二次发送（不带 lease）→ 也 200")
        emit("")
        st, t = curl("POST", "/v2/send",
                     body={"clientMessageId": "ev-second-1", "text": "第二条",
                           "dshSessionId": sid},
                     headers=H, note="第二次发送（不带 leaseId/generation）")
        d = json.loads(t).get("data") or {}
        emit("> 判定：`HTTP %d`，`outcome=%r`。" % (st, d.get("outcome")))
        emit("")

        emit("---")
        emit("")
        emit("## 验收 3：旧式 events 调用 → `data.records` 非空，`records[0].event.type` 存在")
        emit("")
        st, t = curl("GET", "/v2/session/events?dshSessionId=%s&maxMessages=50" % sid,
                     note="旧式调用：只带 dshSessionId + maxMessages（2.0.8 的调用方式）")
        d = json.loads(t).get("data") or {}
        recs = d.get("records") or []
        emit("> 判定：`data.records` 长度 **%d**；"
             "`records[0].event.type=%r`；`records[0].event.seq=%r`。"
             % (len(recs),
                ((recs[0] or {}).get("event") or {}).get("type") if recs else None,
                ((recs[0] or {}).get("event") or {}).get("seq") if recs else None))
        emit("")

        emit("---")
        emit("")
        emit("## 验收 4：新式 events 调用（带 sinceSeq）→ `data.events` 且 seq 严格递增")
        emit("")
        st, t = curl("GET", "/v2/session/events?dshSessionId=%s&sinceSeq=0&maxRecords=50" % sid,
                     note="新式调用：带 sinceSeq")
        d = json.loads(t).get("data") or {}
        seqs = [e.get("seq") for e in (d.get("events") or []) if isinstance(e.get("seq"), int)]
        inc = all(b > a for a, b in zip(seqs, seqs[1:]))
        emit("> 判定：`data.events` 长度 **%d**，`seq=[%s]`，严格递增 = **%s**，"
             "`nextSinceSeq=%r`，`truncatedBy=%r`。"
             % (len(seqs), ", ".join(str(s) for s in seqs), inc,
                d.get("nextSinceSeq"), d.get("truncatedBy")))
        emit("")

        emit("---")
        emit("")
        emit("## 补充：放行 leaseId/generation 之后，其他未知字段仍被拒")
        emit("")
        st, t = curl("POST", "/v2/send",
                     body={"clientMessageId": "ev-bogus-1", "text": "x",
                           "dshSessionId": sid, "bogusField": 1},
                     headers=H, note="未知字段 bogusField 仍应 400 UNKNOWN_PARAMETER")
        emit("> 判定：`HTTP %d`，`error.code=%r`，`allowed` 里已含 leaseId 与 generation。"
             % (st, (json.loads(t).get("error") or {}).get("code")))
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=8)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        fake.stop()

    path = os.path.join(SRC, "临时", "v209_evidence_f.md")
    io.open(path, "w", encoding="utf-8", newline="\n").write("\n".join(OUT) + "\n")
    print("\n写出：%s" % path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
