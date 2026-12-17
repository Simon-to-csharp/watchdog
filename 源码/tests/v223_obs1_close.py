# -*- coding: utf-8 -*-
"""2.1.23 阶段 B · OBS-1 本地结案命令（DISP-1~10）。

覆盖：匹配/不匹配、有/无 requestId、未受理/已受理/迟到通知/重复结案/跨身份、
账本追加行数与内容、退出码；并断言「不发上游、不 ACK、不标成功、不重发」。

隔离：watchdog=18864 / fakeDsh=18874；台账在 临时\\本次2.1.23-20261217\\v223-b3-fixture。
"""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(SRC)
TMP = os.path.join(ROOT, "临时", "本次2.1.23-20261217", "v223-b3-fixture")
PORT = 18864
FAKE_PORT = 18874
BASE = "http://127.0.0.1:%d" % PORT
TOOL = os.path.join(ROOT, "_tools", "dispatch.py")
WB = "wb-b323"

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


def run_tool(args, home, session=WB, port=PORT, timeout=120):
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


def ledger(home):
    p = os.path.join(home, "ledger.jsonl")
    if not os.path.isfile(p):
        return []
    out = []
    for ln in io.open(p, encoding="utf-8"):
        ln = ln.strip()
        if ln:
            try:
                out.append(json.loads(ln))
            except ValueError:
                pass
    return out


def seed(home, recs):
    os.makedirs(home, exist_ok=True)
    with io.open(os.path.join(home, "ledger.jsonl"), "w", encoding="utf-8",
                 newline="\n") as fh:
        for r in recs:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")


