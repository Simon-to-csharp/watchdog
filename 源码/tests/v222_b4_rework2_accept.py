# -*- coding: utf-8 -*-
"""2.1.22 阶段 B 第三次定向返工：B4-A / B4-B 失败用例与补测。

先按《阶段B-军师复审2.md》复现数据编写；修复前应看到 B4-A 错配第二轮成功、
B4-B 扫完后新增历史停滞、混合覆盖度误报 unavailable。
隔离端口：watchdog=18825 / fakeDsh=18834、18835；夹具目录
临时\\本次2.1.22-20261216\\v222-b4-rework2-fixture。
"""
from __future__ import annotations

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
TMP = os.path.join(ROOT, "临时", "本次2.1.22-20261216", "v222-b4-rework2-fixture")
FAKE_PORT = 18834
APP_PORT = 18825
APP_FAKE_PORT = 18835
BASE = "http://127.0.0.1:%d" % APP_PORT
LOG: list[str] = []
import sys as _sys_iso
import os as _os_iso
_HERE_ISO = _os_iso.path.dirname(_os_iso.path.abspath(__file__))
if _HERE_ISO not in _sys_iso.path:
    _sys_iso.path.insert(0, _HERE_ISO)
from _harness223 import Harness as _H223

RESULTS: list[tuple] = []
_H223_OBJ = _H223("iso_S14", expect_count=14)

os.environ["DSH_WATCHDOG_DATA"] = os.path.join(TMP, "direct-data")
os.makedirs(os.environ["DSH_WATCHDOG_DATA"], exist_ok=True)
sys.path.insert(0, SRC)

from src import auth as authx, errors, notifications, requests as reqs, service, store as st  # noqa: E402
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


def db_one(db_path: str, sql: str, args=()):
    conn = sqlite3.connect(db_path)
    try:
        conn.row_factory = sqlite3.Row
        row = conn.execute(sql, args).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def new_store(name: str, fake_port: int):
    data_dir = os.path.join(TMP, name)
    os.makedirs(data_dir, exist_ok=True)
    os.environ["DSH_WATCHDOG_DATA"] = data_dir
    authx.save("http://127.0.0.1:%d" % fake_port, "dsh-auth-fakefortest=x")
    db_path = os.path.join(data_dir, "watchdog.db")
    store = st.Store(path=db_path)
    inst = store.instance_upsert("fake@%d" % fake_port, "http://127.0.0.1:%d" % fake_port)
    return store, db_path, inst["instance_id"]


def new_request(store, wb: str, cm: str, instance_id: str, sid: str, prompt_id: str):
    r, _ = reqs.begin(store, wb, cm, "task-" + cm, instance_id, sid, "ws-1")
    rid = r["request_id"]
    reqs.mark_dispatching(store, rid, prompt_id, "")
    reqs.mark_accepted(store, rid)
    return rid


def add_target_turn(fake: FakeDsh, sid: str, pid: str, turn: int, kind: str = "completed"):
    fake.state.add_record(sid, "turn/start", {"turn": turn})
    fake.state.add_record(sid, "user/message",
                          {"role": "user", "source": {"kind": "user", "rpcId": pid},
                           "content": [{"type": "text", "text": "target"}]})
    if kind == "error":
        reason = {"kind": "error", "error": {"code": "E_FIRST", "message": "first failed"}}
    else:
        reason = {"kind": "completed"}
    fake.state.add_record(sid, "turn/end", {"turn": turn, "reason": reason})


def add_other_turn_start(fake: FakeDsh, sid: str, rpc_id: str, turn: int):
    fake.state.add_record(sid, "turn/start", {"turn": turn})
    fake.state.add_record(sid, "user/message",
                          {"role": "user", "source": {"kind": "user", "rpcId": rpc_id},
                           "content": [{"type": "text", "text": "other"}]})


def call_http(method: str, path: str, body=None, wb="wb-b4-http", timeout=30.0):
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


