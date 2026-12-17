# -*- coding: utf-8 -*-
"""2.1.23 阶段 B · OBS-2 退出码矩阵（DISP-11~14）。

逐格跑**真实进程**拿退出码，不靠读代码猜：
  --check  × {全清 0, 有终态待确认 1, 仅跟踪中 3, 无法核实 2, 连接失败 2}
  --resume × {全清 0, 正常在途 3, 无法核实 2, 连接失败 2, 身份不明 2, 补回结果 0}

隔离：watchdog=18863 / fakeDsh=18873；台账在 临时\\本次2.1.23-20261217\\v223-b2-fixture。
"""
from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request

SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(SRC)
TMP = os.path.join(ROOT, "临时", "本次2.1.23-20261217", "v223-b2-fixture")
PORT = 18863
FAKE_PORT = 18873
BASE = "http://127.0.0.1:%d" % PORT
TOOL = os.path.join(ROOT, "_tools", "dispatch.py")
WB = "wb-b223"
WB_OTHER = "wb-b223-other"

sys.path.insert(0, SRC)
from tests.fake_dsh import FakeDsh  # noqa: E402
from tests._harness223 import Harness  # noqa: E402


def call(method, path, body=None, wb=WB, timeout=40.0):
    data = None
    hdrs = {}
    if wb:
        hdrs["X-Wb-Session-Id"] = wb
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8", "replace"))
        except ValueError:
            return e.code, {}
    except Exception as exc:  # noqa: BLE001
        return -1, {"error": {"code": "CONNECT_FAILED", "message": str(exc)}}


def wait_up(seconds=60.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if call("GET", "/status", wb=None, timeout=2)[0] == 200:
            return True
        time.sleep(0.4)
    return False


def run_tool(args, home, session=WB, port=PORT, timeout=180):
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["DSH_DISPATCH_HOME"] = home
    env["DSH_DISPATCH_MAX_ROUNDS"] = "1"
    env["DSH_DISPATCH_ROUND_SEC"] = "1"
    cmd = [sys.executable, TOOL] + list(args)
    if "--session" not in args:
        cmd += ["--session", session]
    if "--port" not in args:
        cmd += ["--port", str(port)]
    p = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, timeout=timeout)
    return p.returncode, p.stdout.decode("utf-8", "replace")


def ledger_lines(home):
    p = os.path.join(home, "ledger.jsonl")
    return 0 if not os.path.isfile(p) else sum(
        1 for ln in io.open(p, encoding="utf-8") if ln.strip())


def seed_ledger(home, recs):
    os.makedirs(home, exist_ok=True)
    with io.open(os.path.join(home, "ledger.jsonl"), "w", encoding="utf-8",
                 newline="\n") as fh:
        for r in recs:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")