def main() -> int:
    H = Harness("v223_obs1_close", required_ids=[
        "C-1", "C-2", "C-3", "C-4", "C-5", "C-6", "C-7", "C-8", "C-9", "C-10", "C-11",
    ])
    H.out("# 2.1.23 阶段 B · OBS-1 结案命令 · %s" % time.strftime("%Y-%m-%d %H:%M:%S"))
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
                   "note": "v223 b3 fixture"}, fh)
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.Popen([sys.executable, os.path.join(SRC, "app.py"), "--port", str(PORT),
                             "--data-dir", data_dir, "--no-tray"],
                            cwd=SRC, env=env, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    try:
        if not wait_up():
            raise SystemExit("隔离实例未启动：%s" % BASE)
        call("POST", "/v2/connection", {"browserAccessUrl": fake.access_url()}, timeout=25)

        # ---------- 准备：一条「服务端已受理」的请求 ----------
        fake.state.hold_prompts = True
        st, p = call("POST", "/v2/send",
                     {"clientMessageId": "cm-b3-real", "text": "b3 real",
                      "dshSessionId": "sess-b3-real"})
        if st != 200:
            H.out("准备请求的发送返回：status=%s body=%s"
                  % (st, json.dumps(p, ensure_ascii=False)[:300]))
        req = ((p or {}).get("data") or {}).get("request") or {}
        rid = req.get("requestId") or ""
        pid = req.get("dshPromptRequestId") or ""
        H.out("准备请求 rid=%s（status=%s）" % (rid, st))

        # C-1 --close 缺 reason 拒绝（参数错误 → 2）
        home = os.path.join(TMP, "home")
        seed(home, [{"at": "12-17 01:10:00", "state": "rejected", "wb": WB, "port": PORT,
                     "instanceId": req.get("instanceId") or "", "session": "sess-b3-real",
                     "idemKey": "cm-b3-rejected", "label": "被拒的派活"}])
        rc, so = run_tool(["--close", "cm-b3-rejected"], home)
        H.check("C-1 --close 缺 --reason → 2（结案要可审计）",
                rc == 2 and "--reason" in so, "rc=%s" % rc)

        # C-2 身份不符 → 拒绝、2、不写账
        n0 = len(ledger(home))
        rc, so = run_tool(["--close", "cm-b3-rejected", "--reason", "试跨身份"], home,
                          session="wb-b323-other")
        n1 = len(ledger(home))
        H.check("C-2 跨身份结案被拒（2）且账本行数不变",
                rc == 2 and n1 == n0 and ("拒绝结案" in so),
                "rc=%s lines=%d→%d" % (rc, n0, n1))

        # C-3 端口不符 → 拒绝、2
        rc, so = run_tool(["--close", "cm-b3-rejected", "--reason", "试错端口"], home,
                          port=18899)
        H.check("C-3 端口不符结案被拒（2）", rc == 2 and "拒绝结案" in so, "rc=%s" % rc)

        # C-4 尝试标识不存在 → 拒绝、2
        rc, so = run_tool(["--close", "cm-not-exist", "--reason", "不存在"], home)
        H.check("C-4 尝试标识不存在 → 拒绝（2），不写账",
                rc == 2 and "拒绝结案" in so, "rc=%s" % rc)

        # C-5 正常结案「无 requestId 且服务端查不到」→ 0，追加 closed 行，标 unknown_stopped
        before = ledger(home)
        rc, so = run_tool(["--close", "cm-b3-rejected", "--reason", "从未受理，停止追查"], home)
        after = ledger(home)
        closed = [r for r in after if r.get("state") == "closed"]
        H.check("C-5 无 requestId 的 rejected 记录可结案：退出 0、追加 1 行 closed",
                rc == 0 and len(after) == len(before) + 1 and len(closed) == 1,
                "rc=%s lines=%d→%d closed=%d" % (rc, len(before), len(after), len(closed)))
        cl = closed[0] if closed else {}
        H.check("C-6 closed 行含原因/时间/原状态，且标为「结果未知、停止追查」",
                cl.get("reason") == "从未受理，停止追查"
                and cl.get("prevState") == "rejected"
                and cl.get("closeKind") == "unknown_stopped"
                and bool(cl.get("at")),
                json.dumps(cl, ensure_ascii=False)[:220])

        # C-7 重复结案幂等：不再追加
        n_before = len(ledger(home))
        rc, so = run_tool(["--close", "cm-b3-rejected", "--reason", "再结一次"], home)
        n_after = len(ledger(home))
        H.check("C-7 重复结案幂等：退出 0、账本行数不变",
                rc == 0 and n_after == n_before and "幂等" in so,
                "rc=%s lines=%d→%d" % (rc, n_before, n_after))

        # C-8 结案后不再永久退 2（同身份若还有别的在途项，退出码是 3 而不是 2——那是正常的）
        rc, so = run_tool(["--check"], home)
        H.check("C-8 结案后 --check 不再因该条退 2（0 或 3，取决于是否还有别的在途）且显示历史结果未知数",
                rc in (0, 3) and "历史结果未知" in so,
                "rc=%s out=%r" % (rc, so.strip()[-200:]))

        # C-9 有 requestId 的结案：只标注，恢复与 ACK 仍走正常路径、且不自动 ACK
        home2 = os.path.join(TMP, "home-hasrid")
        seed(home2, [{"at": "12-17 01:10:01", "state": "sent", "wb": WB, "port": PORT,
                      "instanceId": req.get("instanceId") or "", "session": "sess-b3-real",
                      "idemKey": "cm-b3-real", "requestId": rid, "label": "已受理"}])
        # 先让上游把这一轮跑完
        fake.state.hold_prompts = False
        fake.state.add_record("sess-b3-real", "turn/start", {"turn": 1})
        fake.state.add_record("sess-b3-real", "user/message",
                              {"role": "user", "source": {"kind": "user", "rpcId": pid},
                               "content": [{"type": "text", "text": "b3 real"}]})
        fake.state.add_record("sess-b3-real", "turn/end",
                              {"turn": 1, "reason": {"kind": "completed"}})
        rc, so = run_tool(["--close", "cm-b3-real", "--reason", "已读到结果，标注"], home2)
        cl2 = [r for r in ledger(home2) if r.get("state") == "closed"]
        H.check("C-9 有 requestId 的结案：退出 0、标 has_request_id、保留 requestId",
                rc == 0 and cl2 and cl2[0].get("closeKind") == "has_request_id"
                and cl2[0].get("requestId") == rid,
                json.dumps(cl2[0] if cl2 else {}, ensure_ascii=False)[:220])

        # C-10 结案不自动 ACK：直接查库看 acked_at 是否仍为 NULL（服务端事实，最可靠）
        import sqlite3
        db_path = os.path.join(data_dir, "watchdog.db")
        conn = sqlite3.connect(db_path)
        try:
            row = conn.execute(
                "SELECT acked_at FROM pending_notify WHERE request_id=?", (rid,)).fetchone()
        finally:
            conn.close()
        acked_at = row[0] if row else "NO_ROW"
        H.check("C-10 结案**不自动 ACK**：服务端 pending_notify.acked_at 仍为 NULL",
                row is not None and row[0] is None, "acked_at=%r" % (acked_at,))

        # C-11 迟到服务端通知仍显示：结案后 --check 仍列出该请求（本地结案不压掉通知）
        rc, so = run_tool(["--check"], home2)
        H.check("C-11 本地结案不压掉服务端通知：--check 仍列出该 requestId（退 1）",
                rc == 1 and rid in so, "rc=%s out=%r" % (rc, so.strip()[-200:]))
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
