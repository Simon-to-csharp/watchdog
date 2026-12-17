# -*- coding: utf-8 -*-
"""2.1.22 阶段 B 返工回归：B1~B4 缺陷复现与修复验证。

隔离端口：watchdog=18824 / fakeDsh=18833；夹具目录在
临时\\本次2.1.22-20261216\\v222-rework-fixture。
原有 42 项验收由 tests/v222_recovery_accept.py 保留；本文件新增：
  R-B1 分页假全清（游标后确认后续项、游标前在途转终态、ACK 后首页清空）
  R-B2 证据/终态/ACK 原子一致（弱证据、失败终态、ACK 前后交错、重启）
  R-B3 共享连接事务隔离（跨线程 commit 阻断、登记中断+并发发送+上游零投递）
  R-B4 重启恢复（pending/dispatching/accepted）与长历史推进找回
  R-HTTP 身份隔离/省略请求体 ACK/不同请求并发无 500
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(SRC)
TMP = os.path.join(ROOT, "临时", "本次2.1.22-20261216", "v222-rework-fixture")
PORT = 18824
FAKE_PORT = 18833
BASE = "http://127.0.0.1:%d" % PORT
WB_A = "wb-rework-A"
WB_B = "wb-rework-B"
LOG: list[str] = []
import sys as _sys_iso
import os as _os_iso
_HERE_ISO = _os_iso.path.dirname(_os_iso.path.abspath(__file__))
if _HERE_ISO not in _sys_iso.path:
    _sys_iso.path.insert(0, _HERE_ISO)
from _harness223 import Harness as _H223

RESULTS: list[tuple] = []
_H223_OBJ = _H223("iso_S31", expect_count=31)

os.environ["DSH_WATCHDOG_DATA"] = os.path.join(TMP, "direct-data")
os.makedirs(os.environ["DSH_WATCHDOG_DATA"], exist_ok=True)
sys.path.insert(0, SRC)

from src import dsh_write, errors, notifications, requests as reqs, service, store as st  # noqa: E402
from tests.fake_dsh import FakeDsh  # noqa: E402


# ---------- 2.1.23 阶段 E · E-R1：被测对象可切到包内 exe ----------
# 设 DSH_E2E_EXE=<解包>/DSH看门狗/DSH看门狗.exe 时，同一套断言跑在打包态 exe 上
# （断言 id / 数量 / 期望值一字不改）；不设时仍是 `python app.py`（源码态）。
def _e2e_exe():
    p = (os.environ.get("DSH_E2E_EXE") or "").strip()
    return p if (p and os.path.isfile(p)) else ""


def _e2e_dispatch():
    p = (os.environ.get("DSH_E2E_DISPATCH") or "").strip()
    return p if (p and os.path.isfile(p)) else ""


def _app_prefix():
    """被测进程的**命令前缀**（列表首元素序列）。

    源码态：["<python>", "<SRC>/app.py"]
    包态  ：["<exe>"]
    """
    exe = _e2e_exe()
    if exe:
        return [exe]
    return [sys.executable, os.path.join(SRC, "app.py")]


def out(line: str = "") -> None:
    print(line)
    LOG.append(line)


def check(name: str, cond: bool, extra: str = "") -> None:
    try:
        _H223_OBJ.check(name, cond, extra)
    except Exception:
        pass
    RESULTS.append((name, bool(cond)))
    out(("  PASS " if cond else "  FAIL ") + name + (("  " + str(extra)) if extra else ""))


def call(method: str, path: str, body=None, wb=WB_A, timeout: float = 30.0):
    url = BASE + path
    data = None
    hdrs = {}
    if wb:
        hdrs["X-Wb-Session-Id"] = wb
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8", "replace"))
        except ValueError:
            return e.code, {}


def wait_up(seconds=20.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            status, _ = call("GET", "/status", wb=None, timeout=2)
            if status == 200:
                return
        except Exception:  # noqa: BLE001
            time.sleep(0.25)
    raise SystemExit("隔离实例未启动：%s" % BASE)


def prewrite_runtime(data_dir: str, port: int) -> None:
    os.makedirs(data_dir, exist_ok=True)
    with open(os.path.join(data_dir, "runtime.json"), "w", encoding="utf-8") as fh:
        json.dump({"port": int(port), "apiVersion": "2", "protocolVersion": "2",
                   "note": "v222 rework fixture"}, fh)


def start_proc(data_dir: str, port: int):
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    prewrite_runtime(data_dir, port)
    proc = subprocess.Popen(
        _app_prefix() + [
         "--port", str(port), "--data-dir", data_dir, "--no-tray"],
        cwd=SRC, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    wait_up()
    return proc


def stop_proc(proc):
    if proc is None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=10)
    except Exception:  # noqa: BLE001
        try:
            proc.kill()
            proc.wait(timeout=5)
        except Exception:
            pass


def db_rows(db_path: str, sql: str, args=()):
    conn = sqlite3.connect(db_path)
    try:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def make_request(store, wb: str, cm: str, outcome: str = "completed",
                 created_at: int | None = None):
    r, _ = reqs.begin(store, wb, cm, "text-" + cm, "inst-1", "sess-" + cm, "ws-1")
    rid = r["request_id"]
    reqs.mark_dispatching(store, rid, "wd-" + cm, "")
    reqs.mark_accepted(store, rid)
    if created_at is not None:
        with store.tx() as c:
            c.execute("UPDATE request SET created_at=? WHERE request_id=?", (created_at, rid))
            c.execute("UPDATE pending_notify SET created_at=? WHERE request_id=?",
                      (created_at, rid))
    if outcome == "completed":
        reqs.evidence_upsert(store, rid, 1, 1, 1, 2, {"kind": "completed"}, "matched")
    elif outcome == "failed":
        reqs.evidence_upsert(store, rid, 1, 1, 1, 2,
                             {"kind": "error", "error": {"code": "E_TEST", "message": "boom"}},
                             "matched")
    return rid


def complete_prompt(fake: FakeDsh, sid: str, prompt_id: str, kind: str = "completed",
                    turn: int = 1):
    fake.state.add_record(sid, "turn/start", {"turn": turn})
    fake.state.add_record(sid, "user/message",
                          {"role": "user", "source": {"kind": "user", "rpcId": prompt_id},
                           "content": [{"type": "text", "text": "rework"}]})
    if kind == "error":
        reason = {"kind": "error", "error": {"code": "PI_AI_ERROR", "message": "402: boom"}}
    else:
        reason = {"kind": "completed"}
    fake.state.add_record(sid, "turn/end", {"turn": turn, "reason": reason})


def send_ok(sid: str, cm: str, text: str, wb: str = WB_A):
    st_, payload = call("POST", "/v2/send",
                        {"clientMessageId": cm, "text": text, "dshSessionId": sid}, wb=wb)
    req = ((payload or {}).get("data") or {}).get("request") or {}
    return st_, payload, req


def main() -> int:
    if os.path.isdir(TMP):
        shutil.rmtree(TMP, ignore_errors=True)
    os.makedirs(TMP, exist_ok=True)
    os.environ["DSH_WATCHDOG_DATA"] = os.path.join(TMP, "direct-data")
    out("# 2.1.22 阶段 B 返工回归 · %s" % time.strftime("%Y-%m-%d %H:%M:%S"))
    out("隔离端口：watchdog=%d / fakeDsh=%d；目录=%s" % (PORT, FAKE_PORT, TMP))

    # ================= R-B1 分页假全清 =================
    out("\n## R-B1 分页全清判断")
    direct_db = os.path.join(TMP, "direct", "watchdog.db")
    os.makedirs(os.path.dirname(direct_db), exist_ok=True)
    store = st.Store(path=direct_db)
    try:
        wb = "wb-r-b1"
        r1 = make_request(store, wb, "b1-cm1", "completed", created_at=1000)
        r2 = make_request(store, wb, "b1-cm2", "completed", created_at=2000)
        p1 = notifications.pending(store, wb, limit=1, observe=False)
        cursor1 = p1.get("nextCursor")
        check("B1-1 第一页 limit=1：items 1 条、hasMore=true、unacked=2、allClear=false",
              len(p1["items"]) == 1 and p1["hasMore"] is True and p1["unackedCount"] == 2
              and p1["allClear"] is False and bool(cursor1),
              "items=%d hasMore=%s unacked=%s allClear=%s"
              % (len(p1["items"]), p1["hasMore"], p1["unackedCount"], p1["allClear"]))
        notifications.ack(store, r2, wb)  # 另一客户端确认后续项
        p2 = notifications.pending(store, wb, limit=1, cursor=cursor1, observe=False)
        check("B1-2 游标页 items=[]/hasMore=false/inflight=0 但 unacked=1：allClear=false",
              p2["items"] == [] and p2["hasMore"] is False and p2["inflightCount"] == 0
              and p2["unackedCount"] == 1 and p2["allClear"] is False,
              json.dumps({k: p2[k] for k in ("unackedCount", "inflightCount", "allClear",
                                             "hasMore")}, ensure_ascii=False))
        notifications.ack(store, r1, wb)
        p3 = notifications.pending(store, wb, limit=10, observe=False)
        check("B1-3 全部 ACK 后重新从首页查：allClear=true",
              p3["items"] == [] and p3["unackedCount"] == 0 and p3["allClear"] is True,
              "unacked=%s allClear=%s" % (p3["unackedCount"], p3["allClear"]))

        # 翻页期间游标之前的在途项转终态
        wb2 = "wb-r-b1-before-cursor"
        ra = make_request(store, wb2, "b1-ra", "completed", created_at=2000)
        rc = make_request(store, wb2, "b1-rc", "completed", created_at=3000)
        rb = make_request(store, wb2, "b1-rb", "pending", created_at=1000)
        pa1 = notifications.pending(store, wb2, limit=1, observe=False)
        cur_a = pa1.get("nextCursor")
        notifications.ack(store, rc, wb2)  # 另一客户端确认后续项
        reqs.evidence_upsert(store, rb, 1, 1, 1, 2, {"kind": "completed"}, "matched")
        pa2 = notifications.pending(store, wb2, limit=1, cursor=cur_a, observe=False)
        check("B1-4 游标之前的在途项转终态：游标页空但 unacked=2，allClear=false",
              bool(cur_a) and pa2["items"] == [] and pa2["hasMore"] is False
              and pa2["inflightCount"] == 0
              and pa2["unackedCount"] == 2 and pa2["allClear"] is False,
              json.dumps({k: pa2[k] for k in ("unackedCount", "inflightCount", "allClear",
                                             "hasMore")}, ensure_ascii=False))
        notifications.ack(store, ra, wb2)
        notifications.ack(store, rb, wb2)
        pa3 = notifications.pending(store, wb2, limit=10, observe=False)
        check("B1-5 ACK 两项后重新首页：unacked=0、allClear=true",
              pa3["items"] == [] and pa3["unackedCount"] == 0 and pa3["allClear"] is True,
              "unacked=%s allClear=%s" % (pa3["unackedCount"], pa3["allClear"]))

        # 并发 ACK 下 allClear 不变量
        wb3 = "wb-r-b1-race"
        race_rids = [make_request(store, wb3, "b1-race-%d" % i, "completed",
                                  created_at=3000 + i) for i in range(6)]
        stop_flag = threading.Event()
        inv_err = []

        def acker():
            for rid in race_rids:
                try:
                    notifications.ack(store, rid, wb3)
                except Exception as e:  # noqa: BLE001
                    inv_err.append("ack:%s" % type(e).__name__)
                time.sleep(0.005)

        th = threading.Thread(target=acker)
        th.start()
        for _ in range(30):
            p = notifications.pending(store, wb3, limit=2, observe=False)
            if p["allClear"] and p["unackedCount"] != 0:
                inv_err.append("allClear_with_unacked=%s" % p["unackedCount"])
            if p["unackedCount"] == 0 and not p["allClear"]:
                inv_err.append("not_allClear_when_empty")
            time.sleep(0.002)
        th.join(timeout=10)
        pfin = notifications.pending(store, wb3, limit=10, observe=False)
        check("B1-6 并发 ACK 下 allClear 与 unackedCount 始终一致，最终全清",
              not inv_err and pfin["unackedCount"] == 0 and pfin["allClear"] is True,
              "errors=%s final=%s" % (inv_err[:3], pfin["allClear"]))

        # ================= R-B2 证据/终态/ACK 原子一致 =================
        out("\n## R-B2 证据/终态/ACK 原子一致")
        wb4 = "wb-r-b2"
        rweak = make_request(store, wb4, "b2-weak", "pending")
        reqs.evidence_upsert(store, rweak, 10, 1, 10, 20, {"kind": "completed"}, "matched")
        ev_good = reqs.evidence_get(store, rweak)
        # 弱证据（缺 turnEndSeq/reason）
        reqs.evidence_upsert(store, rweak, 10, None, None, None, None, "unconfirmed")
        row_after_weak = reqs.get(store, rweak)
        ev_after_weak = reqs.evidence_get(store, rweak)
        check("B2-1 未 ACK 时弱证据不降级 completed，原证据保持",
              row_after_weak["outcome"] == "completed"
              and ev_after_weak["turnEndSeq"] == ev_good["turnEndSeq"]
              and (ev_after_weak.get("reason") or {}).get("kind") == "completed",
              "outcome=%s ev=%s" % (row_after_weak["outcome"],
                                    (ev_after_weak.get("reason") or {}).get("kind")))
        # 未 ACK 时 late error 也不翻案
        reqs.evidence_upsert(store, rweak, 99, 9, 99, 100,
                             {"kind": "error", "error": {"code": "LATE", "message": "late"}},
                             "matched")
        check("B2-2 未 ACK 终态不被 late error 翻案，证据不变",
              reqs.get(store, rweak)["outcome"] == "completed"
              and ((reqs.evidence_get(store, rweak).get("reason") or {}).get("kind") == "completed"),
              "outcome=%s" % reqs.get(store, rweak)["outcome"])
        # 未终态弱证据仍 pending
        rweak2 = make_request(store, wb4, "b2-weak2", "pending")
        reqs.evidence_upsert(store, rweak2, 1, None, None, None, None, "unconfirmed")
        check("B2-3 未终态只有弱证据时 outcome 仍 pending，ACK 409",
              reqs.get(store, rweak2)["outcome"] == "pending"
              and _expect_err(lambda: notifications.ack(store, rweak2, wb4),
                              errors.NOTIFICATION_NOT_READY, 409),
              "outcome=%s" % reqs.get(store, rweak2)["outcome"])

        # 失败终态
        rfail = make_request(store, wb4, "b2-fail", "failed")
        reqs.evidence_upsert(store, rfail, 1, 1, 1, None, None, "unconfirmed")
        row_fail = reqs.get(store, rfail)
        ev_fail = reqs.evidence_get(store, rfail)
        check("B2-4 失败终态不被弱/迟到证据改写，失败原因保留",
              row_fail["outcome"] == "failed" and row_fail["failure_code"] == "E_TEST"
              and (ev_fail.get("reason") or {}).get("kind") == "error",
              "outcome=%s code=%s ev=%s" % (row_fail["outcome"], row_fail["failure_code"],
                                            (ev_fail.get("reason") or {}).get("kind")))

        # ACK 后迟到证据 + 重启 + 重复 ACK
        rack = make_request(store, wb4, "b2-ack", "completed")
        ack1 = notifications.ack(store, rack, wb4)
        reqs.evidence_upsert(store, rack, 5, None, None, None, None, "unconfirmed")
        reqs.evidence_upsert(store, rack, 999, 9, 999, 1000,
                             {"kind": "error", "error": {"code": "LATE", "message": "late"}},
                             "matched")
        row_ack = reqs.get(store, rack)
        ev_ack = reqs.evidence_get(store, rack)
        ack2 = notifications.ack(store, rack, wb4)
        check("B2-5 ACK 后迟到弱/错证据不改写 outcome/证据/ackedAt，重复 ACK 200 原值",
              row_ack["outcome"] == "completed"
              and ((ev_ack.get("reason") or {}).get("kind") == "completed")
              and ack2["ackedAt"] == ack1["ackedAt"] and ack2["alreadyAcked"] is True,
              "acked=%s/%s outcome=%s" % (ack1["ackedAt"], ack2["ackedAt"], row_ack["outcome"]))
        store.close()
        store = st.Store(path=direct_db)
        row_re = reqs.get(store, rack)
        ack3 = notifications.ack(store, rack, wb4)
        check("B2-6 重启后已确认终态/ackedAt 保持一致，重复 ACK 200",
              row_re["outcome"] == "completed" and ack3["ackedAt"] == ack1["ackedAt"]
              and ack3["alreadyAcked"] is True,
              "outcome=%s acked=%s" % (row_re["outcome"], ack3["ackedAt"]))

        # ACK 与迟到证据并发交错（双线程屏障）
        race_errors = []
        for i in range(15):
            rr = make_request(store, wb4, "b2-race-%d" % i, "completed")
            barrier = threading.Barrier(2)

            def do_ack():
                try:
                    barrier.wait(timeout=5)
                    notifications.ack(store, rr, wb4)
                except Exception as e:  # noqa: BLE001
                    race_errors.append("ack:%s" % type(e).__name__)

            def do_late():
                try:
                    barrier.wait(timeout=5)
                    reqs.evidence_upsert(store, rr, 2, None, None, None, None, "unconfirmed")
                    reqs.evidence_upsert(store, rr, 99, 9, 99, 100,
                                         {"kind": "error", "error": {"code": "LATE",
                                                                     "message": "late"}},
                                         "matched")
                except Exception as e:  # noqa: BLE001
                    race_errors.append("late:%s" % type(e).__name__)

            t1 = threading.Thread(target=do_ack)
            t2 = threading.Thread(target=do_late)
            t1.start()
            t2.start()
            t1.join(timeout=10)
            t2.join(timeout=10)
            rrow = reqs.get(store, rr)
            rev = reqs.evidence_get(store, rr)
            arow = store.conn.execute(
                "SELECT acked_at FROM pending_notify WHERE request_id=?", (rr,)).fetchone()
            if (rrow["outcome"] != "completed" or arow["acked_at"] is None
                    or (rev.get("reason") or {}).get("kind") != "completed"):
                race_errors.append("bad-state:%s" % rr)
        check("B2-7 ACK 与迟到证据 15 轮并发交错：始终 outcome=completed/ackedAt 非空/证据 completed",
              not race_errors, "errors=%s" % race_errors[:3])

        # 未终态时 complete/weak 并发：最终必须是 completed
        race2_errors = []
        for i in range(10):
            rr = make_request(store, wb4, "b2-race2-%d" % i, "pending")
            barrier = threading.Barrier(2)

            def do_good():
                try:
                    barrier.wait(timeout=5)
                    reqs.evidence_upsert(store, rr, 10, 1, 10, 20, {"kind": "completed"}, "matched")
                except Exception as e:  # noqa: BLE001
                    race2_errors.append("good:%s" % type(e).__name__)

            def do_weak():
                try:
                    barrier.wait(timeout=5)
                    reqs.evidence_upsert(store, rr, 10, None, None, None, None, "unconfirmed")
                except Exception as e:  # noqa: BLE001
                    race2_errors.append("weak:%s" % type(e).__name__)

            t1 = threading.Thread(target=do_good)
            t2 = threading.Thread(target=do_weak)
            t1.start()
            t2.start()
            t1.join(timeout=10)
            t2.join(timeout=10)
            if reqs.get(store, rr)["outcome"] != "completed":
                race2_errors.append("not-completed:%s" % rr)
        check("B2-8 未终态 complete/weak 证据 10 轮并发：最终始终 completed",
              not race2_errors, "errors=%s" % race2_errors[:3])

        # ================= R-B3 共享连接事务隔离 =================
        out("\n## R-B3 共享连接事务隔离")
        b3_db = os.path.join(TMP, "direct", "b3.db")
        b3 = st.Store(path=b3_db)
        try:
            # 1) 跨线程 commit 不能提前结束另一线程事务
            entered = threading.Event()
            release = threading.Event()
            b_done = threading.Event()
            b3_errors = []

            def hold_tx():
                try:
                    with b3.tx() as c:
                        c.execute("INSERT INTO diagnostic_probe(probe_id,boot_id,created_at) "
                                  "VALUES('b3-tx','boot',?)", (st.now_ms(),))
                        entered.set()
                        release.wait(timeout=5)
                except Exception as e:  # noqa: BLE001
                    b3_errors.append("tx:%s:%s" % (type(e).__name__, e))

            def other_commit():
                try:
                    entered.wait(timeout=5)
                    b3.conn.commit()
                    b_done.set()
                except Exception as e:  # noqa: BLE001
                    b3_errors.append("commit:%s:%s" % (type(e).__name__, e))

            t1 = threading.Thread(target=hold_tx)
            t2 = threading.Thread(target=other_commit)
            t1.start()
            t2.start()
            entered.wait(timeout=5)
            time.sleep(0.15)
            blocked = not b_done.is_set() and b3._raw_conn.in_transaction
            release.set()
            t1.join(timeout=10)
            t2.join(timeout=10)
            probe = b3.conn.execute(
                "SELECT COUNT(*) FROM diagnostic_probe WHERE probe_id='b3-tx'").fetchone()[0]
            check("B3-1 事务持有期间跨线程 commit 被阻塞，事务不提前结束，提交后行存在",
                  blocked and b_done.is_set() and not b3_errors and probe == 1,
                  "blocked=%s done=%s errors=%s probe=%s"
                  % (blocked, b_done.is_set(), b3_errors, probe))

            # 2) 登记两次 INSERT 之间暂停；并发另一请求 send；通知插入失败 → 零半单/零上游
            b3.instance_upsert("b3-instance", "http://127.0.0.1:1")
            mid = threading.Event()
            release_mid = threading.Event()

            def pause_mid():
                mid.set()
                release_mid.wait(timeout=5)
                return 1

            b3._raw_conn.create_function("test_pause", 0, pause_mid)
            b3.conn.execute(
                "CREATE TRIGGER pause_request AFTER INSERT ON request "
                "WHEN NEW.wb_session_id='wb-b3-fail' BEGIN SELECT test_pause(); END")
            b3.conn.execute(
                "CREATE TRIGGER fail_pending BEFORE INSERT ON pending_notify "
                "WHEN NEW.wb_session_id='wb-b3-fail' "
                "BEGIN SELECT RAISE(ABORT,'pending insert boom'); END")
            b3.conn.commit()

            class DummyGateway:
                base_url = "http://127.0.0.1:1"

                def session_state(self, sid, timeout=None):
                    return {"cursor": 0, "active": True, "running": False,
                            "queue": [], "pendingInput": []}

                def session_list(self):
                    return []

            upstream_calls = []
            orig_gateway = service.gateway
            orig_dsh_send = dsh_write.send
            service.gateway = lambda store, instance_id=None: DummyGateway()

            def fake_send(gw, session_id, text, request_id=None, owner="", wait_ms=0,
                          envelope_rpc_id=None):
                upstream_calls.append((session_id, text))
                return {"requestId": request_id, "rpcId": "env-b3",
                        "accepted": True}

            dsh_write.send = fake_send
            a_err = []
            b_err = []
            b_finished = threading.Event()
            b_result = []

            def a_send():
                try:
                    service.send(b3, {"clientMessageId": "cm-b3-fail", "text": "fail",
                                      "dshSessionId": "sess-b3-fail"}, "wb-b3-fail")
                except Exception as e:  # noqa: BLE001
                    a_err.append(e)

            def b_send():
                try:
                    b_result.append(service.send(
                        b3, {"clientMessageId": "cm-b3-ok", "text": "ok",
                             "dshSessionId": "sess-b3-ok"}, "wb-b3-ok"))
                except Exception as e:  # noqa: BLE001
                    b_err.append(e)
                finally:
                    b_finished.set()

            ta = threading.Thread(target=a_send)
            tb = threading.Thread(target=b_send)
            ta.start()
            mid_ok = mid.wait(timeout=5)
            tb.start()
            time.sleep(0.15)
            b_blocked = not b_finished.is_set()
            release_mid.set()
            ta.join(timeout=10)
            tb.join(timeout=10)
            service.gateway = orig_gateway
            dsh_write.send = orig_dsh_send

            fail_req_n = b3.conn.execute(
                "SELECT COUNT(*) FROM request WHERE wb_session_id='wb-b3-fail'").fetchone()[0]
            fail_pn_n = b3.conn.execute(
                "SELECT COUNT(*) FROM pending_notify WHERE wb_session_id='wb-b3-fail'").fetchone()[0]
            ok_req = b3.conn.execute(
                "SELECT request_id, send_state, outcome FROM request "
                "WHERE wb_session_id='wb-b3-ok'").fetchone()
            ok_pn_n = b3.conn.execute(
                "SELECT COUNT(*) FROM pending_notify WHERE wb_session_id='wb-b3-ok'").fetchone()[0]
            a_specific = (len(a_err) == 1 and isinstance(a_err[0], sqlite3.IntegrityError)
                          and "pending insert boom" in str(a_err[0]))
            check("B3-2 登记中断交错另一请求发送：失败请求两表零行、上游零投递、另一请求完整成功",
                  mid_ok and b_blocked and a_specific and not b_err and len(b_result) == 1
                  and fail_req_n == 0 and fail_pn_n == 0
                  and ok_req is not None and ok_req["send_state"] == "accepted"
                  and ok_pn_n == 1 and len(upstream_calls) == 1
                  and upstream_calls[0] == ("sess-b3-ok", "ok"),
                  "mid=%s bBlocked=%s aErr=%s bErr=%s fail=%s/%s ok=%s pn=%s upstream=%s"
                  % (mid_ok, b_blocked, [type(x).__name__ for x in a_err], b_err,
                     fail_req_n, fail_pn_n, ok_req, ok_pn_n, upstream_calls))
        finally:
            b3.close()

        # ================= R-B4 重启恢复 =================
        out("\n## R-B4 重启恢复与长历史")
        rec_db = os.path.join(TMP, "direct", "recover.db")
        rec = st.Store(path=rec_db)
        try:
            # pending 遗留
            rp, _ = reqs.begin(rec, "wb-r-rec", "cm-pending", "pending", "inst-r", "sess-r", "ws-r")
            rp_id = rp["request_id"]
            # dispatching 遗留
            rd, _ = reqs.begin(rec, "wb-r-rec", "cm-dispatch", "dispatch", "inst-r", "sess-r2", "ws-r")
            rd_id = rd["request_id"]
            reqs.mark_dispatching(rec, rd_id, "wd-r-dispatch", "")
            # accepted 正常在途
            ra, _ = reqs.begin(rec, "wb-r-rec", "cm-accepted", "accepted", "inst-r", "sess-r3", "ws-r")
            ra_id = ra["request_id"]
            reqs.mark_dispatching(rec, ra_id, "wd-r-accepted", "")
            reqs.mark_accepted(rec, ra_id)
            recovered = reqs.recover_on_startup(rec)
            row_p = reqs.get(rec, rp_id)
            row_d = reqs.get(rec, rd_id)
            row_a = reqs.get(rec, ra_id)
            check("B4-1 重启恢复：pending→failed(DELIVERY_NOT_STARTED)，不自动重发",
                  row_p["send_state"] == "failed" and row_p["outcome"] == "failed"
                  and row_p["failure_code"] == errors.DELIVERY_NOT_STARTED
                  and "尚未开始投递" in (row_p["upstream_error"] or ""),
                  "state=%s outcome=%s code=%s err=%s"
                  % (row_p["send_state"], row_p["outcome"], row_p["failure_code"],
                     row_p["upstream_error"]))
            check("B4-2 dispatching→unknown/failed(DELIVERY_UNKNOWN)",
                  row_d["send_state"] == "unknown" and row_d["outcome"] == "failed"
                  and row_d["failure_code"] == errors.DELIVERY_UNKNOWN,
                  "state=%s outcome=%s code=%s"
                  % (row_d["send_state"], row_d["outcome"], row_d["failure_code"]))
            check("B4-3 accepted/outcome=pending 的正常在途不被误判失败",
                  row_a["send_state"] == "accepted" and row_a["outcome"] == "pending",
                  "state=%s outcome=%s" % (row_a["send_state"], row_a["outcome"]))
            plist = notifications.pending(rec, "wb-r-rec", limit=100, observe=False)
            ids = {x["requestId"] for x in plist["items"]}
            check("B4-4 重启遗留 pending/dispatching 均可经 pending 列出并可 ACK",
                  rp_id in ids and rd_id in ids and ra_id not in ids
                  and plist["inflightCount"] == 1
                  and notifications.ack(rec, rp_id, "wb-r-rec")["outcome"] == "failed"
                  and notifications.ack(rec, rd_id, "wb-r-rec")["outcome"] == "failed",
                  "ids=%s inflight=%s recovered=%s" % (sorted(ids), plist["inflightCount"], recovered))
        finally:
            rec.close()
    finally:
        store.close()

    # ================= HTTP 隔离实例：长历史 + 身份隔离 + 并发 =================
    out("\n## R-HTTP 隔离实例（18824 / 假上游 18833）")
    data_dir = os.path.join(TMP, "app-data")
    db_path = os.path.join(data_dir, "watchdog.db")
    fake = FakeDsh(port=FAKE_PORT)
    fake.start()
    proc = None
    try:
        proc = start_proc(data_dir, PORT)
        st_, status = call("GET", "/status", wb=None)
        check("H-1 隔离实例启动 schema=7 且 port=18824",
              st_ == 200 and ((status.get("data") or {}).get("db") or {}).get("schema") == 7
              and (status.get("data") or {}).get("port") == PORT,
              "status=%s" % st_)
        st_, conn_out = call("POST", "/v2/connection",
                             {"browserAccessUrl": fake.access_url()}, timeout=20)
        check("H-2 连接假上游成功", st_ == 200, "status=%s" % st_)

        # ---- 长历史：目标在首批 8 页之外 ----
        fake.state.hold_prompts = True
        fake.state.page_limit = 100
        st_, _, rlong = send_ok("sess-long", "cm-long", "long-task")
        rid_long = rlong.get("requestId") or ""
        prompt_long = rlong.get("dshPromptRequestId") or ""
        complete_prompt(fake, "sess-long", prompt_long, "completed", 1)
        for i in range(1000):
            fake.state.add_record("sess-long", "message", {"i": i})
        before_calls = len(fake.state.event_calls)
        st_, pl1 = call("GET", "/v2/notifications/pending?observe=1&observeLimit=5&"
                               "observeBudgetMs=3000&limit=100")
        pd1 = (pl1.get("data") or {})
        first_calls = fake.state.event_calls[before_calls:]
        saved_progress = db_rows(db_path, "SELECT observe_before_seq, observe_scan_done "
                                           "FROM pending_notify WHERE request_id=?", (rid_long,))
        check("H-3 首批回扫（8 页）未找到目标：items 空、coverage=partial、allClear=false，不报完整",
              st_ == 200 and all(x.get("requestId") != rid_long for x in (pd1.get("items") or []))
              and pd1.get("inflightCount") == 1 and pd1.get("allClear") is False
              and pd1.get("observationCoverage") == "partial"
              and len(first_calls) == 8
              and bool(saved_progress) and saved_progress[0]["observe_before_seq"] is not None
              and saved_progress[0]["observe_scan_done"] == 0,
              "coverage=%s calls=%s progress=%s" % (pd1.get("observationCoverage"),
                                                    len(first_calls), saved_progress))
        before_calls2 = len(fake.state.event_calls)
        st_, pl2 = call("GET", "/v2/notifications/pending?observe=1&observeLimit=5&"
                               "observeBudgetMs=3000&limit=100")
        pd2 = (pl2.get("data") or {})
        second_calls = fake.state.event_calls[before_calls2:]
        hit_long = [x for x in (pd2.get("items") or []) if x.get("requestId") == rid_long]
        check("H-4 第二次 pending 从上次边界继续（不重读尾页），最终找回 completed",
              st_ == 200 and bool(hit_long) and hit_long[0].get("outcome") == "completed"
              and pd2.get("inflightCount") == 0 and pd2.get("allClear") is False
              and bool(second_calls)
              and second_calls[0]["beforeSeq"] == saved_progress[0]["observe_before_seq"],
              "hit=%s secondFirstBefore=%s progress=%s"
              % (bool(hit_long), second_calls[0]["beforeSeq"] if second_calls else None,
                 saved_progress[0]["observe_before_seq"] if saved_progress else None))
        if hit_long:
            call("POST", "/v2/notifications/%s/ack" % rid_long, {}, wb=WB_A)

        # ---- 长轮次：user/message 在首批页外，turn/end 在另一侧（跨批推进） ----
        wb_le = "wb-rework-longend"
        fake.state.hold_prompts = True
        fake.state.page_limit = 100
        st_, _, rle = send_ok("sess-longend", "cm-longend", "longend-task", wb_le)
        rid_le = rle.get("requestId") or ""
        pid_le = rle.get("dshPromptRequestId") or ""
        fake.state.add_record("sess-longend", "turn/start", {"turn": 1})
        fake.state.add_record("sess-longend", "user/message",
                              {"role": "user", "source": {"kind": "user", "rpcId": pid_le},
                               "content": [{"type": "text", "text": "longend"}]})
        for i in range(1000):
            fake.state.add_record("sess-longend", "message", {"i": i})
        fake.state.add_record("sess-longend", "turn/end",
                              {"turn": 1, "reason": {"kind": "completed"}})
        le_found = False
        le_trace = []
        for attempt in range(5):
            st_, ple = call("GET", "/v2/notifications/pending?observe=1&observeLimit=5&"
                                   "observeBudgetMs=3000&limit=100", wb=wb_le)
            plde = (ple.get("data") or {})
            le_trace.append((plde.get("observationCoverage"),
                             [x.get("requestId") for x in (plde.get("items") or [])]))
            if any(x.get("requestId") == rid_le and x.get("outcome") == "completed"
                   for x in (plde.get("items") or [])):
                le_found = True
                break
        check("H-4b 长轮次（user 与 turn/end 跨批）多次 pending 推进，最终找回 completed",
              le_found and attempt >= 2 and len(le_trace) <= 5,
              "attempts=%s trace=%s" % (attempt + 1, le_trace))
        if le_found:
            call("POST", "/v2/notifications/%s/ack" % rid_le, {}, wb=wb_le)

        # ---- 身份隔离：A 有未确认终态+在途，B 也有自己的任务 ----
        fake.state.hold_prompts = False
        st_, _, ra_term = send_ok("sess-a-term", "cm-a-term", "A-term", WB_A)
        st_, _, rb_term = send_ok("sess-b-term", "cm-b-term", "B-term", WB_B)
        call("GET", "/v2/notifications/pending?observe=1&observeLimit=5&limit=100", wb=WB_A)
        call("GET", "/v2/notifications/pending?observe=1&observeLimit=5&limit=100", wb=WB_B)
        fake.state.hold_prompts = True
        st_, _, ra_inf = send_ok("sess-a-inf", "cm-a-inf", "A-inf", WB_A)
        st_, _, rb_inf = send_ok("sess-b-inf", "cm-b-inf", "B-inf", WB_B)
        rid_a_term = ra_term.get("requestId") or ""
        rid_b_term = rb_term.get("requestId") or ""
        rid_a_inf = ra_inf.get("requestId") or ""
        rid_b_inf = rb_inf.get("requestId") or ""
        att_before_rows = db_rows(db_path,
                                  "SELECT request_id, observe_attempts FROM pending_notify "
                                  "WHERE request_id IN (?,?,?,?)",
                                  (rid_a_term, rid_b_term, rid_a_inf, rid_b_inf))
        att_before = {r["request_id"]: r["observe_attempts"] for r in att_before_rows}
        st_, pa = call("GET", "/v2/notifications/pending?observe=1&observeLimit=1&limit=100",
                       wb=WB_A)
        after_a_rows = db_rows(db_path,
                               "SELECT request_id, observe_attempts FROM pending_notify "
                               "WHERE request_id IN (?,?)", (rid_b_term, rid_b_inf))
        att_after_a = {r["request_id"]: r["observe_attempts"] for r in after_a_rows}
        st_, pb = call("GET", "/v2/notifications/pending?observe=1&observeLimit=1&limit=100",
                       wb=WB_B)
        pda = pa.get("data") or {}
        pdb = pb.get("data") or {}
        a_ids = {x.get("requestId") for x in (pda.get("items") or [])}
        b_ids = {x.get("requestId") for x in (pdb.get("items") or [])}
        att_rows = db_rows(db_path,
                           "SELECT request_id, observe_attempts FROM pending_notify "
                           "WHERE request_id IN (?,?,?,?)",
                           (rid_a_term, rid_b_term, rid_a_inf, rid_b_inf))
        att = {r["request_id"]: r["observe_attempts"] for r in att_rows}
        check("H-5 双方各看各的 items/计数，观测次数互不影响",
              st_ == 200 and rid_a_term in a_ids and rid_b_term not in a_ids
              and rid_b_term in b_ids and rid_a_term not in b_ids
              and pda.get("unackedCount") == 2 and pda.get("inflightCount") == 1
              and pdb.get("unackedCount") == 2 and pdb.get("inflightCount") == 1
              and att.get(rid_a_inf) == att_before.get(rid_a_inf, 0) + 1
              and att.get(rid_b_inf) == att_before.get(rid_b_inf, 0) + 1
              and att.get(rid_a_term) == att_before.get(rid_a_term)
              and att.get(rid_b_term) == att_before.get(rid_b_term)
              and att_after_a.get(rid_b_inf) == att_before.get(rid_b_inf)
              and att_after_a.get(rid_b_term) == att_before.get(rid_b_term),
              "a=%s b=%s counts=%s/%s attempts=%s before=%s"
              % (sorted(a_ids), sorted(b_ids),
                 (pda.get("unackedCount"), pda.get("inflightCount")),
                 (pdb.get("unackedCount"), pdb.get("inflightCount")), att, att_before))

        # ACK 各状态码 + 省略请求体
        st_, e1 = call("GET", "/v2/notifications/pending", wb=None)
        st_, e2 = call("POST", "/v2/notifications/%s/ack" % rid_a_term, body=None, wb=None)
        check("H-6 缺身份 401 且错误码 CLIENT_AUTH_REQUIRED",
              e1.get("error", {}).get("code") == "CLIENT_AUTH_REQUIRED"
              and e2.get("error", {}).get("code") == "CLIENT_AUTH_REQUIRED",
              "codes=%s/%s" % (e1.get("error", {}).get("code"), e2.get("error", {}).get("code")))
        st_, e3 = call("POST", "/v2/notifications/%s/ack" % rid_a_term, body=None, wb=WB_B)
        st_, e4 = call("POST", "/v2/notifications/req-nope/ack", body=None, wb=WB_A)
        check("H-7 异主/不存在 404 REQUEST_NOT_FOUND",
              e3.get("error", {}).get("code") == "REQUEST_NOT_FOUND"
              and e4.get("error", {}).get("code") == "REQUEST_NOT_FOUND",
              "codes=%s/%s" % (e3.get("error", {}).get("code"), e4.get("error", {}).get("code")))
        st_, e5 = call("POST", "/v2/notifications/%s/ack" % rid_a_inf, body=None, wb=WB_A)
        check("H-8 未终态 409 NOTIFICATION_NOT_READY",
              st_ == 409 and e5.get("error", {}).get("code") == "NOTIFICATION_NOT_READY",
              "status=%s code=%s" % (st_, e5.get("error", {}).get("code")))
        st_, ack_ok = call("POST", "/v2/notifications/%s/ack" % rid_a_term,
                           body=None, wb=WB_A)
        ad = ack_ok.get("data") or {}
        st2, ack_again = call("POST", "/v2/notifications/%s/ack" % rid_a_term,
                              body=None, wb=WB_A)
        ad2 = ack_again.get("data") or {}
        check("H-9 省略请求体 ACK 成功，重复 ACK 200 返回原 ackedAt/alreadyAcked",
              st_ == 200 and st2 == 200 and ad.get("requestId") == rid_a_term
              and ad.get("outcome") == "completed" and isinstance(ad.get("ackedAt"), int)
              and ad.get("alreadyAcked") is False
              and ad2.get("ackedAt") == ad.get("ackedAt")
              and ad2.get("alreadyAcked") is True,
              "ack=%s again=%s" % (ad, ad2))

        # ---- 不同请求并发发送无 500/无半单 ----
        fake.state.hold_prompts = False
        conc_n = 8
        conc_res = []
        conc_err = []
        barrier = threading.Barrier(conc_n)

        def worker(i):
            try:
                barrier.wait(timeout=5)
                conc_res.append(send_ok("sess-http-conc-%d" % i, "cm-http-conc-%d" % i,
                                        "http-conc-%d" % i, "wb-rework-conc"))
            except Exception as e:  # noqa: BLE001
                conc_err.append(type(e).__name__)

        ts = [threading.Thread(target=worker, args=(i,)) for i in range(conc_n)]
        [t.start() for t in ts]
        [t.join(timeout=15) for t in ts]
        rids_conc = {r[2].get("requestId") or "" for r in conc_res}
        sts_conc = [r[0] for r in conc_res]
        pn_conc = db_rows(db_path,
                          "SELECT COUNT(*) c FROM pending_notify WHERE wb_session_id=? "
                          "AND request_id IN (%s)" % ",".join("?" * len(rids_conc)),
                          ("wb-rework-conc",) + tuple(rids_conc))
        check("H-10 8 个不同请求并发发送：全部 200、8 个 requestId、8 条通知、无 500/异常",
              not conc_err and len(conc_res) == conc_n and all(s == 200 for s in sts_conc)
              and len(rids_conc) == conc_n and "" not in rids_conc
              and bool(pn_conc) and pn_conc[0]["c"] == conc_n,
              "n=%s statuses=%s pn=%s errors=%s" % (len(conc_res), set(sts_conc),
                                                    pn_conc, conc_err))
    except Exception as e:  # noqa: BLE001
        out("EXCEPTION: %s: %s" % (type(e).__name__, e))
        import traceback
        out(traceback.format_exc())
    finally:
        stop_proc(proc)
        try:
            fake.stop()
        except Exception:
            pass

    out("\n===== 结果 =====")
    passed = sum(1 for _, ok in RESULTS if ok)
    for name, ok in RESULTS:
        out(("PASS " if ok else "FAIL ") + name)
    out("合计：%d/%d 通过" % (passed, len(RESULTS)))
    log_path = os.path.join(TMP, "v222-rework-accept.log")
    with open(log_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(LOG))
    out("日志：%s" % log_path)
    _rc = _H223_OBJ.verdict()[0]
    if _rc == 0 and passed != len(RESULTS):
        _rc = 7
    return _rc


def _expect_err(fn, code: str, http: int) -> bool:
    try:
        fn()
        return False
    except errors.AppError as e:
        return e.code == code and e.http == http


if __name__ == "__main__":
    sys.exit(main())
