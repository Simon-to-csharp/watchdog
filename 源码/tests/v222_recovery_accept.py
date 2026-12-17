# -*- coding: utf-8 -*-
"""2.1.22 阶段 A+B 恢复链验收（隔离 188xx，假 DSH 上游）。

覆盖：
  A. 受理后客户端消失 → 看门狗重启 → 同身份 pending 取回终态 → ACK 幂等
  B. 身份隔离、401/404/409/200 状态码、分页、在途观测公平轮转、上游不可达不假全清
  C. 失败结果可恢复、并发幂等同键只一次上游投递
  D. schema 5→6 迁移（现网只读旧库样例副本）、备份、幂等重启、迁移不批量弹旧终态
  E. requests.begin 与 pending_notify 同事务（触发器反证）
  F. OpenAPI 同步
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
TMP = os.path.join(os.path.dirname(SRC), "临时", "本次2.1.22-20261216", "v222-fixture")
OLD_SAMPLE = os.path.join(os.path.dirname(SRC), "临时", "本次2.1.22-20261216",
                          "阶段A基线", "old-schema5-sample.db")
PORT = 18822
MIG_PORT = 18823
FAKE_PORT = 18832
BASE = "http://127.0.0.1:%d" % PORT
MIG_BASE = "http://127.0.0.1:%d" % MIG_PORT
WB_A = "wb-222-A"
WB_B = "wb-222-B"
LOG: list[str] = []
import sys as _sys_iso
import os as _os_iso
_HERE_ISO = _os_iso.path.dirname(_os_iso.path.abspath(__file__))
if _HERE_ISO not in _sys_iso.path:
    _sys_iso.path.insert(0, _HERE_ISO)
from _harness223 import Harness as _H223

RESULTS: list[tuple] = []
_H223_OBJ = _H223("iso_S42", expect_count=42)

sys.path.insert(0, SRC)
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


def call(method: str, path: str, body=None, wb=WB_A, timeout: float = 30.0, base=None):
    url = (base or BASE) + path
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


def wait_up(base=BASE, seconds=20.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            status, _ = call("GET", "/status", wb=None, timeout=2, base=base)
            if status == 200:
                return
        except Exception:  # noqa: BLE001
            time.sleep(0.25)
    raise SystemExit("临时实例未在 %ss 内启动：%s" % (seconds, base))


def prewrite_runtime(data_dir: str, port: int) -> None:
    os.makedirs(data_dir, exist_ok=True)
    with open(os.path.join(data_dir, "runtime.json"), "w", encoding="utf-8") as fh:
        json.dump({"port": int(port), "apiVersion": "2", "protocolVersion": "2",
                   "note": "v222 recovery fixture"}, fh)


def start_proc(data_dir: str, port: int):
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    prewrite_runtime(data_dir, port)
    proc = subprocess.Popen(
        _app_prefix() + [
         "--port", str(port), "--data-dir", data_dir, "--no-tray"],
        cwd=SRC, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    wait_up(base="http://127.0.0.1:%d" % port)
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


def complete_prompt(fake: FakeDsh, sid: str, prompt_id: str, kind: str = "completed",
                    turn: int = 1, error_message: str = "") -> None:
    fake.state.add_record(sid, "turn/start", {"turn": turn})
    fake.state.add_record(sid, "user/message",
                          {"role": "user", "source": {"kind": "user", "rpcId": prompt_id},
                           "content": [{"type": "text", "text": "v222"}]})
    if kind == "error":
        reason = {"kind": "error", "error": {"code": "PI_AI_ERROR",
                                             "message": error_message or "402: insufficient"}}
    else:
        reason = {"kind": "completed"}
    fake.state.add_record(sid, "turn/end", {"turn": turn, "reason": reason})


def send_ok(sid: str, cm: str, text: str, wb: str = WB_A):
    st_, payload = call("POST", "/v2/send",
                        {"clientMessageId": cm, "text": text, "dshSessionId": sid}, wb=wb)
    d = (payload or {}).get("data") or {}
    req = d.get("request") or {}
    if st_ != 200 or not req.get("requestId"):
        out("  !! send failed: %s %s" % (st_, json.dumps(payload, ensure_ascii=False)[:400]))
    return st_, payload, req


def ack(rid: str, wb: str = WB_A):
    return call("POST", "/v2/notifications/%s/ack" % rid, {}, wb=wb)


def pending(wb: str = WB_A, query: str = ""):
    return call("GET", "/v2/notifications/pending" + (("?" + query) if query else ""), wb=wb)


def db_rows(db_path: str, sql: str, args=()):
    conn = sqlite3.connect(db_path)
    try:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def main() -> int:
    if os.path.isdir(TMP):
        shutil.rmtree(TMP, ignore_errors=True)
    os.makedirs(TMP, exist_ok=True)
    out("# 2.1.22 恢复链验收 · %s" % time.strftime("%Y-%m-%d %H:%M:%S"))
    out("隔离端口：watchdog=%d / migration=%d / fakeDsh=%d；目录=%s"
        % (PORT, MIG_PORT, FAKE_PORT, TMP))

    data_dir = os.path.join(TMP, "data")
    db_path = os.path.join(data_dir, "watchdog.db")
    fake = FakeDsh(port=FAKE_PORT)
    fake.start()
    out("假上游已起：127.0.0.1:%d（非真 DSH）" % FAKE_PORT)
    proc = None
    mig_proc = None
    try:
        # ---------- 0. 启动 + 连接假上游 ----------
        proc = start_proc(data_dir, PORT)
        status, meta = call("GET", "/status", wb=None)
        d = (meta or {}).get("data") or {}
        # 2.1.24：版本断言不再写死（旧断言写死 2.1.23，每升一版都会假红）；
        # 判据改为「/status 报的版本 == 源码 version.py」，端口仍必须精确等于 PORT。
        from src.version import VERSION as _SRC_VERSION
        check("S1 /status 版本与源码一致（%s）且 port=%d" % (_SRC_VERSION, PORT),
              status == 200 and d.get("version") == _SRC_VERSION and d.get("port") == PORT,
              "version=%s expect=%s port=%s"
              % (d.get("version"), _SRC_VERSION, d.get("port")))
        check("S2 schema=7", ((d.get("db") or {}).get("schema") == 7),
              "schema=%s" % ((d.get("db") or {}).get("schema")))
        st_, conn_out = call("POST", "/v2/connection",
                             {"browserAccessUrl": fake.access_url()}, timeout=20)
        check("S3 连接假上游成功", st_ == 200 and bool(((conn_out.get("data") or {}).get("instanceId"))),
              "status=%s" % st_)
        st_, oa = call("GET", "/openapi.json", wb=None)
        paths = set((oa or {}).get("paths") or {})
        schemas = set(((oa or {}).get("components") or {}).get("schemas") or {})
        check("S4 OpenAPI 含 pending/ack 路径与组件",
              st_ == 200 and "/v2/notifications/pending" in paths
              and "/v2/notifications/{requestId}/ack" in paths
              and {"PendingNotificationsData", "PendingNotificationItem",
                   "NotificationAckData"}.issubset(schemas),
              "paths=%s" % sorted(p for p in paths if "notifications" in p))

        # ---------- 1. 核心：受理后客户端消失 → 重启 → 同身份恢复 ----------
        out("\n## A. 受理后客户端消失 → 重启恢复")
        fake.state.hold_prompts = True
        st_, p, req = send_ok("sess-disappear", "cm-disappear", "disappear-task")
        rid = req.get("requestId") or ""
        check("A1 受理成功、outcome=pending、客户端不再等待",
              st_ == 200 and req.get("sendState") == "accepted" and req.get("outcome") == "pending",
              "rid=%s state=%s outcome=%s" % (rid, req.get("sendState"), req.get("outcome")))
        prompt_id = req.get("dshPromptRequestId") or ""
        complete_prompt(fake, "sess-disappear", prompt_id, "completed", 1)
        out("  （客户端进程/台账不存在；服务端已写终态事件，随后重启看门狗）")
        stop_proc(proc)
        proc = start_proc(data_dir, PORT)
        st_, pend = pending(WB_A)
        pd = (pend or {}).get("data") or {}
        items = pd.get("items") or []
        hit = [x for x in items if x.get("requestId") == rid]
        check("A2 重启后同身份 pending 取回 completed 结果",
              st_ == 200 and hit and hit[0].get("outcome") == "completed",
              "status=%s items=%s inflight=%s" % (st_, [x.get("requestId") for x in items],
                                                  pd.get("inflightCount")))
        check("A3 恢复项带结果定位与时间字段",
              bool(hit) and hit[0].get("clientMessageId") == "cm-disappear"
              and hit[0].get("dshSessionId") == "sess-disappear"
              and (hit[0].get("resultLocator") or {}).get("requestId") == rid
              and isinstance(hit[0].get("createdAt"), int),
              json.dumps(hit[0] if hit else {}, ensure_ascii=False)[:260])
        st_, a1 = ack(rid)
        ad1 = (a1 or {}).get("data") or {}
        check("A4 首次 ACK 200 并写 ackedAt",
              st_ == 200 and isinstance(ad1.get("ackedAt"), int)
              and ad1.get("alreadyAcked") is False,
              "status=%s ackedAt=%s" % (st_, ad1.get("ackedAt")))
        time.sleep(0.01)
        st_, a2 = ack(rid)
        ad2 = (a2 or {}).get("data") or {}
        check("A5 重复 ACK 200 且 ackedAt 不变",
              st_ == 200 and ad2.get("ackedAt") == ad1.get("ackedAt")
              and ad2.get("alreadyAcked") is True,
              "first=%s second=%s" % (ad1.get("ackedAt"), ad2.get("ackedAt")))
        st_, pend2 = pending(WB_A)
        items2 = ((pend2 or {}).get("data") or {}).get("items") or []
        check("A6 ACK 后 pending 不再返回该请求",
              st_ == 200 and all(x.get("requestId") != rid for x in items2),
              "items=%s" % [x.get("requestId") for x in items2])
        stop_proc(proc)
        proc = start_proc(data_dir, PORT)
        st_, pend_after_restart = pending(WB_A)
        items_ar = ((pend_after_restart or {}).get("data") or {}).get("items") or []
        st_, a3 = ack(rid)
        a3d = (a3 or {}).get("data") or {}
        check("A7 ACK 后重启仍不复活，重复 ACK 仍返回原 ackedAt",
              st_ == 200 and all(x.get("requestId") != rid for x in items_ar)
              and a3d.get("ackedAt") == ad1.get("ackedAt") and a3d.get("alreadyAcked") is True,
              "items=%s ackedAt=%s" % ([x.get("requestId") for x in items_ar],
                                        a3d.get("ackedAt")))

        # ---------- 2. 鉴权 / 隔离 / 状态码 ----------
        out("\n## B. 身份隔离与 ACK 状态码")
        st_, b_err = call("GET", "/v2/notifications/pending", wb=None)
        check("B1 pending 缺身份 401",
              st_ == 401 and ((b_err.get("error") or {}).get("code") == "CLIENT_AUTH_REQUIRED"),
              "status=%s code=%s" % (st_, (b_err.get("error") or {}).get("code")))
        st_, b_err = call("POST", "/v2/notifications/%s/ack" % rid, {}, wb=None)
        check("B2 ack 缺身份 401",
              st_ == 401 and ((b_err.get("error") or {}).get("code") == "CLIENT_AUTH_REQUIRED"),
              "status=%s code=%s" % (st_, (b_err.get("error") or {}).get("code")))
        st_, p_b = pending(WB_B)
        b_items = ((p_b or {}).get("data") or {}).get("items") or []
        check("B3 异身份 pending 看不到 A 的记录",
              st_ == 200 and all(x.get("requestId") != rid for x in b_items),
              "B_items=%s" % [x.get("requestId") for x in b_items])
        st_, b_err = ack(rid, wb=WB_B)
        check("B4 异主 ACK 404",
              st_ == 404 and ((b_err.get("error") or {}).get("code") == "REQUEST_NOT_FOUND"),
              "status=%s code=%s" % (st_, (b_err.get("error") or {}).get("code")))
        st_, b_err = ack("req-does-not-exist", wb=WB_A)
        check("B5 不存在 ACK 404",
              st_ == 404 and ((b_err.get("error") or {}).get("code") == "REQUEST_NOT_FOUND"),
              "status=%s code=%s" % (st_, (b_err.get("error") or {}).get("code")))

        # 未终态 409
        st_, p_inf, req_inf = send_ok("sess-inflight", "cm-inflight", "inflight-task")
        rid_inf = req_inf.get("requestId") or ""
        st_, b_err = ack(rid_inf)
        check("B6 未终态 ACK 409",
              st_ == 409 and ((b_err.get("error") or {}).get("code") == "NOTIFICATION_NOT_READY"),
              "status=%s code=%s" % (st_, (b_err.get("error") or {}).get("code")))
        st_, p_i = pending(WB_A)
        pd_i = (p_i or {}).get("data") or {}
        check("B7 在途项列在 inflightCount，items 不冒充终态",
              st_ == 200 and pd_i.get("inflightCount", 0) >= 1
              and all(x.get("requestId") != rid_inf for x in (pd_i.get("items") or [])),
              "inflight=%s coverage=%s" % (pd_i.get("inflightCount"),
                                           pd_i.get("observationCoverage")))
        complete_prompt(fake, "sess-inflight", req_inf.get("dshPromptRequestId") or "", "completed", 1)
        st_, p_i2 = pending(WB_A)
        items_i2 = ((p_i2 or {}).get("data") or {}).get("items") or []
        check("B8 在途项经 pending 观测后转终态并列出",
              any(x.get("requestId") == rid_inf and x.get("outcome") == "completed"
                  for x in items_i2), "items=%s" % [x.get("requestId") for x in items_i2])
        st_, _ = ack(rid_inf)
        check("B9 终态后 ACK 200", st_ == 200, "status=%s" % st_)

        # 迟到证据不覆盖已确认
        conn = sqlite3.connect(db_path)
        try:
            acked_before = conn.execute(
                "SELECT acked_at FROM pending_notify WHERE request_id=?", (rid_inf,)).fetchone()[0]
        finally:
            conn.close()
        from src import requests as reqs, store as stmod  # noqa: E402
        side = stmod.Store(path=db_path)
        try:
            reqs.evidence_upsert(side, rid_inf, 999, 9, 998, 1000,
                                 {"kind": "error", "error": {"code": "LATE",
                                                             "message": "late error"}}, "matched")
            side.conn.commit()
            row_req = reqs.get(side, rid_inf)
            ev_after = reqs.evidence_get(side, rid_inf)
            conn = sqlite3.connect(db_path)
            try:
                acked_after = conn.execute(
                    "SELECT acked_at FROM pending_notify WHERE request_id=?", (rid_inf,)).fetchone()[0]
            finally:
                conn.close()
        finally:
            side.close()
        check("B10 迟到证据不覆盖已确认 outcome/ackedAt/证据快照",
              row_req.get("outcome") == "completed" and acked_after == acked_before
              and ((ev_after or {}).get("reason") or {}).get("kind") == "completed",
              "outcome=%s acked=%s/%s evidence=%s"
              % (row_req.get("outcome"), acked_before, acked_after,
                 ((ev_after or {}).get("reason") or {}).get("kind")))
        st_, p_late = pending(WB_A)
        late_items = ((p_late or {}).get("data") or {}).get("items") or []
        check("B11 迟到事件不复活已确认通知",
              all(x.get("requestId") != rid_inf for x in late_items),
              "items=%s" % [x.get("requestId") for x in late_items])

        # ---------- 3. 失败结果 + 并发幂等 ----------
        out("\n## C. 失败结果与并发幂等")
        fake.state.hold_prompts = False
        st_, p_fail, req_fail = send_ok("sess-fail", "cm-fail", "FAIL402 v222")
        rid_fail = req_fail.get("requestId") or ""
        time.sleep(0.05)
        st_, p_f = pending(WB_A)
        fitems = ((p_f or {}).get("data") or {}).get("items") or []
        fhit = [x for x in fitems if x.get("requestId") == rid_fail]
        check("C1 失败终态可经 pending 恢复并带原因",
              bool(fhit) and fhit[0].get("outcome") == "failed"
              and bool(fhit[0].get("upstreamError")),
              "hit=%s" % json.dumps(fhit[0] if fhit else {}, ensure_ascii=False)[:300])
        if rid_fail:
            ack(rid_fail)

        fake.state.hold_prompts = False
        results_conc = []
        conc_errors = []
        barrier = threading.Barrier(2)

        def worker_send(tag):
            try:
                barrier.wait(timeout=5)
                results_conc.append((tag,) + send_ok("sess-conc", "cm-conc", "concurrent-same-body"))
            except Exception as e:  # noqa: BLE001
                conc_errors.append("%s:%s" % (tag, type(e).__name__))

        ts = [threading.Thread(target=worker_send, args=(i,)) for i in range(2)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        rids = {(r[3].get("requestId") or "") for r in results_conc}
        statuses = [r[1] for r in results_conc]
        replays = sorted(bool(((r[2] or {}).get("data") or {}).get("replayed"))
                         for r in results_conc)
        accepted_n = sum(1 for a in fake.state.accepted if a.get("text") == "concurrent-same-body")
        pn_rows = db_rows(db_path, "SELECT COUNT(*) c FROM pending_notify WHERE wb_session_id=? "
                                   "AND request_id IN (%s)" % ",".join("?" * len(rids)),
                          (WB_A,) + tuple(rids))
        check("C2 并发同幂等键+同正文：一个 requestId、一条通知、一次上游投递",
              not conc_errors and len(results_conc) == 2
              and statuses == [200, 200] and replays == [False, True]
              and len(rids) == 1 and "" not in rids and accepted_n == 1
              and bool(pn_rows) and pn_rows[0]["c"] == 1,
              "rids=%s statuses=%s replays=%s errors=%s accepted=%s notify=%s"
              % (rids, statuses, replays, conc_errors, accepted_n, pn_rows))

        # ---------- 4. 分页 ----------
        out("\n## D. 分页")
        page_rids = []
        for i in range(3):
            _, _, r = send_ok("sess-page-%d" % i, "cm-page-%d" % i, "page-task-%d" % i)
            page_rids.append(r.get("requestId") or "")
        time.sleep(0.05)
        # 先观测并确认所有已有项，只留这 3 个未确认
        st_, allp = pending(WB_A, "limit=100&observe=1&observeLimit=20")
        for it in ((allp or {}).get("data") or {}).get("items") or []:
            if it.get("requestId") not in page_rids:
                ack(it.get("requestId"))
        st_, pg1 = pending(WB_A, "limit=1")
        pd1 = (pg1 or {}).get("data") or {}
        cursor1 = pd1.get("nextCursor")
        check("D1 limit=1 返回 1 项且 hasMore/nextCursor",
              st_ == 200 and len(pd1.get("items") or []) == 1 and pd1.get("hasMore") is True
              and bool(cursor1), "items=%s hasMore=%s" % (pd1.get("items"), pd1.get("hasMore")))
        seen = [x.get("requestId") for x in (pd1.get("items") or [])]
        cur = cursor1
        for _ in range(5):
            if not cur:
                break
            st_, pgn = pending(WB_A, "limit=1&cursor=%s" % urllib.request.quote(cur))
            pdn = (pgn or {}).get("data") or {}
            seen.extend(x.get("requestId") for x in (pdn.get("items") or []))
            cur = pdn.get("nextCursor")
        check("D2 键集翻页无重复且覆盖 3 项",
              len(seen) == len(set(seen)) and set(page_rids).issubset(set(seen)),
              "seen=%s" % seen)
        for r in page_rids:
            ack(r)

        # ---------- 5. 公平轮转 + 上游不可达 ----------
        out("\n## E. 分批公平轮转与上游不可达")
        fake.state.hold_prompts = True
        rot = []
        for i in range(3):
            _, _, r = send_ok("sess-rot-%d" % i, "cm-rot-%d" % i, "rot-%d" % i)
            rot.append((r.get("requestId") or "", r.get("dshPromptRequestId") or "",
                        "sess-rot-%d" % i))
        for i in range(3):
            st_, pr = pending(WB_A, "observe=1&observeLimit=1&observeBudgetMs=2000&limit=100")
            pdr = (pr or {}).get("data") or {}
            check("E%d 单次 observeLimit=1 只尝试 1 项" % (i + 1),
                  st_ == 200 and pdr.get("observedCount") == 1,
                  "observed=%s coverage=%s" % (pdr.get("observedCount"),
                                               pdr.get("observationCoverage")))
        attempts = db_rows(db_path,
                           "SELECT request_id, observe_attempts FROM pending_notify "
                           "WHERE request_id IN (%s)" % ",".join("?" * len(rot)),
                           tuple(x[0] for x in rot))
        check("E4 三个在途项在 3 次调用内都被公平轮到",
              len(attempts) == 3 and all(int(x["observe_attempts"]) >= 1 for x in attempts),
              "attempts=%s" % attempts)
        # 完成三项，让观测转终态
        for ridx, prx, sidx in rot:
            complete_prompt(fake, sidx, prx, "completed", 1)
        st_, prall = pending(WB_A, "observe=1&observeLimit=10&limit=100")
        rall = ((prall or {}).get("data") or {}).get("items") or []
        got_rot = [x.get("requestId") for x in rall if x.get("requestId") in {r[0] for r in rot}]
        check("E5 三项观测后均转终态并返回",
              set(got_rot) == {r[0] for r in rot}, "got=%s" % got_rot)
        # 观测时限：慢上游时按预算返回，不无限等待
        _, _, r_budget = send_ok("sess-budget", "cm-budget", "budget-task")
        rid_budget = r_budget.get("requestId") or ""
        fake.state.delay_sec = 0.8
        calls_before = len(fake.state.calls)
        t0 = time.time()
        st_, pbudget = pending(WB_A, "observe=1&observeLimit=5&observeBudgetMs=200&limit=100")
        elapsed = time.time() - t0
        calls_delta = len(fake.state.calls) - calls_before
        pdb = (pbudget or {}).get("data") or {}
        check("E5b 观测受时间预算限制（慢上游 200ms 预算内返回且不假全清）",
              st_ == 200 and 0.05 <= elapsed < 0.7 and calls_delta == 1
              and pdb.get("observedCount") == 1
              and pdb.get("observationCoverage") in ("partial", "unavailable")
              and pdb.get("inflightCount", 0) >= 1 and pdb.get("allClear") is False,
              "elapsed=%.2fs callsDelta=%s observed=%s coverage=%s inflight=%s"
              % (elapsed, calls_delta, pdb.get("observedCount"),
                 pdb.get("observationCoverage"), pdb.get("inflightCount")))
        fake.state.delay_sec = 0.0
        complete_prompt(fake, "sess-budget", r_budget.get("dshPromptRequestId") or "", "completed", 1)
        st_, pbudget2 = pending(WB_A, "observe=1&observeLimit=5&limit=100")
        for it in ((pbudget2 or {}).get("data") or {}).get("items") or []:
            if it.get("requestId") == rid_budget:
                ack(rid_budget)

        # 留一项未确认终态 + 一项在途，停掉假上游
        keep_rid = rot[0][0]
        for r in got_rot:
            if r != keep_rid:
                ack(r)
        # 再发一项在途（用新会话）
        _, _, r_off = send_ok("sess-offline", "cm-offline", "offline-inflight")
        rid_off = r_off.get("requestId") or ""
        fake.stop()
        st_, poff = pending(WB_A, "observe=1&observeLimit=5&observeBudgetMs=2000&limit=100")
        pdoff = (poff or {}).get("data") or {}
        off_items = pdoff.get("items") or []
        check("E6 上游不可达仍列已知终态",
              st_ == 200 and any(x.get("requestId") == keep_rid for x in off_items),
              "status=%s items=%s" % (st_, [x.get("requestId") for x in off_items]))
        check("E7 上游不可达不假全清：inflight>0 且 coverage 非 complete/skipped",
              pdoff.get("inflightCount", 0) >= 1 and pdoff.get("allClear") is False
              and pdoff.get("observationCoverage") in ("partial", "unavailable"),
              "inflight=%s coverage=%s allClear=%s" % (pdoff.get("inflightCount"),
                                                       pdoff.get("observationCoverage"),
                                                       pdoff.get("allClear")))
        # 重启假上游，完成在途项，确认可继续推进（复用同端口）
        fake2 = FakeDsh(port=FAKE_PORT)
        fake2.start()
        fake = fake2
        # fake2 无旧会话事件，直接补当前在途请求事件
        complete_prompt(fake, "sess-offline", r_off.get("dshPromptRequestId") or "", "completed", 1)
        st_, pfin = pending(WB_A, "observe=1&observeLimit=5&limit=100")
        fin_items = ((pfin or {}).get("data") or {}).get("items") or []
        check("E8 上游恢复后可继续观测并取回在途项",
              any(x.get("requestId") == rid_off for x in fin_items),
              "items=%s" % [x.get("requestId") for x in fin_items])
        for it in fin_items:
            ack(it.get("requestId"))

        # ---------- 6. 同事务反证 ----------
        out("\n## F. requests.begin 与 pending_notify 同事务")
        rollback_db = os.path.join(TMP, "rollback-test.db")
        rstore = stmod.Store(path=rollback_db)
        try:
            rstore.conn.execute(
                "CREATE TRIGGER fail_pending BEFORE INSERT ON pending_notify "
                "WHEN NEW.wb_session_id='wb-rollback' "
                "BEGIN SELECT RAISE(ABORT,'pending insert boom'); END")
            rstore.conn.commit()
            raised = False
            err_text = ""
            try:
                reqs.begin(rstore, "wb-rollback", "cm-rb", "rollback", "inst-x",
                           "sess-x", "ws-x")
            except sqlite3.IntegrityError as e:
                raised = True
                err_text = str(e)
            cnt_req = rstore.conn.execute(
                "SELECT COUNT(*) FROM request WHERE wb_session_id='wb-rollback'").fetchone()[0]
            cnt_pn = rstore.conn.execute(
                "SELECT COUNT(*) FROM pending_notify WHERE wb_session_id='wb-rollback'").fetchone()[0]
            check("F1 pending_notify 插入失败时 request 同事务回滚",
                  raised and "pending insert boom" in err_text
                  and cnt_req == 0 and cnt_pn == 0,
                  "raised=%s err=%s req=%s pn=%s" % (raised, err_text, cnt_req, cnt_pn))
        finally:
            rstore.close()

        # ---------- 7. schema 5→6 迁移（旧库样例副本） ----------
        out("\n## G. schema 5→6 迁移（旧库样例副本）")
        mig_dir = os.path.join(TMP, "migration-data")
        os.makedirs(mig_dir, exist_ok=True)
        mig_db = os.path.join(mig_dir, "watchdog.db")
        shutil.copyfile(OLD_SAMPLE, mig_db)
        old_conn = sqlite3.connect(mig_db)
        try:
            old_counts = {
                "schema": old_conn.execute("SELECT value FROM schema_meta WHERE key='version'").fetchone()[0],
                "requests": old_conn.execute("SELECT COUNT(*) FROM request").fetchone()[0],
                "pending": old_conn.execute("SELECT COUNT(*) FROM request WHERE outcome='pending'").fetchone()[0],
                "terminal": old_conn.execute("SELECT COUNT(*) FROM request WHERE outcome IN ('completed','failed')").fetchone()[0],
                "revision": old_conn.execute("SELECT revision FROM config WHERE id=1").fetchone()[0],
            }
        finally:
            old_conn.close()
        mig_proc = start_proc(mig_dir, MIG_PORT)
        st_, mstatus = call("GET", "/status", wb=None, base=MIG_BASE)
        md = (mstatus or {}).get("data") or {}
        check("G1 旧库启动后 schema=7 且端口隔离 18823",
              st_ == 200 and ((md.get("db") or {}).get("schema") == 7) and md.get("port") == MIG_PORT,
              "schema=%s port=%s" % ((md.get("db") or {}).get("schema"), md.get("port")))
        mrows = db_rows(mig_db, "SELECT COUNT(*) c FROM request")
        pn_total = db_rows(mig_db, "SELECT COUNT(*) c FROM pending_notify")
        pn_term = db_rows(mig_db, "SELECT COUNT(*) c FROM pending_notify p JOIN request r "
                                  "ON r.request_id=p.request_id WHERE r.outcome IN ('completed','failed')")
        backups = os.listdir(os.path.join(mig_dir, "backups")) if os.path.isdir(os.path.join(mig_dir, "backups")) else []
        check("G2 旧数据保留：request 数/config revision 不变",
              mrows[0]["c"] == old_counts["requests"]
              and db_rows(mig_db, "SELECT revision FROM config WHERE id=1")[0]["revision"] == old_counts["revision"],
              "requests=%s/%s" % (mrows[0]["c"], old_counts["requests"]))
        check("G3 旧 pending 纳入追踪、既有终态不批量弹通知",
              pn_total[0]["c"] == old_counts["pending"] and pn_term[0]["c"] == 0,
              "pending_notify=%s old_pending=%s terminal_notified=%s"
              % (pn_total[0]["c"], old_counts["pending"], pn_term[0]["c"]))
        # 2.1.23（阶段 E）：schema 5 旧库直迁到 7，备份名随之变为 5-to-7。
        # 「迁移前必须有可读备份」这条实质断言不变，只改版本段字面。
        check("G4 迁移前备份存在（watchdog-schema-5-to-7-*）",
              any("watchdog-schema-5-to-7" in n for n in backups),
              "backups=%s" % backups[:5])
        # 重复启动幂等
        stop_proc(mig_proc)
        mig_proc = start_proc(mig_dir, MIG_PORT)
        st_, mstatus2 = call("GET", "/status", wb=None, base=MIG_BASE)
        pn_total2 = db_rows(mig_db, "SELECT COUNT(*) c FROM pending_notify")
        check("G5 重复启动幂等：schema=7 且通知数不翻倍",
              st_ == 200 and ((mstatus2.get("data") or {}).get("db") or {}).get("schema") == 7
              and pn_total2[0]["c"] == pn_total[0]["c"],
              "notify=%s->%s" % (pn_total[0]["c"], pn_total2[0]["c"]))

        # ---------- 8. 全清判定 ----------
        st_, pclear = pending(WB_B, "observe=0&limit=10")
        pdc = (pclear or {}).get("data") or {}
        check("H1 空身份且无在途：allClear=true",
              st_ == 200 and pdc.get("allClear") is True and pdc.get("inflightCount") == 0
              and (pdc.get("items") or []) == [],
              json.dumps(pdc, ensure_ascii=False)[:260])

    except Exception as e:  # noqa: BLE001
        out("EXCEPTION: %s: %s" % (type(e).__name__, e))
        import traceback
        out(traceback.format_exc())
    finally:
        stop_proc(mig_proc)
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
    log_path = os.path.join(TMP, "v222-recovery-accept.log")
    with open(log_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(LOG))
    out("日志：%s" % log_path)
    _rc = _H223_OBJ.verdict()[0]
    if _rc == 0 and passed != len(RESULTS):
        _rc = 7
    return _rc


if __name__ == "__main__":
    sys.exit(main())