def main() -> int:
    H = Harness("v223_obs2_exit_codes", required_ids=[
        "X-1", "X-2", "X-3", "X-4", "X-5",
        "R-1", "R-2", "R-3", "R-4", "R-5", "R-6", "R-7", "R-8", "R-9",
    ])
    H.out("# 2.1.23 阶段 B · OBS-2 退出码矩阵 · %s"
          % time.strftime("%Y-%m-%d %H:%M:%S"))
    if os.path.isdir(TMP):
        shutil.rmtree(TMP, ignore_errors=True)
    os.makedirs(TMP, exist_ok=True)

    fake = FakeDsh(port=FAKE_PORT)
    fake.start()
    data_dir = os.path.join(TMP, "data")
    os.makedirs(data_dir, exist_ok=True)
    with io.open(os.path.join(data_dir, "runtime.json"), "w", encoding="utf-8",
                 newline="\n") as fh:
        json.dump({"port": PORT, "apiVersion": "2", "protocolVersion": "2",
                   "note": "v223 b2 fixture"}, fh)
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.Popen([sys.executable, os.path.join(SRC, "app.py"), "--port", str(PORT),
                             "--data-dir", data_dir, "--no-tray"],
                            cwd=SRC, env=env, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    try:
        if not wait_up():
            raise SystemExit("隔离实例未启动：%s" % BASE)
        st, _ = call("POST", "/v2/connection", {"browserAccessUrl": fake.access_url()}, timeout=25)
        H.out("连接假上游：status=%s（假上游，非真 DSH）" % st)

        # ---------------- --check 各格 ----------------
        # X-1 空账 + 服务端全清 → 0
        home = os.path.join(TMP, "home")
        os.makedirs(home, exist_ok=True)
        rc, so = run_tool(["--check"], home)
        H.check("X-1 --check 空账且服务端全清 → 0", rc == 0 and "待确认 0" in so,
                "rc=%s" % rc)

        # 造一条已终态（假上游立即完成），未 ACK → 1
        st, p = call("POST", "/v2/send",
                     {"clientMessageId": "cm-b2-done", "text": "b2 done task",
                      "dshSessionId": "sess-b2-done"})
        req = ((p or {}).get("data") or {}).get("request") or {}
        rid_done = req.get("requestId") or ""
        H.out("造已完成请求 rid=%s" % rid_done)
        seed_ledger(home, [
            {"at": "12-17 01:00:00", "state": "sent", "wb": WB, "port": PORT,
             "instanceId": req.get("instanceId") or "", "session": "sess-b2-done",
             "idemKey": "cm-b2-done", "requestId": rid_done, "label": "b2-done"},
        ])
        time.sleep(0.3)
        rc, so = run_tool(["--check"], home)
        H.check("X-2 --check 有终态待确认 → 1", rc == 1 and rid_done in so, "rc=%s" % rc)

        # 正常在途 → 3（假上游 hold，未完成）
        # 注意：必须用**独立身份**，否则前面 X-2 造的那条「服务端已完成但未 ACK」的记录
        # 会被 --check 判成「有终态待确认=1」，优先级高于 3，把这一格污染掉
        # （首轮就是踩了这个：用例之间串账，不是产品缺陷）。
        WB_INFLIGHT = "wb-b223-inflight"
        fake.state.hold_prompts = True
        st, p2 = call("POST", "/v2/send",
                      {"clientMessageId": "cm-b2-inflight", "text": "b2 inflight",
                       "dshSessionId": "sess-b2-inflight"}, wb=WB_INFLIGHT)
        req2 = ((p2 or {}).get("data") or {}).get("request") or {}
        rid_inf = req2.get("requestId") or ""
        home_inf = os.path.join(TMP, "home-inflight")
        seed_ledger(home_inf, [
            {"at": "12-17 01:00:01", "state": "sent", "wb": WB_INFLIGHT, "port": PORT,
             "instanceId": req2.get("instanceId") or "", "session": "sess-b2-inflight",
             "idemKey": "cm-b2-inflight", "requestId": rid_inf, "label": "b2-inflight"},
        ])
        rc, so = run_tool(["--check"], home_inf, session=WB_INFLIGHT)
        H.check("X-3 --check 仅正常在途 → 3", rc == 3 and "跟踪中" in so, "rc=%s" % rc)

        # 无法核实：停掉假上游，pending 返 unavailable 且在途 → 2
        fake.stop()
        rc_chk_unavail, so_chk_unavail = run_tool(["--check"], home_inf, session=WB_INFLIGHT)
        H.check("X-4 --check 无法核实（上游不可达 + 在途）→ 2",
                rc_chk_unavail == 2 and "无法核实" in so_chk_unavail,
                "rc=%s" % rc_chk_unavail)
        fake.start()

        # 连接失败：指向一个没人监听的端口 → 2
        rc_chk_conn, so_chk_conn = run_tool(["--check"], home_inf, session=WB_INFLIGHT,
                                            port=18899)
        H.check("X-5 --check 连接失败 → 2", rc_chk_conn == 2, "rc=%s" % rc_chk_conn)

        # ---------------- --resume 各格 ----------------
        # R-1 全清（先把服务端所有未确认项 ACK 掉，避免跨用例串账）
        st, pall = call("GET", "/v2/notifications/pending?limit=100&observe=0")
        for it in (((pall or {}).get("data") or {}).get("items") or []):
            if it.get("requestId"):
                call("POST", "/v2/notifications/%s/ack" % it["requestId"], {})
        H.out("已清空 WB 的未确认通知")
        rc, so = run_tool(["--resume"], home)
        H.check("R-1 --resume 无异常无在途 → 0", rc == 0,
                "rc=%s out=%r" % (rc, so.strip()[-160:]))

        # R-2 正常在途 → 3
        rc, so = run_tool(["--resume"], home_inf, session=WB_INFLIGHT)
        H.check("R-2 --resume 正常在途 → 3", rc == 3, "rc=%s out=%r" % (rc, so.strip()[-160:]))

        # R-3 无法核实（上游不可达 + 在途）→ 2（这是本阶段修的重点）
        fake.stop()
        rc_res_unavail, so_res_unavail = run_tool(["--resume"], home_inf, session=WB_INFLIGHT)
        H.check("R-3 --resume 无法核实（上游不可达 + 在途）→ 2（与 --check 同口径）",
                rc_res_unavail == 2 and "无法核实" in so_res_unavail,
                "rc=%s out=%r" % (rc_res_unavail, so_res_unavail.strip()[-200:]))
        fake.start()

        # R-4 连接失败 → 2
        rc_res_conn, so_res_conn = run_tool(["--resume"], home_inf, session=WB_INFLIGHT,
                                            port=18899)
        H.check("R-4 --resume 连接失败 → 2", rc_res_conn == 2,
                "rc=%s" % rc_res_conn)

        # R-5 身份不明（旧账缺 wb，且幂等键服务端查不到）→ 2
        home_anon = os.path.join(TMP, "home-anon")
        seed_ledger(home_anon, [
            {"at": "12-17 01:00:02", "state": "intent", "idemKey": "cm-b2-ghost",
             "label": "身份不明的旧账"},
        ])
        rc_res_anon, so_res_anon = run_tool(["--resume"], home_anon)
        H.check("R-5 --resume 身份不明/待核实 → 2", rc_res_anon == 2,
                "rc=%s out=%r" % (rc_res_anon, so_res_anon.strip()[-200:]))

        # R-6 补回结果 → 0（先把在途项推到终态，再 resume）
        pid_inf = req2.get("dshPromptRequestId") or ""
        fake.state.hold_prompts = False
        fake.state.add_record("sess-b2-inflight", "turn/start", {"turn": 1})
        fake.state.add_record("sess-b2-inflight", "user/message",
                              {"role": "user", "source": {"kind": "user", "rpcId": pid_inf},
                               "content": [{"type": "text", "text": "b2 inflight"}]})
        fake.state.add_record("sess-b2-inflight", "turn/end",
                              {"turn": 1, "reason": {"kind": "completed"}})
        rc, so = run_tool(["--resume"], home_inf, session=WB_INFLIGHT)
        res_file = os.path.join(home_inf, ".results", rid_inf + ".json")
        H.check("R-6 --resume 补回结果后无在途 → 0，且结果文件已落",
                rc == 0 and os.path.isfile(res_file), "rc=%s" % rc)

        # R-7 重复 --resume 幂等（行数不增、仍 0）
        n1 = ledger_lines(home_inf)
        rc2, so2 = run_tool(["--resume"], home_inf, session=WB_INFLIGHT)
        n2 = ledger_lines(home_inf)
        H.check("R-7 重复 --resume 行数不增、仍 0", rc2 == 0 and n2 == n1,
                "rc=%s lines=%d→%d" % (rc2, n1, n2))

        # R-8 同幂等键不同身份互不影响
        home_other = os.path.join(TMP, "home-other")
        os.makedirs(home_other, exist_ok=True)
        rc_o, so_o = run_tool(["--check"], home_other, session=WB_OTHER)
        rc_m, so_m = run_tool(["--check"], home, session=WB)
        H.check("R-8 另一身份看不到本人记录（各自 0 / 互不串账）",
                rc_o == 0 and "cm-b2-done" not in so_o and rc_m in (0, 1),
                "other_rc=%s mine_rc=%s" % (rc_o, rc_m))

        # 已读未确认：ACK 前后 --check 从 1 变 0（用独立身份，避免被别的用例污染）
        WB_READ = "wb-b223-read"
        st, p3 = call("POST", "/v2/send",
                      {"clientMessageId": "cm-b2-read", "text": "b2 read task",
                       "dshSessionId": "sess-b2-read"}, wb=WB_READ)
        req3 = ((p3 or {}).get("data") or {}).get("request") or {}
        rid3 = req3.get("requestId") or ""
        home_r = os.path.join(TMP, "home-read")
        seed_ledger(home_r, [
            {"at": "12-17 01:00:03", "state": "sent", "wb": WB_READ, "port": PORT,
             "instanceId": req3.get("instanceId") or "", "session": "sess-b2-read",
             "idemKey": "cm-b2-read", "requestId": rid3, "label": "b2-read"},
        ])
        time.sleep(0.3)
        rc_before, _ = run_tool(["--check"], home_r, session=WB_READ)
        call("POST", "/v2/notifications/%s/ack" % rid3, {}, wb=WB_READ)
        rc_after, so_after = run_tool(["--check"], home_r, session=WB_READ)
        H.check("R-9 已读未确认：ACK 前 1、ACK 后 0（真实进程码）",
                rc_before == 1 and rc_after == 0,
                "before=%s after=%s" % (rc_before, rc_after))
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=15)
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
            except Exception:
                pass
        fake.stop()

    return H.finish(TMP)


if __name__ == "__main__":
    sys.exit(main())
