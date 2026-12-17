# -*- coding: utf-8 -*-
"""2.1.23 R 缺陷：RED 反例（阶段 A 写，阶段 B 转绿）。

两个反例都指向 `dsh_read.pair_turn` 与 `service.observe` Phase 0 的配对逻辑：
  R-1  两端都无 turn 号时 `None == None` 被当成配对成功
  R-2  同轮 start=1、end=2、目标输入 admission=3（end 早于输入）仍落 completed

这两条**必须在阶段 A 表现为 RED（断言失败）**，阶段 B 修完后转绿。脚本用
「预期正确行为」的断言写法：现在跑会 FAIL，恰好证明缺陷存在。

运行（隔离，不碰现网）：
    <Python312> tests\\v223_r_pairing_red.py

隔离：watchdog=18861 / fakeDsh=18871；夹具在 临时\\本次2.1.23-20261217\\v223-r-fixture。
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
TMP = os.path.join(ROOT, "临时", "本次2.1.23-20261217", "v223-r-fixture")
PORT = 18861
FAKE_PORT = 18871
BASE = "http://127.0.0.1:%d" % PORT
WB = "wb-r223"
LOG: list = []
RESULTS: list = []
H = None  # 由 main() 赋值；ck() 复用它做 OBS-E2 统一裁定

sys.path.insert(0, SRC)
from tests.fake_dsh import FakeDsh  # noqa: E402
from tests._harness223 import Harness  # noqa: E402


def out(line=""):
    print(line)
    LOG.append(line)


def ck(name, cond, extra=""):
    """统一走 harness（OBS-E2）：有 FAIL 必非 0、缺必测项非 0、数量不符非 0。"""
    RESULTS.append((name, bool(cond)))
    return H.check(name, cond, extra)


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


def start_proc(data_dir):
    os.makedirs(data_dir, exist_ok=True)
    with io.open(os.path.join(data_dir, "runtime.json"), "w", encoding="utf-8",
                 newline="\n") as fh:
        json.dump({"port": PORT, "apiVersion": "2", "protocolVersion": "2",
                   "note": "v223 R fixture"}, fh)
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.Popen([sys.executable, os.path.join(SRC, "app.py"), "--port", str(PORT),
                             "--data-dir", data_dir, "--no-tray"],
                            cwd=SRC, env=env, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    if not wait_up():
        raise SystemExit("隔离实例未启动：%s" % BASE)
    return proc


def stop_proc(proc):
    if proc is None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=15)
    except Exception:  # noqa: BLE001
        try:
            proc.kill()
        except Exception:
            pass


def pending(wb=WB, q="limit=100&observe=1&observeLimit=20&observeBudgetMs=3000"):
    return call("GET", "/v2/notifications/pending?" + q, wb=wb)


def ack(rid, wb=WB):
    return call("POST", "/v2/notifications/%s/ack" % rid, {}, wb=wb)


def req_detail(rid, wb=WB):
    return call("GET", "/v2/requests/%s" % rid, wb=wb)


def main() -> int:
    global H
    # 12 项固定断言；阶段 A 期望其中 10 项 FAIL（RED）。B 阶段修完后应 12/12。
    H = Harness("v223_r_pairing_red", expect_count=12,
                required_ids=["R-1a", "R-1b", "R-1c", "R-1d", "R-1e", "R-1f",
                              "R-2a", "R-2b", "R-2c", "R-2d", "R-2e", "R-3a"])
    if os.path.isdir(TMP):
        # 夹具小，直接删（远低于 safe-delete 阈值）
        shutil.rmtree(TMP, ignore_errors=True)
    os.makedirs(TMP, exist_ok=True)
    out("# 2.1.23 R 缺陷 RED 反例 · %s" % time.strftime("%Y-%m-%d %H:%M:%S"))
    out("隔离端口：watchdog=%d / fakeDsh=%d；目录=%s" % (PORT, FAKE_PORT, TMP))

    fake = FakeDsh(port=FAKE_PORT)
    fake.start()
    data_dir = os.path.join(TMP, "data")
    proc = None
    try:
        proc = start_proc(data_dir)
        st, conn = call("POST", "/v2/connection",
                        {"browserAccessUrl": fake.access_url()}, timeout=25)
        out("连接假上游：status=%s（假上游，非真 DSH）" % st)

        # ================= R-1：两端都无 turn 号 =================
        out("\n## R-1 两端都无 turn 号（None == None）")
        fake.state.hold_prompts = True
        st, p = call("POST", "/v2/send",
                     {"clientMessageId": "cm-r1-no-turn", "text": "R1 no turn",
                      "dshSessionId": "sess-r1"})
        req = ((p or {}).get("data") or {}).get("request") or {}
        rid1 = req.get("requestId") or ""
        pid1 = req.get("dshPromptRequestId") or ""
        out("已派 requestId=%s promptId=%s" % (rid1, pid1))

        # 关键构造：turn/start 与 turn/end 都**不带 turn 字段**，目标输入夹在中间
        fake.state.add_record("sess-r1", "turn/start", {})
        fake.state.add_record("sess-r1", "user/message",
                              {"role": "user", "source": {"kind": "user", "rpcId": pid1},
                               "content": [{"type": "text", "text": "R1 no turn"}]})
        fake.state.add_record("sess-r1", "turn/end",
                              {"reason": {"kind": "completed"}})  # 无 turn 号
        fake.state.hold_prompts = False

        st, pend = pending()
        pdata = (pend or {}).get("data") or {}
        hit = [x for x in (pdata.get("items") or []) if x.get("requestId") == rid1]
        st_req, det = req_detail(rid1)
        row = (((det or {}).get("data") or {}).get("request") or {})
        ev = (((det or {}).get("data") or {}).get("evidence") or {})
        out("pending items=%d inflight=%s coverage=%s allClear=%s"
            % (len(pdata.get("items") or []), pdata.get("inflightCount"),
               pdata.get("observationCoverage"), pdata.get("allClear")))
        out("请求详情：outcome=%s evidence.turn=%r turnStartSeq=%r turnEndSeq=%r association=%r"
            % (row.get("outcome"), ev.get("turn"), ev.get("turnStartSeq"),
               ev.get("turnEndSeq"), ev.get("association")))
        st_ack, ackbody = ack(rid1)
        out("ACK 尝试：status=%s code=%s"
            % (st_ack, ((ackbody or {}).get("error") or {}).get("code")))

        # 期望（阶段 B 之后应成立）：不落终态、不可 ACK、覆盖度 partial
        ck("R-1a 两端无 turn 号时不得落终态（outcome 应仍为 pending）",
           row.get("outcome") == "pending", "outcome=%s" % row.get("outcome"))
        ck("R-1b 不得把 None==None 当配对成功（turnEndSeq 应为 None）",
           ev.get("turnEndSeq") is None, "turnEndSeq=%r" % ev.get("turnEndSeq"))
        ck("R-1c 该请求不得出现在待确认终态列表里",
           not hit, "hit=%s" % (hit[:1] if hit else []))
        ck("R-1d 未终态时 ACK 必须 409 NOTIFICATION_NOT_READY（或 404）",
           st_ack == 404 or (st_ack == 409
                             and ((ackbody or {}).get("error") or {}).get("code")
                             == "NOTIFICATION_NOT_READY"),
           "status=%s code=%s" % (st_ack, ((ackbody or {}).get("error") or {}).get("code")))
        ck("R-1e 覆盖度应为 partial（不准假冒完整）",
           pdata.get("observationCoverage") == "partial",
           pdata.get("observationCoverage"))
        ck("R-1f allClear 必须为 false",
           pdata.get("allClear") is False, pdata.get("allClear"))

        # ================= R-2：end 早于输入 =================
        out("\n## R-2 同轮 start=1、end=2、目标输入 admission=3（end 早于输入）")
        fake.state.hold_prompts = True
        st, p2 = call("POST", "/v2/send",
                      {"clientMessageId": "cm-r2-early-end", "text": "R2 early end",
                       "dshSessionId": "sess-r2"})
        req2 = ((p2 or {}).get("data") or {}).get("request") or {}
        rid2 = req2.get("requestId") or ""
        pid2 = req2.get("dshPromptRequestId") or ""
        out("已派 requestId=%s promptId=%s" % (rid2, pid2))

        # 关键构造：turn=1 的 start 与 end 都在目标输入之前（end.seq < admission.seq）
        fake.state.add_record("sess-r2", "turn/start", {"turn": 1})     # seq=1
        fake.state.add_record("sess-r2", "turn/end",
                              {"turn": 1, "reason": {"kind": "completed"}})  # seq=2（早于输入）
        fake.state.add_record("sess-r2", "user/message",
                              {"role": "user", "source": {"kind": "user", "rpcId": pid2},
                               "content": [{"type": "text", "text": "R2 early end"}]})  # seq=3
        fake.state.hold_prompts = False

        st, pend2 = pending()
        pdata2 = (pend2 or {}).get("data") or {}
        hit2 = [x for x in (pdata2.get("items") or []) if x.get("requestId") == rid2]
        st_req2, det2 = req_detail(rid2)
        row2 = (((det2 or {}).get("data") or {}).get("request") or {})
        ev2 = (((det2 or {}).get("data") or {}).get("evidence") or {})
        out("请求详情：outcome=%s admissionSeq=%r turn=%r turnStartSeq=%r turnEndSeq=%r"
            % (row2.get("outcome"), ev2.get("admissionSeq"), ev2.get("turn"),
               ev2.get("turnStartSeq"), ev2.get("turnEndSeq")))
        st_ack2, ackbody2 = ack(rid2)
        out("ACK 尝试：status=%s" % st_ack2)

        # 期望：end 早于输入 → 归属不清，不落终态
        ck("R-2a end 早于输入时不得落终态（outcome 应仍为 pending）",
           row2.get("outcome") == "pending", "outcome=%s" % row2.get("outcome"))
        ck("R-2b 不得把早于输入的 turn/end 当本轮结束（turnEndSeq 应为 None）",
           ev2.get("turnEndSeq") is None, "turnEndSeq=%r" % ev2.get("turnEndSeq"))
        ck("R-2c 该请求不得出现在待确认终态列表里",
           not hit2, "hit=%s" % (hit2[:1] if hit2 else []))
        ck("R-2d 未终态时 ACK 必须被拒（409/404）", st_ack2 in (404, 409),
           "status=%s" % st_ack2)
        ck("R-2e 覆盖度应为 partial",
           pdata2.get("observationCoverage") == "partial",
           pdata2.get("observationCoverage"))

        # ================= R-3：合法共享轮次不得被误伤（回归保护） =================
        out("\n## R-3 合法共享轮次（start < admission < end）必须仍能落 completed")
        fake.state.hold_prompts = True
        st, p3 = call("POST", "/v2/send",
                      {"clientMessageId": "cm-r3-legal", "text": "R3 legal shared",
                       "dshSessionId": "sess-r3"})
        req3 = ((p3 or {}).get("data") or {}).get("request") or {}
        rid3 = req3.get("requestId") or ""
        pid3 = req3.get("dshPromptRequestId") or ""
        fake.state.add_record("sess-r3", "turn/start", {"turn": 1})
        fake.state.add_record("sess-r3", "user/message",
                              {"role": "user", "source": {"kind": "user", "rpcId": pid3},
                               "content": [{"type": "text", "text": "R3 legal shared"}]})
        # 同轮第二条真人输入（共享轮次）
        fake.state.add_record("sess-r3", "user/message",
                              {"role": "user", "source": {"kind": "user", "rpcId": "other-r3"},
                               "content": [{"type": "text", "text": "another input"}]})
        fake.state.add_record("sess-r3", "turn/end",
                              {"turn": 1, "reason": {"kind": "completed"}})
        fake.state.hold_prompts = False
        st, pend3 = pending()
        items3 = ((pend3 or {}).get("data") or {}).get("items") or []
        hit3 = [x for x in items3 if x.get("requestId") == rid3]
        st_ack3, ab3 = ack(rid3)
        out("pending 命中=%s  ACK status=%s" % (bool(hit3), st_ack3))
        ck("R-3a 合法轮次（start<admission<end）仍应落 completed 并可 ACK",
           bool(hit3) and hit3[0].get("outcome") == "completed" and st_ack3 == 200,
           "hit=%s ack=%s" % (bool(hit3), st_ack3))
    finally:
        stop_proc(proc)
        fake.stop()

    out("\n===== 结果 =====")
    passed = sum(1 for _, ok in RESULTS if ok)
    failed = [n for n, ok in RESULTS if not ok]
    if failed:
        out("RED（缺陷存在的证据，阶段 B 需转绿）：")
        for n in failed:
            out("  · " + n)
    code = H.finish(TMP)
    out("阶段 A 预期：本套 RED（退出码 1）。B 阶段修完 R 后应 12/12、退出码 0。")
    return code


if __name__ == "__main__":
    sys.exit(main())