def wait_up(seconds=20.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            status, _ = call_http("GET", "/status", wb=None, timeout=2)
            if status == 200:
                return
        except Exception:  # noqa: BLE001
            time.sleep(0.25)
    raise SystemExit("隔离实例未启动：%s" % BASE)


def main() -> int:
    if os.path.isdir(TMP):
        shutil.rmtree(TMP, ignore_errors=True)
    os.makedirs(TMP, exist_ok=True)
    out("# 2.1.22 B4 定向返工回归 · %s" % time.strftime("%Y-%m-%d %H:%M:%S"))
    out("隔离端口：watchdog=%d / fakeDsh=%d,%d；目录=%s"
        % (APP_PORT, FAKE_PORT, APP_FAKE_PORT, TMP))

    # ================= B4-A：未知轮次不得匹配后续轮次 =================
    out("\n## B4-A 未知轮次错误配对")
    for label, first_kind, second_kind in (("失败后成功", "error", "completed"),
                                            ("成功后失败", "completed", "error")):
        fake = FakeDsh(port=FAKE_PORT)
        fake.start()
        store = None
        try:
            fake.state.page_limit = 100
            store, db_path, inst = new_store("b4a-" + ("ef" if first_kind == "error" else "fe"),
                                             FAKE_PORT)
            wb = "wb-b4a"
            sid = "sess-b4a"
            pid = "wd-b4a-target"
            rid = new_request(store, wb, "cm-b4a", inst, sid, pid)
            add_target_turn(fake, sid, pid, 1, first_kind)
            add_other_turn_start(fake, sid, "wd-b4a-other", 2)
            for i in range(795):
                fake.state.add_record(sid, "message", {"i": i})
            reason2 = ({"kind": "error", "error": {"code": "E_SECOND", "message": "second failed"}}
                       if second_kind == "error" else {"kind": "completed"})
            fake.state.add_record(sid, "turn/end", {"turn": 2, "reason": reason2})
            p1 = notifications.pending(store, wb, limit=100, observe=True,
                                       observe_limit=5, observe_budget_ms=3000)
            ev1 = reqs.evidence_get(store, rid) or {}
            try:
                notifications.ack(store, rid, wb)
                ack_blocked = False
            except errors.AppError as e:
                ack_blocked = e.http == 409 and e.code == errors.NOTIFICATION_NOT_READY
            check("B4A-1 %s 首批缺 turn/start：partial/pending/turn=None，不落终态且不可 ACK" % label,
                  p1["items"] == [] and p1["inflightCount"] == 1
                  and p1["observationCoverage"] == "partial"
                  and p1["allClear"] is False and ack_blocked
                  and reqs.get(store, rid)["outcome"] == "pending"
                  and ev1.get("turn") is None and ev1.get("turnEndSeq") is None,
                  "items=%s cov=%s allClear=%s ackBlocked=%s outcome=%s ev=%s"
                  % (len(p1["items"]), p1["observationCoverage"], p1["allClear"],
                     ack_blocked, reqs.get(store, rid)["outcome"],
                     {k: ev1.get(k) for k in ("turn", "turnStartSeq", "turnEndSeq")}))
            found = None
            for _ in range(4):
                pn = notifications.pending(store, wb, limit=100, observe=True,
                                           observe_limit=5, observe_budget_ms=3000)
                hit = [x for x in pn["items"] if x["requestId"] == rid]
                if hit:
                    found = hit[0]
                    break
            row = reqs.get(store, rid)
            ev = reqs.evidence_get(store, rid) or {}
            want_outcome = "failed" if first_kind == "error" else "completed"
            check("B4A-2 %s 最终必须配对第 1 轮（turn=1/start=1/end=3）且 outcome=%s"
                  % (label, want_outcome),
                  found is not None and row["outcome"] == want_outcome
                  and ev.get("turn") == 1 and ev.get("turnStartSeq") == 1
                  and ev.get("turnEndSeq") == 3
                  and ((ev.get("reason") or {}).get("kind") ==
                       ("error" if first_kind == "error" else "completed")),
                  "found=%s outcome=%s ev=%s"
                  % (bool(found), row["outcome"],
                     {k: ev.get(k) for k in ("turn", "turnStartSeq", "turnEndSeq", "reason")}))
            if first_kind == "error":
                check("B4A-3 第一轮失败详情保留（E_FIRST / first failed）",
                      row.get("failure_code") == "E_FIRST"
                      and "first failed" in (row.get("upstream_error") or ""),
                      "code=%s err=%s" % (row.get("failure_code"), row.get("upstream_error")))
            if found is not None:
                notifications.ack(store, rid, wb)
        finally:
            if store is not None:
                store.close()
            fake.stop()

    # ================= B4-B：旧扫描完成后新增大量事件仍可推进 =================
    out("\n## B4-B 旧扫描完成后新增大量事件")
    fake = FakeDsh(port=FAKE_PORT)
    fake.start()
    store = None
    try:
        fake.state.page_limit = 100
        store, db_path, inst = new_store("b4b", FAKE_PORT)
        wb = "wb-b4b"
        sid = "sess-b4b"
        pid = "wd-b4b-target"
        rid = new_request(store, wb, "cm-b4b", inst, sid, pid)
        fake.state.add_record(sid, "turn/start", {"turn": 1})
        fake.state.add_record(sid, "user/message",
                              {"role": "user", "source": {"kind": "user", "rpcId": pid},
                               "content": [{"type": "text", "text": "target"}]})
        notifications.pending(store, wb, limit=100, observe=True, observe_limit=5,
                              observe_budget_ms=3000)
        p2 = notifications.pending(store, wb, limit=100, observe=True, observe_limit=5,
                                   observe_budget_ms=3000)
        prog2 = db_one(db_path, "SELECT observe_before_seq, observe_scan_done FROM pending_notify "
                                "WHERE request_id=?", (rid,))
        check("B4B-1 仅 seq1..2 时扫完：partial/pending，进度 (NULL,1)，不假全清",
              p2["items"] == [] and p2["observationCoverage"] == "partial"
              and p2["allClear"] is False
              and reqs.get(store, rid)["outcome"] == "pending"
              and prog2["observe_before_seq"] is None and prog2["observe_scan_done"] == 1,
              "prog=%s cov=%s allClear=%s"
              % (prog2, p2["observationCoverage"], p2["allClear"]))
        # 追加本轮 completed + 1000 条普通事件
        fake.state.add_record(sid, "turn/end", {"turn": 1, "reason": {"kind": "completed"}})
        for i in range(1000):
            fake.state.add_record(sid, "message", {"i": i})
        calls_before = len(fake.state.event_calls)
        p3 = notifications.pending(store, wb, limit=100, observe=True, observe_limit=5,
                                   observe_budget_ms=3000)
        prog3 = db_one(db_path, "SELECT observe_before_seq, observe_scan_done FROM pending_notify "
                                "WHERE request_id=?", (rid,))
        calls3 = fake.state.event_calls[calls_before:]
        check("B4B-2 新增 1001 条后第一次查询：partial，不假全清，保存新的向前边界（不再恒 NULL,1）",
              p3["items"] == [] and p3["observationCoverage"] == "partial"
              and p3["allClear"] is False
              and prog3["observe_before_seq"] is not None and prog3["observe_scan_done"] == 0
              and bool(calls3) and calls3[0]["beforeSeq"] is None,
              "prog=%s cov=%s allClear=%s firstBefore=%s calls=%d"
              % (prog3, p3["observationCoverage"], p3["allClear"],
                 calls3[0]["beforeSeq"] if calls3 else None, len(calls3)))
        saved = prog3["observe_before_seq"]
        # 模拟重启后续扫
        store.close()
        store = st.Store(path=db_path)
        calls_before = len(fake.state.event_calls)
        p4 = notifications.pending(store, wb, limit=100, observe=True, observe_limit=5,
                                   observe_budget_ms=3000)
        calls4 = fake.state.event_calls[calls_before:]
        ev4 = reqs.evidence_get(store, rid) or {}
        row4 = reqs.get(store, rid)
        check("B4B-3 重启后从保存边界继续：找回 completed（turn=1/start=1/end=3），不重读尾页",
              any(x["requestId"] == rid and x["outcome"] == "completed" for x in p4["items"])
              and row4["outcome"] == "completed" and ev4.get("turn") == 1
              and ev4.get("turnStartSeq") == 1 and ev4.get("turnEndSeq") == 3
              and bool(calls4) and calls4[0]["beforeSeq"] == saved,
              "prog3=%s calls4First=%s outcome=%s ev=%s"
              % (saved, calls4[0]["beforeSeq"] if calls4 else None, row4["outcome"],
                 {k: ev4.get(k) for k in ("turn", "turnStartSeq", "turnEndSeq")}))
        if p4["items"]:
            a1 = notifications.ack(store, rid, wb)
            store.close()
            store = st.Store(path=db_path)
            p5 = notifications.pending(store, wb, limit=100, observe=False)
            a2 = notifications.ack(store, rid, wb)
            check("B4B-4 ACK 后重启不复活，重复 ACK 返回原 ackedAt",
                  p5["items"] == [] and a2["ackedAt"] == a1["ackedAt"]
                  and a2["alreadyAcked"] is True,
                  "items=%s acked=%s/%s" % (len(p5["items"]), a1["ackedAt"], a2["ackedAt"]))
    finally:
        if store is not None:
            store.close()
        fake.stop()

    # ================= B4-C：尚未见目标输入就先扫完，再新增目标 =================
    out("\n## B4-C 未见目标输入先扫完")
    fake = FakeDsh(port=FAKE_PORT)
    fake.start()
    store = None
    try:
        fake.state.page_limit = 100
        store, db_path, inst = new_store("b4c", FAKE_PORT)
        wb = "wb-b4c"
        sid = "sess-b4c"
        pid = "wd-b4c-target"
        rid = new_request(store, wb, "cm-b4c", inst, sid, pid)
        for i in range(50):
            fake.state.add_record(sid, "message", {"i": i})
        notifications.pending(store, wb, limit=100, observe=True, observe_limit=5,
                              observe_budget_ms=3000)
        p2 = notifications.pending(store, wb, limit=100, observe=True, observe_limit=5,
                                   observe_budget_ms=3000)
        prog2 = db_one(db_path, "SELECT observe_before_seq, observe_scan_done FROM pending_notify "
                                "WHERE request_id=?", (rid,))
        check("B4C-1 无目标输入扫完 50 条：partial，进度 (NULL,1)，不假全清",
              p2["items"] == [] and p2["observationCoverage"] == "partial"
              and p2["allClear"] is False
              and prog2["observe_before_seq"] is None and prog2["observe_scan_done"] == 1,
              "prog=%s cov=%s allClear=%s"
              % (prog2, p2["observationCoverage"], p2["allClear"]))
        add_target_turn(fake, sid, pid, 1, "completed")
        for i in range(1000):
            fake.state.add_record(sid, "message", {"i": i})
        p3 = notifications.pending(store, wb, limit=100, observe=True, observe_limit=5,
                                   observe_budget_ms=3000)
        prog3 = db_one(db_path, "SELECT observe_before_seq, observe_scan_done FROM pending_notify "
                                "WHERE request_id=?", (rid,))
        check("B4C-2 之后新增目标+1000 条：第一次查询保存新的向前边界，不假全清",
              p3["items"] == [] and p3["observationCoverage"] == "partial"
              and p3["allClear"] is False
              and prog3["observe_before_seq"] is not None and prog3["observe_scan_done"] == 0,
              "prog=%s allClear=%s" % (prog3, p3["allClear"]))
        saved3 = prog3["observe_before_seq"]
        store.close()
        store = st.Store(path=db_path)
        calls_before = len(fake.state.event_calls)
        p4 = notifications.pending(store, wb, limit=100, observe=True, observe_limit=5,
                                   observe_budget_ms=3000)
        calls4 = fake.state.event_calls[calls_before:]
        ev4 = reqs.evidence_get(store, rid) or {}
        check("B4C-3 重启后下一批首个 beforeSeq=保存边界，继续推进并找回 completed（turn=1/start=51/end=53）",
              any(x["requestId"] == rid and x["outcome"] == "completed" for x in p4["items"])
              and bool(calls4) and calls4[0]["beforeSeq"] == saved3
              and ev4.get("turn") == 1 and ev4.get("turnStartSeq") == 51
              and ev4.get("turnEndSeq") == 53,
              "saved=%s firstBefore=%s items=%s ev=%s"
              % (saved3, calls4[0]["beforeSeq"] if calls4 else None,
                 [x["requestId"] for x in p4["items"]],
                 {k: ev4.get(k) for k in ("turn", "turnStartSeq", "turnEndSeq")}))
    finally:
        if store is not None:
            store.close()
        fake.stop()

    # ================= 混合覆盖度：partial + unavailable 应报 partial =================
    out("\n## 混合观测覆盖度")
    store, db_path, inst = new_store("mixed", FAKE_PORT)
    try:
        wb = "wb-mixed"
        r1 = new_request(store, wb, "cm-mix-1", inst, "sess-mix-1", "wd-mix-1")
        r2 = new_request(store, wb, "cm-mix-2", inst, "sess-mix-2", "wd-mix-2")
        orig_observe = service.observe

        def fake_observe(store_arg, row, deadline=None):
            if row["request_id"] == r1:
                return {"evidence": None, "coverage": "partial"}
            raise errors.AppError(503, errors.DSH_OFFLINE, "offline")

        service.observe = fake_observe
        try:
            pm = notifications.pending(store, wb, limit=100, observe=True,
                                       observe_limit=5, observe_budget_ms=3000)
        finally:
            service.observe = orig_observe
        check("MIX-1 一项 partial + 一项 unavailable（无 complete）→ observationCoverage=partial",
              pm["observedCount"] == 2 and pm["observationCoverage"] == "partial"
              and pm["inflightCount"] == 2 and pm["allClear"] is False,
              "observed=%s coverage=%s inflight=%s allClear=%s"
              % (pm["observedCount"], pm["observationCoverage"], pm["inflightCount"],
                 pm["allClear"]))
    finally:
        store.close()

    # ================= 同幂等键异正文 409 =================
    out("\n## 同幂等键异正文 409")
    fake_app = FakeDsh(port=APP_FAKE_PORT)
    fake_app.start()
    proc = None
    app_dir = os.path.join(TMP, "app-data")
    try:
        os.makedirs(app_dir, exist_ok=True)
        with open(os.path.join(app_dir, "runtime.json"), "w", encoding="utf-8") as fh:
            json.dump({"port": APP_PORT, "apiVersion": "2", "protocolVersion": "2",
                       "note": "b4 rework2 fixture"}, fh)
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        proc = subprocess.Popen(
            _app_prefix() + [ "--port", str(APP_PORT),
             "--data-dir", app_dir, "--no-tray"], cwd=SRC, env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        wait_up()
        st_, _ = call_http("POST", "/v2/connection",
                           {"browserAccessUrl": fake_app.access_url()}, timeout=20)
        wb = "wb-b4-http"
        st1, p1 = call_http("POST", "/v2/send",
                            {"clientMessageId": "cm-conflict", "text": "body-A",
                             "dshSessionId": "sess-conflict"})
        rid1 = ((p1.get("data") or {}).get("request") or {}).get("requestId") or ""
        st2, p2 = call_http("POST", "/v2/send",
                            {"clientMessageId": "cm-conflict", "text": "body-B",
                             "dshSessionId": "sess-conflict"})
        err = (p2.get("error") or {})
        details = err.get("details") or {}
        app_db = os.path.join(app_dir, "watchdog.db")
        pn = db_one(app_db, "SELECT COUNT(*) c FROM pending_notify WHERE wb_session_id=?",
                    (wb,))
        accepted_a = sum(1 for a in fake_app.state.accepted if a.get("text") == "body-A")
        accepted_b = sum(1 for a in fake_app.state.accepted if a.get("text") == "body-B")
        st3, p3 = call_http("POST", "/v2/send",
                            {"clientMessageId": "cm-conflict", "text": "body-A",
                             "dshSessionId": "sess-conflict"})
        rid3 = ((p3.get("data") or {}).get("request") or {}).get("requestId") or ""
        check("CONFLICT-1 同身份同键异正文 409 IDEMPOTENCY_CONFLICT，原 requestId/通知数/上游次数不变",
              st1 == 200 and st2 == 409 and err.get("code") == "IDEMPOTENCY_CONFLICT"
              and details.get("requestId") == rid1 and bool(rid1)
              and pn is not None and pn["c"] == 1
              and accepted_a == 1 and accepted_b == 0
              and st3 == 200 and rid3 == rid1
              and ((p3.get("data") or {}).get("replayed") is True),
              "st=%s/%s/%s code=%s details=%s pn=%s accepted=%s/%s replayRid=%s"
              % (st1, st2, st3, err.get("code"), details, pn, accepted_a, accepted_b, rid3))
    finally:
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=10)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:
                    pass
        fake_app.stop()

    out("\n===== 结果 =====")
    passed = sum(1 for _, ok in RESULTS if ok)
    for name, ok in RESULTS:
        out(("PASS " if ok else "FAIL ") + name)
    out("合计：%d/%d 通过" % (passed, len(RESULTS)))
    log_path = os.path.join(TMP, "v222-b4-rework2-accept.log")
    with open(log_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(LOG))
    out("日志：%s" % log_path)
    _rc = _H223_OBJ.verdict()[0]
    if _rc == 0 and passed != len(RESULTS):
        _rc = 7
    return _rc


if __name__ == "__main__":
    sys.exit(main())
