# -*- coding: utf-8 -*-
r"""从解压出来的发布包（exe）上验证两个退回缺陷：真实 HTTP，不碰现网端口。

用法（在 源码\ 下，第一个参数是解压后含 DSH看门狗.exe 的目录）：
    python tests/v209_zip_verify.py "<解压目录>/DSH看门狗"
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SRC)
sys.path.insert(0, os.path.join(SRC, "tests"))

APP_PORT = 7817
FAKE_PORT = 7836
WB = "wb-zipverify"
LOG = []


def out(line=""):
    print(line)
    LOG.append(line)


def call(method, path, body=None, headers=None, base=None, timeout=20):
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


def show(method, path, body=None, headers=None, limit=1600, note=None):
    st, text = call(method, path, body, headers)
    out("")
    if note:
        out("// " + note)
    out("$ curl -s -i -X %s 'http://127.0.0.1:%d%s'" % (method, APP_PORT, path))
    out("HTTP %d  %s" % (st, text[:limit].replace("\n", " ")))
    return st, text


def j(text):
    try:
        return json.loads(text)
    except ValueError:
        return {}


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


RESULTS = []


def check(name, ok, detail=""):
    out("[%s] %s%s" % ("PASS" if ok else "FAIL", name, ("  — " + detail) if detail else ""))
    RESULTS.append((name, ok, detail))


def main(app_dir):
    from fake_dsh import FakeDsh

    if not port_free(APP_PORT):
        out("!! 端口 %d 被占用" % APP_PORT)
        return 2
    if not port_free(FAKE_PORT):
        out("!! 假上游端口 %d 被占用" % FAKE_PORT)
        return 2

    # 每次跑都从干净数据目录开始：固定 operationId + 复用 data 目录会让建会话幂等重放，
    # 返回上一次（假上游已重启、没有它的）会话 id，events 就会空——那是脚本缺陷不是产品缺陷。
    data = os.path.join(SRC, "临时", "zipverify")
    shutil.rmtree(data, ignore_errors=True)
    os.makedirs(data, exist_ok=True)
    run_tag = "%d" % int(time.time() * 1000)
    exe = os.path.join(app_dir, "DSH看门狗.exe")
    if not os.path.isfile(exe):
        out("!! 没找到 %s" % exe)
        return 3

    fake = FakeDsh(port=FAKE_PORT).start()
    env = dict(os.environ, DSH_WATCHDOG_DATA=os.path.abspath(data))
    proc = subprocess.Popen([exe, "--port", str(APP_PORT), "--no-tray"],
                            cwd=app_dir, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    out("### 发布包 exe 已起 pid=%d port=%d" % (proc.pid, APP_PORT))
    base = "http://127.0.0.1:%d" % APP_PORT
    ready = False
    for _ in range(120):
        time.sleep(0.25)
        if proc.poll() is not None:
            break
        try:
            st, _t = call("GET", "/status", base=base, timeout=3)
            if st == 200:
                ready = True
                break
        except Exception:
            pass
    if not ready:
        blob = b""
        try:
            proc.kill()
            blob = proc.stdout.read(3000) if proc.stdout else b""
        except Exception:
            pass
        out("!! exe 没起来：%s" % blob.decode("utf-8", "replace")[:2000])
        fake.stop()
        return 4

    H = {"X-Wb-Session-Id": WB}
    try:
        st, t = show("GET", "/status", note="0. 版本角标")
        d = j(t).get("data") or {}
        check("exe 报 version=2.0.9 且 port=%d" % APP_PORT,
              d.get("version") == "2.0.9" and d.get("port") == APP_PORT,
              "version=%r port=%r" % (d.get("version"), d.get("port")))

        st, t = show("POST", "/v2/connection", body={"browserAccessUrl": fake.access_url()},
                     note="1. 接假上游")
        d = j(t).get("data") or {}
        inst = d.get("instanceId")
        check("连接建立", st == 200 and bool(inst), "instanceId=%r" % inst)

        st, t = call("GET", "/v2/config")
        rev = (j(t).get("data") or {}).get("revision")
        st, t = show("PATCH", "/v2/config",
                     body={"revision": rev, "defaultInstanceId": inst,
                           "defaultWorkspaceId": "ws-fake",
                           "roles": {"thinking": {"provider": "fake-provider",
                                                  "model": "fake-model",
                                                  "reasoningEffort": "medium"},
                                     "coding": {"provider": "fake-provider",
                                                "model": "fake-model",
                                                "reasoningEffort": "high"}}},
                     headers=H, limit=900, note="2. 配默认工作区与角色")
        check("配置完成", st == 200, "status=%d" % st)

        st, t = show("POST", "/v2/sessions",
                     body={"operationId": "zip-create-" + run_tag, "workspaceId": "ws-fake",
                           "instanceId": inst, "role": "coding"},
                     headers=H, limit=1800, note="3. 建会话")
        d = j(t).get("data") or {}
        sid, lease, gen = d.get("sessionId"), d.get("leaseId"), d.get("generation")
        check("建会话拿到 sessionId/leaseId/generation",
              st in (200, 201) and bool(sid) and bool(lease) and gen is not None,
              "status=%d" % st)

        st, t = show("POST", "/v2/send",
                     body={"clientMessageId": "zip-first-" + run_tag, "text": "只回复两个字：收到",
                           "dshSessionId": sid, "leaseId": lease, "generation": gen},
                     headers=H, limit=1900, note="4. 真实首发送（缺陷 1）")
        d = j(t).get("data") or {}
        req = d.get("request") or {}
        check("缺陷1 修复：首发送 200（带 leaseId+generation）", st == 200,
              "status=%d code=%r" % (st, (j(t).get("error") or {}).get("code")))
        check("缺陷1b：sendState=accepted 且 outcome 有值",
              req.get("sendState") == "accepted"
              and req.get("outcome") in ("pending", "completed"),
              "sendState=%r outcome=%r" % (req.get("sendState"), req.get("outcome")))

        st, t = show("POST", "/v2/send",
                     body={"clientMessageId": "zip-second-" + run_tag, "text": "第二条",
                           "dshSessionId": sid},
                     headers=H, limit=1900, note="5. 二次发送（不带 lease）")
        d = j(t).get("data") or {}
        check("缺陷1c：二次发送也 200", st == 200,
              "status=%d outcome=%r" % (st, d.get("outcome")))

        st, t = show("GET", "/v2/session/events?dshSessionId=%s&maxMessages=50" % sid,
                     note="6. 旧式 events 调用（缺陷 2）")
        d = j(t).get("data") or {}
        recs = d.get("records") or []
        evs = d.get("events") or []
        check("缺陷2 修复：data.records 非空", len(recs) > 0, "records=%d" % len(recs))
        if recs:
            r0 = recs[0] or {}
            check("缺陷2b：records[0].event.type 存在",
                  bool((r0.get("event") or {}).get("type")),
                  str((r0.get("event") or {}).get("type")))
            out("  records[0]=%s" % json.dumps(r0, ensure_ascii=False)[:300])
        check("缺陷2c：同时给 events（方案 A）", len(evs) > 0, "events=%d" % len(evs))

        st, t = show("GET", "/v2/session/events?dshSessionId=%s&sinceSeq=0&maxRecords=50" % sid,
                     note="7. 新式 events 调用（带 sinceSeq）")
        d = j(t).get("data") or {}
        seqs = [e.get("seq") for e in (d.get("events") or []) if isinstance(e.get("seq"), int)]
        check("新式调用 events 非空且 seq 严格递增",
              len(seqs) >= 2 and all(b > a for a, b in zip(seqs, seqs[1:])),
              "seqs=%r" % (seqs[:12],))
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

    out("")
    out("### exe 已关闭 pid=%d；假上游已关闭 port=%d" % (proc.pid, FAKE_PORT))
    bad = [r for r in RESULTS if not r[1]]
    out("")
    out("合计 %d 项，PASS %d，FAIL %d" % (len(RESULTS), len(RESULTS) - len(bad), len(bad)))
    for name, _ok, detail in bad:
        out("  FAIL %s  %s" % (name, detail))
    with open(os.path.join(SRC, "临时", "v209_zip_verify.log"), "w",
              encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(LOG) + "\n")
    return 0 if not bad else 1


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("用法: python tests/v209_zip_verify.py <解压后的 DSH看门狗 目录>")
        raise SystemExit(2)
    raise SystemExit(main(sys.argv[1]))
