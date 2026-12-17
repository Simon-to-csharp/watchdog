# -*- coding: utf-8 -*-
"""2.1.23 阶段 D · #14 增量观测 + schema 7 验收（OBS-1~26）。

隔离：watchdog=18870 / fakeDsh=18880；夹具 临时\\本次2.1.23-20261217\\v223-d-obs。
覆盖：
  D1 冷热页数对照（热增量只用增量页）
  D2 逐字段全量基准一致（与独立参考实现比对）
  D3 轨迹：固定 H / 重叠去重 / seq 跳号不算缺页 / OBS-9 四类不得 complete
  D4 断页 → partial 不提交 → 重启续扫 → 完整提交且计数与基准一致
  D5 空增量不改计数/字节/首尾/阶段
  D6 旧行受限校准（未完成 partial 保留旧值 / 完成替换 / warning_stage 不重置）
  D7 启动与只读 GET 不拉上游；observe=0 与 /v2/send 不隐式拉取
  D8 通知 observationCoverage 不受用量 coverage 影响
  D9 schema 7 迁移（备份/全列/索引/逐项比对）
  D10 迁移中断再启（事务未提交 / 半截态）
  D11 空库直接 7 / 重复启动幂等 / 已是 7 不重复备份
"""
from __future__ import annotations

import hashlib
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
TMP = os.path.join(ROOT, "临时", "本次2.1.23-20261217", "v223-d-obs")
OLD_SAMPLE = os.path.join(ROOT, "临时", "本次2.1.23-20261217",
                          "old-schema6-sample", "old-schema6-sample.db")
PORT = 18870
FAKE_PORT = 18880
BASE = "http://127.0.0.1:%d" % PORT
WB = "wb-d223"

sys.path.insert(0, SRC)
from tests.fake_dsh import FakeDsh  # noqa: E402
from tests._harness223 import Harness  # noqa: E402


def call(method, path, body=None, wb=WB, timeout=90.0, base=None):
    target = (base or BASE) + path
    data = None
    hdrs = {}
    if wb:
        hdrs["X-Wb-Session-Id"] = wb
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(target, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8", "replace"))
        except ValueError:
            return e.code, {}
    except Exception as exc:  # noqa: BLE001
        return -1, {"error": {"code": "CONN_FAIL", "message": str(exc)}}


def wait_up(seconds=70.0, base=None):
    target = base or BASE
    deadline = time.time() + seconds
    while time.time() < deadline:
        if call("GET", "/status", wb=None, timeout=2, base=target)[0] == 200:
            return True
        time.sleep(0.4)
    return False


def start_proc(data_dir, port=PORT):
    os.makedirs(data_dir, exist_ok=True)
    with io.open(os.path.join(data_dir, "runtime.json"), "w", encoding="utf-8",
                 newline="\n") as fh:
        json.dump({"port": port, "apiVersion": "2", "protocolVersion": "2",
                   "note": "v223 d obs"}, fh)
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    # 关键：本测试为了「进程内直调 observe_incremental」把 DSH_WATCHDOG_DATA 指向了主 data 目录。
    # 子进程若继承它，会与 --data-dir 打架（played out as：实例日志说 schema 7，但目标目录的库仍是 6）。
    # 这里显式去掉，让子进程只按 --data-dir 定位。
    env.pop("DSH_WATCHDOG_DATA", None)
    proc = subprocess.Popen([sys.executable, os.path.join(SRC, "app.py"),
                             "--port", str(port), "--data-dir", data_dir, "--no-tray"],
                            cwd=SRC, env=env, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    if not wait_up(base="http://127.0.0.1:%d" % port):
        raise SystemExit("隔离实例未启动：http://127.0.0.1:%d" % port)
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
            proc.wait(timeout=8)
        except Exception:
            pass
    # 多等一会儿让 OS 释放文件句柄：紧接着做 wal_checkpoint 时句柄没放干净会失败，
    # 表现为「实例说 schema=7、磁盘上仍是 6」（D9 反复 FAIL 的真正原因）。
    for _ in range(20):
        if proc.poll() is not None:
            break
        time.sleep(0.2)
    time.sleep(0.8)


def _open_ro(path):
    """只读打开，并把 WAL 一起纳入（2.1.22 阶段 E 的教训：只看主文件会读到旧数据）。"""
    conn = sqlite3.connect("file:%s?mode=ro" % path.replace("\\", "/"), uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def checkpoint(db_path, attempts: int = 5) -> bool:
    """把 WAL 合并进主文件，便于「进程已停」之后用只读连接读到最新状态。

    只在**实例已停**的情况下调用（此时没有其它写者，checkpoint 安全）。
    实例刚停时文件句柄可能还没完全释放，所以重试几次；失败会打印出来（不静默吞掉）。
    """
    last = None
    for i in range(attempts):
        try:
            c = sqlite3.connect(db_path, timeout=5)
            try:
                c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                c.commit()
            finally:
                c.close()
            return True
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(0.5)
    print("  [warn] checkpoint 失败（第 %d 次）：%s: %s"
          % (attempts, type(last).__name__, last))
    return False


def usage_get(db_path, sid, inst=None):
    conn = sqlite3.connect("file:%s?mode=ro" % db_path.replace("\\", "/"), uri=True)
    try:
        conn.row_factory = sqlite3.Row
        if inst:
            row = conn.execute(
                "SELECT * FROM session_usage WHERE instance_id=? AND dsh_session_id=?",
                (inst, sid)).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM session_usage WHERE dsh_session_id=?", (sid,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def progress_get(db_path, sid):
    conn = sqlite3.connect("file:%s?mode=ro" % db_path.replace("\\", "/"), uri=True)
    try:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM usage_observe_progress WHERE dsh_session_id=?", (sid,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def reference_totals(fake, sid, lo=None, hi=None):
    """独立参考实现：直接遍历假上游的事件表，按同一口径算「应得的总量」。

    与产品实现无共享代码（不复用 usage.py），是真正的对照基准。
    """
    events = []
    for rec in fake.state.events.get(sid) or []:
        ev = rec.get("event") or {}
        seq = ev.get("seq")
        if not isinstance(seq, int):
            continue
        if lo is not None and seq <= lo:
            continue
        if hi is not None and seq > hi:
            continue
        events.append(ev)
    n = len(events)
    b = sum(len(json.dumps(e, ensure_ascii=False).encode("utf-8")) for e in events)
    turns = sum(1 for e in events if e.get("type") == "turn/start")
    times = [e.get("time") for e in events if isinstance(e.get("time"), int)]
    return {"eventCount": n, "payloadBytes": b, "turnCount": turns,
            "firstEventAt": min(times) if times else None,
            "lastEventAt": max(times) if times else None,
            "maxSeq": max([e["seq"] for e in events]) if events else None}


def seed_session(fake, sid, count, start_seq=1):
    """往假上游灌 count 条事件（含周期性 turn/start）。返回最后 seq。"""
    last = start_seq - 1
    for i in range(count):
        if i % 5 == 0:
            fake.state.add_record(sid, "turn/start", {"turn": i // 5 + 1})
        else:
            fake.state.add_record(sid, "message",
                                  {"message": {"role": "assistant",
                                               "content": [{"type": "text",
                                                            "text": "第 %d 条" % i}]}})
        last = fake.state.sessions[sid]["cursor"]
    return last


def main() -> int:
    H = Harness("v223_d_obs", required_ids=[
        "D1-1", "D1-2", "D2-1", "D2-2", "D3-1", "D3-2", "D3-3",
        "D4-1", "D4-2", "D4-3", "D5-1", "D6-1", "D6-2", "D6-3",
        "D7-1", "D7-2", "D7-3", "D8-1",
        # D-B1/D-B2/D-B3 返工新增
        "D12-1", "D12-2", "D12-3",
        "D13-1", "D13-2", "D13-3",
        "D14-1", "D14-2", "D14-3",
        # D-B4/D-B5 返工 2 新增
        "D15-0", "D15-1", "D15-2",
        "D16-0", "D16-1", "D16-2",
        # 军师专项复审 D-1~D-4 新增
        "D17-0", "D17-1", "D17-2", "D17-3", "D17-4", "D17-5",
        "D18-1", "D18-2", "D18-3", "D18-4",
        "D19-1", "D19-2", "D19-3",
        "D20-1", "D20-2",
        "D21", "D22", "D23", "D24-1", "D24-2", "D25", "D25b",
        "D26-1", "D26-2", "D26-3", "D26-4", "D26-5", "D26-6", "D26-7",
        "D26-8", "D26-9",
        # D-B7 返工 4：重建中标记与换代同事务
        "D27-1", "D27-2", "D27-2b", "D27-3", "D27-4", "D27-5",
        "D9-0", "D9-0b", "D9-1", "D9-2", "D9-2b", "D9-3", "D9-3b", "D9-4",
        "D10-1", "D10-2", "D11-1", "D11-2", "D11-3",
    ])
    H.out("# 2.1.23 阶段 D · 增量观测 + schema 7 · %s"
          % time.strftime("%Y-%m-%d %H:%M:%S"))
    if os.path.isdir(TMP):
        shutil.rmtree(TMP, ignore_errors=True)
    os.makedirs(TMP, exist_ok=True)
    data_dir = os.path.join(TMP, "data")
    db_path = os.path.join(data_dir, "watchdog.db")
    # 进程内直调 usage/store 时，authx.cookie() 与 paths.db_path() 都按 DSH_WATCHDOG_DATA 定位，
    # 必须指向同一个隔离数据目录，否则直调会 503 DSH_AUTH_REQUIRED。
    os.environ["DSH_WATCHDOG_DATA"] = data_dir

    fake = FakeDsh(port=FAKE_PORT)
    fake.start()
    proc = start_proc(data_dir)
    try:
        call("POST", "/v2/connection", {"browserAccessUrl": fake.access_url()}, timeout=30)

        # ================= D1 冷热页数对照 =================
        H.out("\n## D1 冷热页数对照")
        sid1 = "sess-d1"
        fake.state.page_limit = 50           # 每页最多 50 条 → 200 条要 4 页
        seed_session(fake, sid1, 200)
        total_events = len(fake.state.events[sid1])

        # 冷：一次 observe 走到底（预算给足）
        fake.state.event_calls.clear()
        st, u1 = call("GET", "/v2/sessions/usage?dshSessionId=%s&observe=1" % sid1,
                      timeout=120)
        cold_calls = len(fake.state.event_calls)
        u1d = ((u1 or {}).get("data") or {}).get("usage") or {}
        if u1d.get("coverage") == "unavailable":
            H.out("  [diag] D1 返回 unavailable，原始响应：%s"
                  % json.dumps(u1, ensure_ascii=False)[:600])
        H.out("冷观测：status=%s coverage=%s events=%s 页数(RPC)=%d"
              % (st, u1d.get("coverage"), u1d.get("observedEventCount"), cold_calls))
        H.check("D1-1 冷观测能读到全部事件（coverage=complete、计数=200）",
                st == 200 and u1d.get("coverage") == "complete"
                and int(u1d.get("observedEventCount") or 0) == total_events,
                "coverage=%s events=%s/%d"
                % (u1d.get("coverage"), u1d.get("observedEventCount"), total_events))

        # 热：没有新增 → 再 observe 一次，页数应远小于冷观测
        fake.state.event_calls.clear()
        st, u2 = call("GET", "/v2/sessions/usage?dshSessionId=%s&observe=1" % sid1,
                      timeout=120)
        hot_calls = len(fake.state.event_calls)
        u2d = ((u2 or {}).get("data") or {}).get("usage") or {}
        H.out("热观测（无新增）：coverage=%s events=%s 页数=%d（冷=%d）"
              % (u2d.get("coverage"), u2d.get("observedEventCount"), hot_calls, cold_calls))
        H.check("D1-2 无新增时热观测页数 ≤ 冷观测（只取增量/边界页，不重扫全量）",
                hot_calls <= cold_calls,
                "hot=%d cold=%d" % (hot_calls, cold_calls))

        # ================= D2 逐字段全量基准一致 =================
        H.out("\n## D2 逐字段与独立基准比对")
        row1 = usage_get(db_path, sid1)
        ref1 = reference_totals(fake, sid1)
        H.out("产品 : %s" % json.dumps({k: row1.get(k) for k in (
            "observed_through_seq", "observed_event_count", "observed_payload_bytes",
            "observed_turn_count", "first_event_at", "last_event_at",
            "coverage", "warning_stage")}, ensure_ascii=False))
        H.out("基准 : %s" % json.dumps(ref1, ensure_ascii=False))
        fields_ok = (row1 is not None
                     and int(row1["observed_event_count"]) == ref1["eventCount"]
                     and int(row1["observed_payload_bytes"]) == ref1["payloadBytes"]
                     and int(row1["observed_turn_count"]) == ref1["turnCount"]
                     and row1["first_event_at"] == ref1["firstEventAt"]
                     and row1["last_event_at"] == ref1["lastEventAt"]
                     and int(row1["observed_through_seq"]) == ref1["maxSeq"])
        H.check("D2-1 事件数/字节/轮次/首尾时间/上界 与独立基准逐字段相等",
                fields_ok, "")
        H.check("D2-2 coverage=complete 且 warning_stage 与基准阈值一致",
                row1.get("coverage") == "complete"
                and int(row1.get("warning_stage") or 0) == 0,
                "cov=%s stage=%s" % (row1.get("coverage"), row1.get("warning_stage")))

        # ================= D3 轨迹用例 =================
        H.out("\n## D3 轨迹：固定 H / 重叠去重 / 跳号 / OBS-9 四类")
        # D3-1 固定 H：制造一个「本批读不完」的场景（预算只 1 页），批进行中追加事件
        sid3 = "sess-d3"
        fake.state.page_limit = 20
        seed_session(fake, sid3, 200)
        fake.state.event_calls.clear()
        # 用极小预算逼出 partial
        from src import usage as usagex  # noqa: E402
        gw = None
        # 直接调 observe_incremental（传 max_pages=1 模拟「本批读不完」）
        import src.store as stmod  # noqa: E402
        store_local = stmod.Store(path=db_path)
        try:
            r_first = usagex.observe_incremental(store_local, None, sid3,
                                                 max_pages=1, budget_sec=5.0)
            H.out("第一小批：coverage=%s stop=%s pages=%s"
                  % (r_first.get("coverage"), r_first.get("stop"), r_first.get("pages")))
            prog_a = progress_get(db_path, sid3) or {}
            upper_a = prog_a.get("batch_upper_seq")
            # 批进行中追加 30 条新事件（seq 会超过 H）
            seed_session(fake, sid3, 30)
            r_second = usagex.observe_incremental(store_local, None, sid3,
                                                  max_pages=1, budget_sec=5.0)
            prog_b = progress_get(db_path, sid3) or {}
            H.check("D3-1 批进行中追加事件不重置固定上界 H（OBS-6）",
                    upper_a is not None and prog_b.get("batch_upper_seq") == upper_a,
                    "H_after_first=%s H_after_second=%s"
                    % (upper_a, prog_b.get("batch_upper_seq")))
            # 继续推进直到完成（多批，每批给够页数；200 条 / 20 每页 = 10 页 + 探测页）
            for _ in range(30):
                p = progress_get(db_path, sid3) or {}
                if p.get("batch_upper_seq") is None:
                    break
                usagex.observe_incremental(store_local, None, sid3,
                                           max_pages=8, budget_sec=8.0)
            row3 = usage_get(db_path, sid3)
            H.out("续扫完成后：events=%s through=%s"
                  % (row3.get("observed_event_count") if row3 else None,
                     row3.get("observed_through_seq") if row3 else None))
            # 第二批（新事件）应能拿到
            usagex.observe_incremental(store_local, None, sid3,
                                       max_pages=20, budget_sec=10.0)
            row3b = usage_get(db_path, sid3)
            ref3 = reference_totals(fake, sid3)
            H.check("D3-2 分多批推进后总量与全量基准一致（202 条，含中途追加的 30）",
                    row3b is not None
                    and int(row3b["observed_event_count"]) == ref3["eventCount"]
                    and int(row3b["observed_through_seq"]) == ref3["maxSeq"],
                    "产品=%s 基准=%s"
                    % (row3b.get("observed_event_count") if row3b else None,
                       ref3["eventCount"]))

            # D3-3 OBS-9 四类：分别制造，均不得 complete
            sid9 = "sess-d9"
            fake.state.page_limit = 20
            seed_session(fake, sid9, 60)
            # (a) 异常空页
            fake.state.events_empty_anomaly_times = 1
            ra = usagex.observe_incremental(store_local, None, sid9,
                                            max_pages=5, budget_sec=5.0)
            # (b) 缺必要序号
            fake.state.events_drop_seq_times = 1
            rb = usagex.observe_incremental(store_local, None, sid9,
                                            max_pages=5, budget_sec=5.0)
            # (c) 上游报错（断页）
            fake.state.events_fail_times = 1
            rc = usagex.observe_incremental(store_local, None, sid9,
                                            max_pages=5, budget_sec=5.0)
            # (d) 未触达下界（预算只有 1 页，200 条 20/页 读不完）
            sid9b = "sess-d9b"
            seed_session(fake, sid9b, 200)
            rd = usagex.observe_incremental(store_local, None, sid9b,
                                            max_pages=1, budget_sec=5.0)
            H.out("OBS-9 四类：空页=%s 缺seq=%s 报错=%s 未触底=%s"
                  % (ra.get("coverage"), rb.get("coverage"), rc.get("coverage"),
                     rd.get("coverage")))
            H.check("D3-3 OBS-9 四类情形都不得 complete"
                    "（异常空页/缺序号/上游报错/未触达下界）",
                    all(x.get("coverage") != "complete" for x in (ra, rb, rc, rd)),
                    [x.get("coverage") for x in (ra, rb, rc, rd)])
        finally:
            store_local.close()

        # ================= D4 断页 → 续扫 → 完整提交 =================
        H.out("\n## D4 断页 → partial 不提交 → 重启续扫 → 完整提交")
        sid4 = "sess-d4"
        fake.state.page_limit = 25
        seed_session(fake, sid4, 200)
        store4 = stmod.Store(path=db_path)
        try:
            # 先正常读一页（让进度落下来），再让下一次 events 调用报错 → 真正的「断页」
            fake.state.events_fail_times = 0
            import src.dsh_read as dr4
            orig_fetch = dr4.fetch_batch
            calls = {"n": 0}

            def fail_on_second(*a, **kw):
                calls["n"] += 1
                if calls["n"] == 2:
                    fake.state.events_fail_times = 99   # 从第 2 页起持续报错
                return orig_fetch(*a, **kw)

            dr4.fetch_batch = fail_on_second
            try:
                r4a = usagex.observe_incremental(store4, None, sid4,
                                                 max_pages=1, budget_sec=6.0)
            finally:
                dr4.fetch_batch = orig_fetch
            # 第 1 轮只取 1 页 → partial，进度落盘
            prog_a4 = progress_get(db_path, sid4) or {}
            H.out("第一小轮：coverage=%s next_before=%s batch_ev=%s"
                  % (r4a.get("coverage"), prog_a4.get("next_before_seq"),
                     prog_a4.get("batch_event_count")))
            # 第 2 轮：从保存的边界继续，但让 events 报错 → 断页
            fake.state.events_fail_times = 99
            r4a2 = usagex.observe_incremental(store4, None, sid4,
                                              max_pages=6, budget_sec=6.0)
            row4a = usage_get(db_path, sid4)
            prog4a = progress_get(db_path, sid4) or {}
            H.out("断页后：coverage=%s reason=%s；库里 usage=%s progress.next_before=%s"
                  % (r4a2.get("coverage"), r4a2.get("reason"),
                     "有" if row4a else "无", prog4a.get("next_before_seq")))
            H.check("D4-1 断页后**不提交** session_usage（旧快照保留），覆盖度非 complete",
                    r4a2.get("coverage") in ("partial", "unavailable")
                    and row4a is None,
                    "cov=%s row=%s" % (r4a2.get("coverage"), row4a))
            saved_before = prog4a.get("next_before_seq")
            H.check("D4-2 断页后留下 next_before_seq 供续扫（第 1 小轮已落盘）",
                    saved_before is not None, saved_before)
        finally:
            store4.close()
        # 重启后 + 用保存的边界续扫（模拟重启）
        fake.state.events_fail_times = 0    # 清掉注入的故障，模拟上游恢复
        store4b = stmod.Store(path=db_path)
        try:
            fake.state.event_calls.clear()
            for _ in range(30):
                p = progress_get(db_path, sid4) or {}
                if p.get("batch_upper_seq") is None:
                    break
                usagex.observe_incremental(store4b, None, sid4,
                                           max_pages=8, budget_sec=8.0)
            row4b = usage_get(db_path, sid4)
            ref4 = reference_totals(fake, sid4)
            first_call_before = (fake.state.event_calls[0]["beforeSeq"]
                                 if fake.state.event_calls else None)
            H.check("D4-3 续扫后最终完整提交且计数与基准一致"
                    "（若断页发生在第一页则从头重试，结果仍须正确）",
                    row4b is not None
                    and int(row4b["observed_event_count"]) == ref4["eventCount"]
                    and int(row4b["observed_through_seq"]) == ref4["maxSeq"],
                    "产品=%s 基准=%s firstBefore=%s saved=%s"
                    % (row4b.get("observed_event_count") if row4b else None,
                       ref4["eventCount"], first_call_before, saved_before))
        finally:
            store4b.close()

        # ================= D5 空增量 =================
        H.out("\n## D5 空增量不改计数/字节/首尾/阶段")
        sid5 = "sess-d5"
        fake.state.page_limit = 30
        seed_session(fake, sid5, 40)
        store5 = stmod.Store(path=db_path)
        try:
            usagex.observe_incremental(store5, None, sid5, max_pages=10,
                                       budget_sec=6.0)
            before5 = usage_get(db_path, sid5) or {}
            usagex.observe_incremental(store5, None, sid5, max_pages=10,
                                       budget_sec=6.0)
            after5 = usage_get(db_path, sid5) or {}
            keys = ("observed_event_count", "observed_payload_bytes",
                    "observed_turn_count", "first_event_at", "last_event_at",
                    "warning_stage", "observed_through_seq")
            H.check("D5-1 无新增时二次观测，计数/字节/轮次/首尾/阶段/上界全不变",
                    bool(before5) and bool(after5)
                    and all(before5.get(k) == after5.get(k) for k in keys),
                    {k: (before5.get(k), after5.get(k)) for k in keys
                     if before5.get(k) != after5.get(k)} or "空行")
        finally:
            store5.close()

        # ================= D6 旧行受限校准 =================
        H.out("\n## D6 旧行首次显式 observe 受限校准")
        sid6 = "sess-d6"
        fake.state.page_limit = 30
        # 清掉前面用例可能残留的故障注入（否则 D6 读到的是被污染的假上游）
        fake.state.events_fail_times = 0
        fake.state.events_empty_anomaly_times = 0
        fake.state.events_drop_seq_times = 0
        # 注意：假上游的 seq 是**全局递增**的（真实 DSH 也如此），所以 sid6 的 seq 不会从 1 开始。
        # 旧行的 observed_through_seq 必须写成「sid6 中真正的前 30 条」的最后一个 seq，
        # 否则会把别的会话的序号范围当成 sid6 的历史（D6 反复 FAIL 就是这个原因）。
        seed_session(fake, sid6, 100)
        seqs6 = [r["event"]["seq"] for r in (fake.state.events.get(sid6) or [])]
        legacy_c = seqs6[29] if len(seqs6) >= 30 else None
        H.out("sid6 的 seq 范围：%s..%s（旧 C 取第 30 条的 seq=%s）"
              % (seqs6[0] if seqs6 else None, seqs6[-1] if seqs6 else None, legacy_c))
        # 手工造一条「schema6 时代的旧 usage 行」：有摘要、无 progress
        store6 = stmod.Store(path=db_path)
        try:
            # 必须用**真实** instance_id（observe_incremental 内部按 instance_first() 解析）；
            # 早先这里写了假 id "inst-d6"，导致产品侧另建一行、测试读到的是那条假行（D6 实踩）。
            real_inst6 = (store6.instance_first() or {}).get("instance_id") or "inst-d6"
            H.out("D6 使用真实实例 id：%s" % real_inst6)
            store6.usage_upsert(real_inst6, sid6, {
                "observed_through_seq": legacy_c,
                "observed_event_count": 30,
                "observed_payload_bytes": 3000,
                "observed_turn_count": 6,
                "first_event_at": 1000,
                "last_event_at": 2000,
                "last_observed_at": 1111,
                # D-2：旧行只有 coverage=complete 才允许「以旧 through 为 C 增量补齐」。
                # D6 测的正是这条可信路径，所以这里必须是 complete。
                "coverage": "complete",
                "measurement_version": 1,
                "warning_stage": 1,      # 旧阶段，必须不被重置
            })
            store6.conn.commit()
            # D-2：真实迁移会给既有 session_usage 行建 progress 行并置 calibrated_version=-1。
            # 这里手工复刻那一行（否则产品认不出「这是旧行」，会当成新会话）。
            store6.usage_progress_save_batch(real_inst6, sid6, {
                "confirmed_seq": None, "batch_upper_seq": None, "next_before_seq": None,
                "batch_event_count": 0, "batch_payload_bytes": 0, "batch_turn_count": 0,
                "scan_generation": 0, "anchor_digest": None,
                "calibrated_version": -1,
            })
            store6.conn.commit()
            old6 = usage_get(db_path, sid6, inst=real_inst6)
            prog6_before = progress_get(db_path, sid6)
            H.out("旧行：events=%s stage=%s coverage=%s；progress=%s"
                  % (old6.get("observed_event_count"), old6.get("warning_stage"),
                     old6.get("coverage"), prog6_before))
            H.check("D6-1 旧行前置：progress 行存在且 calibrated_version=-1（旧行未校准标记）",
                    prog6_before is not None
                    and int(prog6_before.get("calibrated_version") or 0) == -1
                    and prog6_before.get("confirmed_seq") is None,
                    {k: (prog6_before or {}).get(k) for k in
                     ("calibrated_version", "confirmed_seq")} if prog6_before else None)
            r6 = usagex.observe_incremental(store6, None, sid6,
                                            max_pages=1, budget_sec=4.0)
            prog6_mid = progress_get(db_path, sid6) or {}
            row6_mid = usage_get(db_path, sid6, inst=real_inst6) or {}
            H.out("首轮后 progress=%s"
                  % json.dumps({k: prog6_mid.get(k) for k in
                                ("confirmed_seq", "batch_upper_seq", "next_before_seq",
                                 "batch_event_count")}, ensure_ascii=False))
            H.out("受限校准（预算 2 页）：coverage=%s calibrated=%s 旧值保留? %s"
                  % (r6.get("coverage"), prog6_mid.get("calibrated_version"),
                     row6_mid.get("observed_event_count") == 30))
            H.check("D6-2 校准未完成时 coverage=partial 且旧摘要值保留（不替换）",
                    r6.get("coverage") == "partial"
                    and int(row6_mid.get("observed_event_count") or 0) == 30,
                    "cov=%s events=%s" % (r6.get("coverage"),
                                          row6_mid.get("observed_event_count")))
            # 放开预算跑完校准
            for _ in range(30):
                p = progress_get(db_path, sid6) or {}
                if p.get("batch_upper_seq") is None:
                    break
                usagex.observe_incremental(store6, None, sid6,
                                           max_pages=10, budget_sec=8.0)
            prog6_after = progress_get(db_path, sid6) or {}
            row6_after = usage_get(db_path, sid6, inst=real_inst6) or {}
            H.out("校准完成后：events=%s stage=%s calibrated=%s"
                  % (row6_after.get("observed_event_count"),
                     row6_after.get("warning_stage"),
                     prog6_after.get("calibrated_version")))
            # 语义：旧行 30 条 = 旧实现截至 seq=30 的摘要，它的 observed_through_seq=30 就是
            # 初始 C。校准只补 (30, H] 的 70 条 → 总量 30+70=100 = 全部事件数。
            # 若实现误把旧 through 当 0，就会得到 130（重复计 1..30），这条断言正是拦它。
            ref6_all = reference_totals(fake, sid6)
            H.check("D6-3 校准完成后 calibrated_version 置位、warning_stage 只升不降、"
                    "总量校准为截至 H 的完整值（旧 through 作初始 C，不重复计）",
                    int(prog6_after.get("calibrated_version") or 0) >= 1
                    and int(row6_after.get("warning_stage") or 0) >= 1
                    and int(row6_after.get("observed_event_count") or 0)
                    == ref6_all["eventCount"],
                    "calibrated=%s stage=%s events=%s (期望 %s)"
                    % (prog6_after.get("calibrated_version"),
                       row6_after.get("warning_stage"),
                       row6_after.get("observed_event_count"),
                        ref6_all["eventCount"]))
        finally:
            store6.close()

        # ================= D7 启动/只读不拉上游 =================
        H.out("\n## D7 启动与只读 GET 不拉上游")
        fake.state.event_calls.clear()
        # 只读 GET（observe 省略）
        st7a, _ = call("GET", "/v2/sessions/usage?dshSessionId=%s" % sid1, timeout=30)
        calls_after_get = len(fake.state.event_calls)
        H.check("D7-1 只读 GET /v2/sessions/usage（不带 observe）不拉上游",
                st7a == 200 and calls_after_get == 0, calls_after_get)
        # observe=0 显式
        st7b, _ = call("GET", "/v2/sessions/usage?dshSessionId=%s&observe=0" % sid1,
                       timeout=30)
        calls_after_obs0 = len(fake.state.event_calls)
        H.check("D7-2 observe=0 不拉上游", st7b == 200 and calls_after_obs0 == 0,
                calls_after_obs0)
        # /v2/send 不隐式拉取
        st7c, s7c = call("POST", "/v2/send",
                         {"clientMessageId": "cm-d7-%d" % int(time.time() * 1000),
                          "text": "d7 no implicit pull", "dshSessionId": "sess-d7"},
                         timeout=90)
        calls_after_send = len(fake.state.event_calls)
        sd7 = ((s7c or {}).get("data") or {}).get("sessionUsage") or {}
        H.check("D7-3 /v2/send 不隐式拉取（events 调用数仍 0），且 sessionUsage 只读缓存",
                calls_after_send == 0 and "coverage" in sd7,
                "calls=%d hasUsage=%s" % (calls_after_send, bool(sd7)))
        # 重启实例后也不应在启动时拉上游
        fake.state.event_calls.clear()
        stop_proc(proc)
        proc = start_proc(data_dir)
        H.check("D7-4 重启实例时不做全库回扫（启动后 events 调用数=0）",
                len(fake.state.event_calls) == 0, len(fake.state.event_calls))

        # ================= D8 用量 coverage 与通知 observationCoverage 分开 =================
        H.out("\n## D8 用量 coverage 不影响通知 observationCoverage")
        st8, pend = call("GET", "/v2/notifications/pending?limit=10&observe=0", timeout=30)
        pd8 = (pend or {}).get("data") or {}
        row8 = usage_get(db_path, sid1)
        H.check("D8-1 通知 observationCoverage 与用量 coverage 各自独立"
                "（observe=0 时通知覆盖度=skipped，用量仍是 complete）",
                st8 == 200 and pd8.get("observationCoverage") == "skipped"
                and row8.get("coverage") == "complete",
                "notif_cov=%s usage_cov=%s"
                % (pd8.get("observationCoverage"), row8.get("coverage")))
    finally:
        stop_proc(proc)
        fake.stop()

    # ================= D12 并发（D-B1 返工） =================
    # 注意：D1~D8 的主实例已在上面 finally 里停掉（fake 也停了）。
    # D12~D14 需要同一套「实例 + 假上游」，这里**重新起一套**，
    # 数据目录沿用同一个（progress/usage 都还在库里，正好验证跨进程一致性）。
    fake = FakeDsh(port=FAKE_PORT)
    fake.start()
    proc = start_proc(data_dir)
    try:
        call("POST", "/v2/connection", {"browserAccessUrl": fake.access_url()}, timeout=30)
        H.out("\n## D12 并发两路 observe（D-B1）")
        import threading as _th

        # D12-1：两路用**同一个 base 边界**并发提交，只能有一路生效。
        # 用确定性屏障：两路都读完 progress（拿到同一 base）后才一起进入提交。
        sid12 = "sess-d12"
        fake.state.page_limit = 20
        fake.state.events_fail_times = 0
        fake.state.events_empty_anomaly_times = 0
        fake.state.events_drop_seq_times = 0
        fake.state.trim_keep_after = None
        seed_session(fake, sid12, 20)
        # 自检：确认假上游与主实例这条链路此刻是通的（D12 之后所有用例都依赖它）
        st_probe, _ = call("GET", "/status", wb=None, timeout=10)
        H.out("D12 前置 /status：%s" % st_probe)
        real_inst12 = (stmod.Store(path=db_path).instance_first() or {}).get("instance_id")
        H.out("D12 使用真实实例 id：%s" % real_inst12)

        base = {"confirmed": None, "rowver": 0}
        lock = _th.Lock()
        barrier = _th.Barrier(2, timeout=60)
        results = []
        # 确定性复现「两路拿同一 base」：在 fetch_batch（RPC）返回后加屏障，
        # 保证两路都读完 progress、都还没写库时才一起进入提交阶段。
        # 这正是复审探针的做法；不加屏障时靠竞态碰运气，不能作为验收标准。
        import src.dsh_read as drmod12
        orig_fb12 = drmod12.fetch_batch

        def barrier_fetch(*a, **kw):
            res = orig_fb12(*a, **kw)
            try:
                barrier.wait()
            except Exception:  # noqa: BLE001 超时就不卡死
                pass
            return res

        def worker(tag):
            st_local = stmod.Store(path=db_path)
            try:
                r = usagex.observe_incremental(st_local, real_inst12, sid12,
                                               max_pages=5, budget_sec=10.0)
                results.append((tag, r.get("coverage"), r.get("reason"),
                                r.get("committed")))
            except Exception as exc:  # noqa: BLE001
                results.append((tag, "EXC", str(exc), False))
            finally:
                st_local.close()

        drmod12.fetch_batch = barrier_fetch
        try:
            t1 = _th.Thread(target=worker, args=("A",))
            t2 = _th.Thread(target=worker, args=("B",))
            t1.start()
            t2.start()
            t1.join(timeout=90)
            t2.join(timeout=90)
        finally:
            drmod12.fetch_batch = orig_fb12
        row12 = usage_get(db_path, sid12, inst=real_inst12) or {}
        ref12 = reference_totals(fake, sid12)
        n_committed = sum(1 for x in results if x[3])
        H.out("两路结果：%s" % results)
        H.out("落库：events=%s through=%s（基准 %s）"
              % (row12.get("observed_event_count"), row12.get("observed_through_seq"),
                 ref12["eventCount"]))
        H.check("D12-1 两路并发完整 observe：只有一路生效，计数=基准（不是 2 倍）",
                n_committed <= 1
                and int(row12.get("observed_event_count") or 0) == ref12["eventCount"],
                "committed=%s events=%s ref=%s"
                % (n_committed, row12.get("observed_event_count"), ref12["eventCount"]))

        # D12-2：一路提交后，带**旧边界**的 save_batch 必须被拒，confirmed 不回退、计数不增
        s12b = stmod.Store(path=db_path)
        try:
            prog12 = s12b.usage_progress_get(real_inst12, sid12) or {}
            conf_now = prog12.get("confirmed_seq")
            before_cnt = int((s12b.usage_get(real_inst12, sid12) or {})
                             .get("observed_event_count") or 0)
            rr, ok12 = s12b.usage_progress_save_batch(real_inst12, sid12, {
                "confirmed_seq": None, "batch_upper_seq": 1, "next_before_seq": 1,
                "batch_event_count": 999, "scan_generation": 0},
                expect_generation=int(prog12.get("scan_generation") or 0),
                expect_confirmed=None,          # 旧的「当时没有 C」
                expect_batch_upper=None)        # 旧的「当时没有 H」
            after = s12b.usage_progress_get(real_inst12, sid12) or {}
            after_cnt = int((s12b.usage_get(real_inst12, sid12) or {})
                            .get("observed_event_count") or 0)
            H.out("旧边界 save_batch：ok=%s confirmed %s→%s count %s→%s"
                  % (ok12, conf_now, after.get("confirmed_seq"), before_cnt, after_cnt))
            H.check("D12-2 带旧边界的 save_batch 被拒：confirmed_seq 不回退、计数不增",
                    (not ok12) and after.get("confirmed_seq") == conf_now
                    and after_cnt == before_cnt,
                    "ok=%s conf=%s cnt=%s" % (ok12, after.get("confirmed_seq"), after_cnt))
        finally:
            s12b.close()

        # D12-3：并发 + 多页续扫不跨路相加（两路都读不完，最终仍等于基准）
        sid12c = "sess-d12c"
        fake.state.page_limit = 10
        seed_session(fake, sid12c, 60)
        res_c = []

        def worker_c(tag):
            st_local = stmod.Store(path=db_path)
            try:
                # 注意：初始时 batch_upper_seq 就是 None（还没开始过任何批次），
                # 所以不能拿它当「已做完」的判据——必须先跑一轮再判。
                # 这里跑固定轮数（每轮 max_pages=2，60 条 / 10 每页 = 6 页 + 探测页），
                # 跑够就退出；剩下的交给收尾那段统一跑完。
                for _ in range(8):
                    r = usagex.observe_incremental(st_local, real_inst12, sid12c,
                                                   max_pages=2, budget_sec=8.0)
                    if r.get("committed"):
                        break
                res_c.append(tag)
            finally:
                st_local.close()

        tc1 = _th.Thread(target=worker_c, args=("A",))
        tc2 = _th.Thread(target=worker_c, args=("B",))
        tc1.start()
        tc2.start()
        tc1.join(timeout=120)
        tc2.join(timeout=120)
        # 收尾：单独跑完剩余批次（先跑一轮；只要还提交不上就继续，最多 30 轮）
        st_fin = stmod.Store(path=db_path)
        try:
            for _ in range(30):
                r = usagex.observe_incremental(st_fin, real_inst12, sid12c,
                                               max_pages=8, budget_sec=10.0)
                if r.get("committed") and r.get("reason") == "committed":
                    break
        finally:
            st_fin.close()
        row12c = usage_get(db_path, sid12c, inst=real_inst12) or {}
        ref12c = reference_totals(fake, sid12c)
        H.check("D12-3 并发 + 多页续扫：最终计数与基准一致（不跨路相加）",
                int(row12c.get("observed_event_count") or 0) == ref12c["eventCount"]
                and int(row12c.get("observed_through_seq") or 0) == ref12c["maxSeq"],
                "产品=%s/%s 基准=%s/%s"
                % (row12c.get("observed_event_count"), row12c.get("observed_through_seq"),
                   ref12c["eventCount"], ref12c["maxSeq"]))

        # ================= D13 上游裁剪（D-B2 返工） =================
        H.out("\n## D13 上游裁剪未触达 C（D-B2）")
        sid13 = "sess-d13"
        fake.state.page_limit = 20
        fake.state.trim_keep_after = None
        seed_session(fake, sid13, 60)
        st13 = stmod.Store(path=db_path)
        try:
            r13a = usagex.observe_incremental(st13, real_inst12, sid13,
                                              max_pages=10, budget_sec=10.0)
            row13a = usage_get(db_path, sid13, inst=real_inst12) or {}
            H.out("初始完整观测：coverage=%s events=%s through=%s"
                  % (r13a.get("coverage"), row13a.get("observed_event_count"),
                     row13a.get("observed_through_seq")))
            H.check("D13-0 前置：初始完整观测成功（用于拿到可信下界 C）",
                    r13a.get("coverage") == "complete"
                    and int(row13a.get("observed_event_count") or 0) == 60,
                    "%s/%s" % (r13a.get("coverage"), row13a.get("observed_event_count")))
            C13 = int(row13a.get("observed_through_seq"))
            # 追加 20 条，然后模拟裁剪：只留最后 5 条（seq > C13+15）
            seed_session(fake, sid13, 20)
            fake.state.trim_keep_after = C13 + 15
            r13b = usagex.observe_incremental(st13, real_inst12, sid13,
                                              max_pages=10, budget_sec=10.0)
            row13b = usage_get(db_path, sid13, inst=real_inst12) or {}
            H.out("裁剪后观测：coverage=%s reason=%s events=%s through=%s（C=%s）"
                  % (r13b.get("coverage"), r13b.get("reason"),
                     row13b.get("observed_event_count"),
                     row13b.get("observed_through_seq"), C13))
            H.check("D13-1 裁剪后 coverage != complete 且 reason=trimmed",
                    r13b.get("coverage") != "complete"
                    and r13b.get("reason") == "trimmed",
                    "cov=%s reason=%s" % (r13b.get("coverage"), r13b.get("reason")))
            H.check("D13-2 裁剪后旧摘要不变：计数仍 60、through 不冒充新上界",
                    int(row13b.get("observed_event_count") or 0) == 60
                    and int(row13b.get("observed_through_seq") or 0) == C13,
                    "events=%s through=%s"
                    % (row13b.get("observed_event_count"),
                       row13b.get("observed_through_seq")))
            # D13-3：上游恢复（取消裁剪）后能重新走到 complete 且与基准一致
            fake.state.trim_keep_after = None
            for _ in range(12):
                p = progress_get(db_path, sid13) or {}
                if p.get("batch_upper_seq") is None:
                    break
                usagex.observe_incremental(st13, real_inst12, sid13,
                                           max_pages=10, budget_sec=10.0)
            row13c = usage_get(db_path, sid13, inst=real_inst12) or {}
            ref13 = reference_totals(fake, sid13)
            H.out("恢复后：coverage=%s events=%s through=%s（基准 %s/%s）"
                  % (row13c.get("coverage"), row13c.get("observed_event_count"),
                     row13c.get("observed_through_seq"), ref13["eventCount"],
                     ref13["maxSeq"]))
            H.check("D13-3 上游恢复后重新走到 complete 且计数与基准一致",
                    row13c.get("coverage") == "complete"
                    and int(row13c.get("observed_event_count") or 0) == ref13["eventCount"]
                    and int(row13c.get("observed_through_seq") or 0) == ref13["maxSeq"],
                    "产品=%s/%s 基准=%s/%s"
                    % (row13c.get("observed_event_count"),
                       row13c.get("observed_through_seq"),
                       ref13["eventCount"], ref13["maxSeq"]))
        finally:
            st13.close()

        # ================= D14 锚点不匹配（D-B3 返工） =================
        H.out("\n## D14 锚点不匹配 → 代次重建（D-B3）")
        sid14 = "sess-d14"
        fake.state.page_limit = 20
        fake.state.trim_keep_after = None
        seed_session(fake, sid14, 40)
        st14 = stmod.Store(path=db_path)
        try:
            r14a = usagex.observe_incremental(st14, real_inst12, sid14,
                                              max_pages=10, budget_sec=10.0)
            row14a = usage_get(db_path, sid14, inst=real_inst12) or {}
            prog14a = progress_get(db_path, sid14) or {}
            H.out("初始：coverage=%s events=%s anchor=%s gen=%s"
                  % (r14a.get("coverage"), row14a.get("observed_event_count"),
                     prog14a.get("anchor_digest"), prog14a.get("scan_generation")))
            H.check("D14-0 前置：提交后已写入 anchor_digest",
                    bool(prog14a.get("anchor_digest")), prog14a.get("anchor_digest"))
            gen_before = int(prog14a.get("scan_generation") or 0)
            cnt_before = int(row14a.get("observed_event_count") or 0)
            # 同 cursor，但把边界附近事件的内容改掉（历史被替换）
            base14 = prog14a.get("confirmed_seq")
            victim = None
            for rec in (fake.state.events.get(sid14) or []):
                if rec["event"]["seq"] <= int(base14):
                    victim = rec
            if victim is not None:
                victim["event"]["data"] = {"replaced": True, "note": "history swapped"}
                victim["event"]["time"] = int(victim["event"].get("time") or 0) + 7
            r14b = usagex.observe_incremental(st14, real_inst12, sid14,
                                              max_pages=10, budget_sec=10.0)
            prog14b = progress_get(db_path, sid14) or {}
            row14b = usage_get(db_path, sid14, inst=real_inst12) or {}
            H.out("替换历史后：coverage=%s reason=%s gen %s→%s events %s→%s"
                  % (r14b.get("coverage"), r14b.get("reason"), gen_before,
                     prog14b.get("scan_generation"), cnt_before,
                     row14b.get("observed_event_count")))
            H.check("D14-1 锚点不匹配 → generation+1、本批不提交、计数不被加"
                    "（历史被替换时旧摘要作废，计数归零而不叠加）",
                    r14b.get("reason") == "anchor_mismatch"
                    and int(prog14b.get("scan_generation") or 0) == gen_before + 1
                    and int(row14b.get("observed_event_count") or 0) <= cnt_before,
                    "reason=%s gen=%s events=%s(旧 %s)"
                    % (r14b.get("reason"), prog14b.get("scan_generation"),
                       row14b.get("observed_event_count"), cnt_before))
            # 重建：继续观测直到完整，计数应与**替换后**的历史基准一致
            for _ in range(20):
                p = progress_get(db_path, sid14) or {}
                if p.get("batch_upper_seq") is None:
                    break
                usagex.observe_incremental(st14, real_inst12, sid14,
                                           max_pages=10, budget_sec=10.0)
            row14c = usage_get(db_path, sid14, inst=real_inst12) or {}
            ref14 = reference_totals(fake, sid14)
            H.out("重建后：events=%s（基准 %s）through=%s"
                  % (row14c.get("observed_event_count"), ref14["eventCount"],
                     row14c.get("observed_through_seq")))
            H.check("D14-2 重建后能走到替换后历史的正确基准",
                    int(row14c.get("observed_event_count") or 0) == ref14["eventCount"],
                    "产品=%s 基准=%s"
                    % (row14c.get("observed_event_count"), ref14["eventCount"]))
        finally:
            st14.close()

        # D14-3：cursor_backwards 也走 generation+1
        sid14b = "sess-d14b"
        seed_session(fake, sid14b, 30)
        st14b = stmod.Store(path=db_path)
        try:
            usagex.observe_incremental(st14b, real_inst12, sid14b,
                                       max_pages=10, budget_sec=10.0)
            p_before = progress_get(db_path, sid14b) or {}
            gen_b = int(p_before.get("scan_generation") or 0)
            # 让上游 cursor 掉到 confirmed 之前（模拟会话被截断）
            fake.state.sessions[sid14b]["cursor"] = 3
            r14d = usagex.observe_incremental(st14b, real_inst12, sid14b,
                                              max_pages=10, budget_sec=10.0)
            p_after = progress_get(db_path, sid14b) or {}
            H.out("cursor_backwards：reason=%s gen %s→%s"
                  % (r14d.get("reason"), gen_b, p_after.get("scan_generation")))
            H.check("D14-3 游标倒退 → generation+1",
                    r14d.get("reason") == "cursor_backwards"
                    and int(p_after.get("scan_generation") or 0) == gen_b + 1,
                    "reason=%s gen=%s" % (r14d.get("reason"),
                                          p_after.get("scan_generation")))
            fake.state.sessions[sid14b]["cursor"] = 30
        finally:
            st14b.close()

        # ================= D15 批次进行中游标倒退（D-B4 返工） =================
        H.out("\n## D15 批次进行中游标倒退（D-B4）")
        sid15 = "sess-d15"
        fake.state.page_limit = 10
        fake.state.trim_keep_after = None
        seed_session(fake, sid15, 40)
        st15 = stmod.Store(path=db_path)
        try:
            r15a = usagex.observe_incremental(st15, real_inst12, sid15,
                                              max_pages=2, budget_sec=8.0)
            p15a = progress_get(db_path, sid15) or {}
            H.out("首轮：coverage=%s reason=%s gen=%s C=%s H=%s batchEvents=%s"
                  % (r15a.get("coverage"), r15a.get("reason"),
                     p15a.get("scan_generation"), p15a.get("confirmed_seq"),
                     p15a.get("batch_upper_seq"), p15a.get("batch_event_count")))
            H.check("D15-0 前置：首轮留下进行中批次（C 未确立、H 已固定）",
                    r15a.get("coverage") == "partial"
                    and p15a.get("confirmed_seq") is None
                    and isinstance(p15a.get("batch_upper_seq"), int),
                    "cov=%s C=%s H=%s" % (r15a.get("coverage"),
                                          p15a.get("confirmed_seq"),
                                          p15a.get("batch_upper_seq")))
            H_old = int(p15a["batch_upper_seq"])
            gen_before15 = int(p15a.get("scan_generation") or 0)
            # 注意：假上游的 seq 是**全局递增**的，本会话的 seq 不是 1..40。
            # 必须按本会话自己的第 15 条事件来截断（早期写死 15 导致一条都不剩：D15-2 实踩）。
            seqs15 = sorted(r["event"]["seq"] for r in (fake.state.events.get(sid15) or []))
            keep15 = int(seqs15[14])
            fake.state.truncate(sid15, keep15)
            r15b = usagex.observe_incremental(st15, real_inst12, sid15,
                                              max_pages=10, budget_sec=10.0)
            p15b = progress_get(db_path, sid15) or {}
            row15b = usage_get(db_path, sid15, inst=real_inst12) or {}
            H.out("截断后：coverage=%s reason=%s gen=%s→%s through=%s events=%s"
                  % (r15b.get("coverage"), r15b.get("reason"), gen_before15,
                     p15b.get("scan_generation"), row15b.get("observed_through_seq"),
                     row15b.get("observed_event_count")))
            H.check("D15-1 批次进行中游标倒退 → partial/cursor_backwards、gen+1、不提交",
                    r15b.get("coverage") == "partial"
                    and r15b.get("reason") == "cursor_backwards"
                    and int(p15b.get("scan_generation") or 0) == gen_before15 + 1
                    and not row15b.get("observed_through_seq"),
                    "cov=%s reason=%s gen=%s through=%s"
                    % (r15b.get("coverage"), r15b.get("reason"),
                       p15b.get("scan_generation"),
                       row15b.get("observed_through_seq")))
            for _ in range(20):
                r = usagex.observe_incremental(st15, real_inst12, sid15,
                                               max_pages=10, budget_sec=10.0)
                if r.get("committed"):
                    break
            row15c = usage_get(db_path, sid15, inst=real_inst12) or {}
            n_hist15 = len(fake.state.events.get(sid15) or [])
            H.out("重建后：events=%s through=%s（现有历史 %s 条、cursor=%s、旧 H=%s）"
                  % (row15c.get("observed_event_count"),
                     row15c.get("observed_through_seq"), n_hist15, keep15, H_old))
            H.check("D15-2 重建后计数=现有历史条数、through=新 cursor，不冒充旧 H",
                    int(row15c.get("observed_event_count") or 0) == n_hist15
                    and int(row15c.get("observed_through_seq") or 0) == keep15
                    and int(row15c.get("observed_through_seq") or 0) != H_old,
                    "events=%s（期望 %s）through=%s（期望 %s，旧 H=%s）"
                    % (row15c.get("observed_event_count"), n_hist15,
                       row15c.get("observed_through_seq"), keep15, H_old))
        finally:
            st15.close()

        # ================= D16 已提交后游标倒退：不跨代相加（D-B5 返工） =================
        H.out("\n## D16 已提交后游标倒退：不跨代相加（D-B5）")
        sid16 = "sess-d16"
        fake.state.page_limit = 10
        seed_session(fake, sid16, 30)
        st16 = stmod.Store(path=db_path)
        try:
            r16a = usagex.observe_incremental(st16, real_inst12, sid16,
                                              max_pages=10, budget_sec=10.0)
            row16a = usage_get(db_path, sid16, inst=real_inst12) or {}
            H.out("初始：coverage=%s events=%s through=%s"
                  % (r16a.get("coverage"), row16a.get("observed_event_count"),
                     row16a.get("observed_through_seq")))
            H.check("D16-0 前置：初始完整提交（30 条）",
                    r16a.get("coverage") == "complete"
                    and int(row16a.get("observed_event_count") or 0) == 30,
                    "%s/%s" % (r16a.get("coverage"), row16a.get("observed_event_count")))
            gen_before16 = int((progress_get(db_path, sid16) or {})
                               .get("scan_generation") or 0)
            # 截断到前 10 条，cursor 同步降下来（远低于旧 C）→ 游标倒退
            first10 = sorted(r["event"]["seq"] for r in (fake.state.events.get(sid16) or []))[:10]
            keep_to = int(first10[-1])
            fake.state.truncate(sid16, keep_to)
            r16b = usagex.observe_incremental(st16, real_inst12, sid16,
                                              max_pages=10, budget_sec=10.0)
            p16b = progress_get(db_path, sid16) or {}
            row16b = usage_get(db_path, sid16, inst=real_inst12) or {}
            H.out("截断后首次：coverage=%s reason=%s gen=%s→%s 落库 events=%s（期望归零）"
                  % (r16b.get("coverage"), r16b.get("reason"), gen_before16,
                     p16b.get("scan_generation"), row16b.get("observed_event_count")))
            H.check("D16-1 游标倒退 → 旧摘要作废（计数归零）、gen+1",
                    r16b.get("reason") == "cursor_backwards"
                    and int(p16b.get("scan_generation") or 0) == gen_before16 + 1
                    and int(row16b.get("observed_event_count") or 0) == 0,
                    "reason=%s gen=%s events=%s"
                    % (r16b.get("reason"), p16b.get("scan_generation"),
                       row16b.get("observed_event_count")))
            for _ in range(20):
                r = usagex.observe_incremental(st16, real_inst12, sid16,
                                               max_pages=10, budget_sec=10.0)
                if r.get("committed"):
                    break
            row16c = usage_get(db_path, sid16, inst=real_inst12) or {}
            n_hist = len(fake.state.events.get(sid16) or [])
            H.out("重建后：events=%s through=%s（现有历史 %s 条、cursor=%s）"
                  % (row16c.get("observed_event_count"),
                     row16c.get("observed_through_seq"), n_hist, keep_to))
            H.check("D16-2 重建后计数=现有历史条数、through=新 cursor（不跨代相加）",
                    int(row16c.get("observed_event_count") or 0) == n_hist
                    and int(row16c.get("observed_through_seq") or 0) == keep_to,
                    "events=%s（期望 %s，不是 %s）through=%s（期望 %s）"
                    % (row16c.get("observed_event_count"), n_hist, 30 + n_hist,
                       row16c.get("observed_through_seq"), keep_to))
        finally:
            st16.close()

        # ================= D17 混合页缺 seq 不得提交（军师 D-1） =================
        H.out("\n## D17 混合页缺必要 seq（D-1）")
        sid17 = "sess-d17"
        fake.state.page_limit = 15
        fake.state.trim_keep_after = None
        seed_session(fake, sid17, 45)
        st17 = stmod.Store(path=db_path)
        try:
            r17a = usagex.observe_incremental(st17, real_inst12, sid17,
                                              max_pages=10, budget_sec=10.0)
            row17a = usage_get(db_path, sid17, inst=real_inst12) or {}
            C17 = int(row17a.get("observed_through_seq") or 0)
            H.out("初始：coverage=%s events=%s C=%s"
                  % (r17a.get("coverage"), row17a.get("observed_event_count"), C17))
            H.check("D17-0 前置：初始完整提交，拿到可信下界 C",
                    r17a.get("coverage") == "complete" and C17 > 0,
                    "%s/%s" % (r17a.get("coverage"), C17))
            # 追加 30 条，然后让下一页出现「一条记录缺 seq」的混合页
            seed_session(fake, sid17, 30)
            n_before17 = int(row17a.get("observed_event_count") or 0)
            prog_before17 = progress_get(db_path, sid17) or {}
            before_before = prog_before17.get("next_before_seq")
            fake.state.page_missing_seq_times = 1
            r17b = usagex.observe_incremental(st17, real_inst12, sid17,
                                              max_pages=10, budget_sec=10.0)
            row17b = usage_get(db_path, sid17, inst=real_inst12) or {}
            prog17b = progress_get(db_path, sid17) or {}
            H.out("混合页：coverage=%s reason=%s C=%s→%s events=%s→%s next_before=%s→%s"
                  % (r17b.get("coverage"), r17b.get("reason"),
                     C17, prog17b.get("confirmed_seq"), n_before17,
                     row17b.get("observed_event_count"),
                     before_before, prog17b.get("next_before_seq")))
            H.check("D17-1 混合页缺 seq → 非 complete、reason=missing_seq",
                    r17b.get("coverage") != "complete"
                    and r17b.get("reason") == "missing_seq",
                    "cov=%s reason=%s" % (r17b.get("coverage"), r17b.get("reason")))
            H.check("D17-2 C 未推进、可见摘要未提交（计数不变）",
                    int(prog17b.get("confirmed_seq") or 0) == C17
                    and int(row17b.get("observed_event_count") or 0) == n_before17,
                    "C=%s events=%s（期望 C=%s events=%s）"
                    % (prog17b.get("confirmed_seq"),
                       row17b.get("observed_event_count"), C17, n_before17))
            H.check("D17-3 续扫边界没越过坏页（next_before 不比进页前更小/被跳过）",
                    prog17b.get("next_before_seq") == before_before
                    or (prog17b.get("next_before_seq") is not None
                        and before_before is not None
                        and int(prog17b["next_before_seq"]) >= int(before_before)),
                    "before %s → %s" % (before_before, prog17b.get("next_before_seq")))
            # 修复该页（把缺 seq 的那条补回原事件表），再 observe 应能续扫完整
            victim = fake.state.missing_seq_victim.get(sid17)
            if victim:
                seq_v = victim.get("seq")
                rec = {"type": victim.get("type") or "message", "event": victim}
                lst = fake.state.events.setdefault(sid17, [])
                if seq_v is not None and all(r["event"].get("seq") != seq_v for r in lst):
                    lst.append(rec)
                    lst.sort(key=lambda r: r["event"]["seq"])
                fake.state.sessions[sid17]["cursor"] = max(
                    fake.state.sessions[sid17]["cursor"], int(seq_v or 0))
            for _ in range(20):
                r = usagex.observe_incremental(st17, real_inst12, sid17,
                                               max_pages=10, budget_sec=10.0)
                if r.get("committed"):
                    break
            row17c = usage_get(db_path, sid17, inst=real_inst12) or {}
            ref17 = reference_totals(fake, sid17)
            H.out("修复后：events=%s bytes=%s turns=%s through=%s（基准 %s/%s/%s/%s）"
                  % (row17c.get("observed_event_count"),
                     row17c.get("observed_payload_bytes"),
                     row17c.get("observed_turn_count"),
                     row17c.get("observed_through_seq"),
                     ref17["eventCount"], ref17["payloadBytes"],
                     ref17["turnCount"], ref17["maxSeq"]))
            H.check("D17-4 修复该页后能续扫完整，计数/字节/轮次/through 与基准逐字段一致",
                    int(row17c.get("observed_event_count") or 0) == ref17["eventCount"]
                    and int(row17c.get("observed_payload_bytes") or 0) == ref17["payloadBytes"]
                    and int(row17c.get("observed_turn_count") or 0) == ref17["turnCount"]
                    and int(row17c.get("observed_through_seq") or 0) == ref17["maxSeq"],
                    "产品=%s/%s/%s/%s 基准=%s/%s/%s/%s"
                    % (row17c.get("observed_event_count"),
                       row17c.get("observed_payload_bytes"),
                       row17c.get("observed_turn_count"),
                       row17c.get("observed_through_seq"),
                       ref17["eventCount"], ref17["payloadBytes"],
                       ref17["turnCount"], ref17["maxSeq"]))

            # 对照：合法跳号（每条都有 seq，只是不连号）仍能 complete
            sid17b = "sess-d17b"
            seqs17b = []
            base17b = fake.state.cursor
            for i in range(20):
                fake.state.add_record(sid17b, "message", {"i": i})
                # 人为制造跳号：把 seq 改成不连续
                fake.state.events[sid17b][-1]["event"]["seq"] = base17b + i * 3 + 1
                seqs17b.append(base17b + i * 3 + 1)
            fake.state.sessions[sid17b]["cursor"] = max(seqs17b)
            r17d = usagex.observe_incremental(st17, real_inst12, sid17b,
                                              max_pages=10, budget_sec=10.0)
            row17d = usage_get(db_path, sid17b, inst=real_inst12) or {}
            H.out("合法跳号：coverage=%s events=%s（应 20）"
                  % (r17d.get("coverage"), row17d.get("observed_event_count")))
            H.check("D17-5 合法 seq 跳号（每条都有 seq、只是不连号）仍能 complete 且计数正确",
                    r17d.get("coverage") == "complete"
                    and int(row17d.get("observed_event_count") or 0) == 20,
                    "cov=%s events=%s" % (r17d.get("coverage"),
                                          row17d.get("observed_event_count")))
        finally:
            st17.close()

        # ================= D18 旧 partial 反例（军师 D-2） =================
        H.out("\n## D18 旧 coverage=partial 不可信 → 独立重建（D-2）")
        sid18 = "sess-d18"
        fake.state.page_limit = 20
        seed_session(fake, sid18, 110)
        st18 = stmod.Store(path=db_path)
        try:
            seqs18 = sorted(r["event"]["seq"] for r in (fake.state.events.get(sid18) or []))
            # 军师反例：旧 coverage=partial、只见 71~100（30 条）、through=第 100 条 seq
            c100 = seqs18[99]
            c70 = seqs18[69]
            st18.usage_upsert(real_inst12, sid18, {
                "observed_through_seq": c100,
                "observed_event_count": 30,
                "observed_payload_bytes": 3000,
                "observed_turn_count": 6,
                "first_event_at": 1000, "last_event_at": 2000,
                "last_observed_at": 1111,
                "coverage": "partial",       # ← 不可信
                "measurement_version": 1, "warning_stage": 1,
            })
            st18.conn.commit()
            st18.usage_progress_save_batch(real_inst12, sid18, {
                "confirmed_seq": None, "batch_upper_seq": None, "next_before_seq": None,
                "batch_event_count": 0, "batch_payload_bytes": 0, "batch_turn_count": 0,
                "scan_generation": 0, "anchor_digest": None,
                "calibrated_version": -1,    # 旧行未校准
            })
            st18.conn.commit()
            H.out("旧行：coverage=partial through=%s events=30（只见 71~100）" % c100)
            # 重建未完成前：旧快照必须保留可见
            r18a = usagex.observe_incremental(st18, real_inst12, sid18,
                                              max_pages=2, budget_sec=8.0)
            row18a = usage_get(db_path, sid18, inst=real_inst12) or {}
            H.out("受限首轮：coverage=%s reason=%s 落库 events=%s through=%s"
                  % (r18a.get("coverage"), r18a.get("reason"),
                     row18a.get("observed_event_count"),
                     row18a.get("observed_through_seq")))
            H.check("D18-1 重建未完成时旧快照保留（count=30 / through=旧值可见）",
                    int(row18a.get("observed_event_count") or 0) == 30
                    and int(row18a.get("observed_through_seq") or 0) == c100,
                    "events=%s through=%s（期望 30 / %s）"
                    % (row18a.get("observed_event_count"),
                       row18a.get("observed_through_seq"), c100))
            # 跑完重建
            for _ in range(30):
                r = usagex.observe_incremental(st18, real_inst12, sid18,
                                               max_pages=10, budget_sec=10.0)
                if r.get("committed"):
                    break
            row18b = usage_get(db_path, sid18, inst=real_inst12) or {}
            prog18 = progress_get(db_path, sid18) or {}
            ref18 = reference_totals(fake, sid18)
            H.out("重建完成：events=%s through=%s coverage=%s calibrated=%s（基准 %s/%s）"
                  % (row18b.get("observed_event_count"),
                     row18b.get("observed_through_seq"), row18b.get("coverage"),
                     prog18.get("calibrated_version"),
                     ref18["eventCount"], ref18["maxSeq"]))
            H.check("D18-2 旧 partial 不可信 → 重建为 110 条 / through=110（不是 40/110 或 40/100）",
                    int(row18b.get("observed_event_count") or 0) == 110
                    and int(row18b.get("observed_through_seq") or 0) == ref18["maxSeq"]
                    and row18b.get("coverage") == "complete",
                    "events=%s through=%s cov=%s"
                    % (row18b.get("observed_event_count"),
                       row18b.get("observed_through_seq"), row18b.get("coverage")))
            H.check("D18-3 旧行校准完成后 calibrated_version 置为非 0",
                    int(prog18.get("calibrated_version") or 0) >= 1,
                    prog18.get("calibrated_version"))
            H.check("D18-4 字节/轮次/首尾与基准逐字段一致",
                    int(row18b.get("observed_payload_bytes") or 0) == ref18["payloadBytes"]
                    and int(row18b.get("observed_turn_count") or 0) == ref18["turnCount"]
                    and row18b.get("first_event_at") == ref18["firstEventAt"]
                    and row18b.get("last_event_at") == ref18["lastEventAt"],
                    "产品=%s/%s/%s/%s"
                    % (row18b.get("observed_payload_bytes"),
                       row18b.get("observed_turn_count"),
                       row18b.get("first_event_at"), row18b.get("last_event_at")))
        finally:
            st18.close()

        # ================= D19 新会话不被误标 + 旧 H==cursor + 阶段不降（D-2） =================
        H.out("\n## D19 新会话两次提交仍 0、旧行只标一次、阶段不降（D-2）")
        sid19 = "sess-d19"
        fake.state.page_limit = 20
        seed_session(fake, sid19, 20)
        st19 = stmod.Store(path=db_path)
        try:
            usagex.observe_incremental(st19, real_inst12, sid19, max_pages=10, budget_sec=10.0)
            p19a = progress_get(db_path, sid19) or {}
            seed_session(fake, sid19, 10)
            usagex.observe_incremental(st19, real_inst12, sid19, max_pages=10, budget_sec=10.0)
            p19b = progress_get(db_path, sid19) or {}
            H.out("新会话两次提交后 calibrated_version：%s → %s"
                  % (p19a.get("calibrated_version"), p19b.get("calibrated_version")))
            H.check("D19-1 新会话连续两次有效提交，calibrated_version 始终保持 0",
                    int(p19a.get("calibrated_version") or 0) == 0
                    and int(p19b.get("calibrated_version") or 0) == 0,
                    "%s → %s" % (p19a.get("calibrated_version"),
                                 p19b.get("calibrated_version")))
            # 旧 H == cursor、无新增：正常空增量，不误重建
            row19c = usage_get(db_path, sid19, inst=real_inst12) or {}
            n19 = int(row19c.get("observed_event_count") or 0)
            r19c = usagex.observe_incremental(st19, real_inst12, sid19,
                                              max_pages=10, budget_sec=10.0)
            row19d = usage_get(db_path, sid19, inst=real_inst12) or {}
            H.out("无新增：coverage=%s reason=%s committed=%s events %s→%s"
                  % (r19c.get("coverage"), r19c.get("reason"),
                     r19c.get("committed"), n19,
                     row19d.get("observed_event_count")))
            H.check("D19-2 已确认到 H、无新增：正常返回（不误重建、不改计数、不报并发冲突）",
                    r19c.get("reason") == "committed"
                    and int(row19d.get("observed_event_count") or 0) == n19,
                    "reason=%s events=%s→%s" % (r19c.get("reason"), n19,
                                                row19d.get("observed_event_count")))
            # warningStage 不降：正常观测后阶段不应变小
            H.check("D19-3 warningStage 只升不降",
                    int(row19d.get("warning_stage") or 0)
                    >= int(row19c.get("warning_stage") or 0),
                    "%s → %s" % (row19c.get("warning_stage"),
                                 row19d.get("warning_stage")))
        finally:
            st19.close()

        # ================= D20 旧行重建遇裁剪缺口（D-2 第 3 条） =================
        H.out("\n## D20 旧行重建遇裁剪缺口 → partial + 原因，旧快照不丢（D-2）")
        sid20 = "sess-d20"
        fake.state.page_limit = 20
        seed_session(fake, sid20, 80)
        st20 = stmod.Store(path=db_path)
        try:
            seqs20 = sorted(r["event"]["seq"] for r in (fake.state.events.get(sid20) or []))
            c60 = seqs20[59]
            st20.usage_upsert(real_inst12, sid20, {
                "observed_through_seq": c60, "observed_event_count": 20,
                "observed_payload_bytes": 2000, "observed_turn_count": 4,
                "first_event_at": 1000, "last_event_at": 2000,
                "last_observed_at": 1111, "coverage": "partial",
                "measurement_version": 1, "warning_stage": 0,
            })
            st20.conn.commit()
            st20.usage_progress_save_batch(real_inst12, sid20, {
                "confirmed_seq": None, "batch_upper_seq": None, "next_before_seq": None,
                "batch_event_count": 0, "batch_payload_bytes": 0, "batch_turn_count": 0,
                "scan_generation": 0, "anchor_digest": None,
                "calibrated_version": -1,
            })
            st20.conn.commit()
            # 让上游裁剪到只剩最后 5 条（重建扫不到底 → trimmed）
            fake.state.trim_keep_after = seqs20[-6]
            for _ in range(10):
                r = usagex.observe_incremental(st20, real_inst12, sid20,
                                               max_pages=10, budget_sec=10.0)
                if r.get("committed"):
                    break
            row20 = usage_get(db_path, sid20, inst=real_inst12) or {}
            H.out("裁剪态重建：coverage=%s events=%s through=%s"
                  % (row20.get("coverage"), row20.get("observed_event_count"),
                     row20.get("observed_through_seq")))
            H.check("D20-1 重建扫不到底 → 保持 partial（不冒充 complete）",
                    row20.get("coverage") != "complete",
                    row20.get("coverage"))
            H.check("D20-2 裁剪缺口时该会话不被记成已校准（calibrated_version 仍为 0/-1）",
                    int((progress_get(db_path, sid20) or {}).get("calibrated_version")
                        or 0) <= 0,
                    (progress_get(db_path, sid20) or {}).get("calibrated_version"))
        finally:
            st20.close()
            fake.state.trim_keep_after = None

        # ================= D21~D25 D-3 并发约束 =================
        H.out("\n## D21~D25 并发约束（D-3）")
        sid21 = "sess-d21"
        fake.state.page_limit = 20
        seed_session(fake, sid21, 40)
        st21 = stmod.Store(path=db_path)
        try:
            # D21：同 C/H、不同 before 的过期保存被拒
            st21.usage_progress_save_batch(real_inst12, sid21, {
                "confirmed_seq": None, "batch_upper_seq": fake.state.sessions[sid21]["cursor"],
                "next_before_seq": 800, "batch_event_count": 0, "scan_generation": 0})
            p21 = st21.usage_progress_get(real_inst12, sid21) or {}
            # 快路：把 before 从 800 推到 400（模拟已保存）
            rr21, ok21a = st21.usage_progress_save_batch(real_inst12, sid21, {
                "confirmed_seq": None,
                "batch_upper_seq": p21.get("batch_upper_seq"),
                "next_before_seq": 400, "batch_event_count": 5, "scan_generation": 0},
                expect_generation=0, expect_confirmed=None,
                expect_batch_upper=p21.get("batch_upper_seq"), expect_before=800)
            # 慢路：拿着旧 before=800 再写 600 → 必须被拒
            rr21b, ok21b = st21.usage_progress_save_batch(real_inst12, sid21, {
                "confirmed_seq": None,
                "batch_upper_seq": p21.get("batch_upper_seq"),
                "next_before_seq": 600, "batch_event_count": 9, "scan_generation": 0},
                expect_generation=0, expect_confirmed=None,
                expect_batch_upper=p21.get("batch_upper_seq"), expect_before=800)
            p21b = st21.usage_progress_get(real_inst12, sid21) or {}
            H.out("D21 快路 ok=%s 慢路 ok=%s before=%s"
                  % (ok21a, ok21b, p21b.get("next_before_seq")))
            H.check("D21 同 C/H 不同 before 的过期保存被拒（不推进、不改累积）",
                    ok21a and (not ok21b)
                    and int(p21b.get("next_before_seq") or 0) == 400
                    and int(p21b.get("batch_event_count") or 0) == 5,
                    "ok=%s/%s before=%s events=%s"
                    % (ok21a, ok21b, p21b.get("next_before_seq"),
                       p21b.get("batch_event_count")))
        finally:
            st21.close()

        sid22 = "sess-d22"
        st22 = stmod.Store(path=db_path)
        try:
            st22.usage_progress_save_batch(real_inst12, sid22, {
                "confirmed_seq": None, "batch_upper_seq": 100, "next_before_seq": 50,
                "batch_event_count": 10, "batch_payload_bytes": 1000,
                "batch_turn_count": 2, "scan_generation": 0})
            st22.usage_commit_batch(real_inst12, sid22,
                                    {"event_count": 10, "payload_bytes": 1000,
                                     "turn_count": 2},
                                    new_confirmed=100, expect_generation=0,
                                    expect_confirmed=None, expect_batch_upper=100,
                                    expect_before=50)
            cnt22 = int((st22.usage_get(real_inst12, sid22) or {})
                        .get("observed_event_count") or 0)
            p22 = st22.usage_progress_get(real_inst12, sid22) or {}
            # 迟到的 reset（持旧 gen=0 / 旧边界）→ 必须被拒，不能清掉刚提交的结果
            row22, ok22 = st22.usage_reset_generation(
                real_inst12, sid22, 30, reason="cursor_backwards",
                expect_generation=0, expect_confirmed=None,
                expect_batch_upper=100, expect_before=50, clear_summary=True)
            cnt22b = int((st22.usage_get(real_inst12, sid22) or {})
                         .get("observed_event_count") or 0)
            p22b = st22.usage_progress_get(real_inst12, sid22) or {}
            H.out("D22 迟到 reset ok=%s 摘要 %s→%s gen=%s→%s"
                  % (ok22, cnt22, cnt22b, p22.get("scan_generation"),
                     p22b.get("scan_generation")))
            H.check("D22 旧 reset 晚于新提交：被拒，新摘要与进度不被清",
                    (not ok22) and cnt22 == 10 and cnt22b == 10
                    and int(p22b.get("confirmed_seq") or 0) == 100,
                    "ok=%s count=%s→%s confirmed=%s"
                    % (ok22, cnt22, cnt22b, p22b.get("confirmed_seq")))
        finally:
            st22.close()

        sid23 = "sess-d23"
        st23 = stmod.Store(path=db_path)
        try:
            st23.usage_progress_save_batch(real_inst12, sid23, {
                "confirmed_seq": None, "batch_upper_seq": 200, "next_before_seq": 100,
                "batch_event_count": 10, "scan_generation": 0})
            row23, ok23r = st23.usage_reset_generation(
                real_inst12, sid23, 150, reason="test",
                expect_generation=0, expect_confirmed=None,
                expect_batch_upper=200, expect_before=100, clear_summary=True)
            # 新代已开始（gen=1），旧代（gen=0）的 commit 必须被拒
            u23, p23, ok23 = st23.usage_commit_batch(
                real_inst12, sid23, {"event_count": 10}, new_confirmed=200,
                expect_generation=0, expect_confirmed=None,
                expect_batch_upper=200, expect_before=100)
            H.check("D23 新代开始后旧 commit 被拒（不写入）",
                    ok23r and (not ok23)
                    and st23.usage_get(real_inst12, sid23) is None,
                    "reset=%s commit=%s row=%s"
                    % (ok23r, ok23, st23.usage_get(real_inst12, sid23)))
        finally:
            st23.close()

        # D24：成功页后中断 → 已保存页保留、续扫不重计
        sid24 = "sess-d24"
        fake.state.page_limit = 10
        seed_session(fake, sid24, 60)
        st24 = stmod.Store(path=db_path)
        try:
            orig_fetch24 = drmod12.fetch_batch
            calls24 = {"n": 0}

            def fail_second_page(*a, **kw):
                calls24["n"] += 1
                on_page = kw.get("on_page")
                if on_page is None:
                    return orig_fetch24(*a, **kw)
                # 第 1 页正常存；第 2 页抛错模拟中断
                box = {"count": 0}

                def wrapped(page):
                    box["count"] += 1
                    if box["count"] >= 2:
                        raise RuntimeError("injected page-2 failure")
                    return on_page(page)

                kw2 = dict(kw)
                kw2["on_page"] = wrapped
                return orig_fetch24(*a, **kw2)

            drmod12.fetch_batch = fail_second_page
            try:
                r24a = usagex.observe_incremental(st24, real_inst12, sid24,
                                                  max_pages=10, budget_sec=10.0)
            finally:
                drmod12.fetch_batch = orig_fetch24
            p24a = progress_get(db_path, sid24) or {}
            H.out("中断后：coverage=%s reason=%s 已保存 batchEvents=%s next_before=%s"
                  % (r24a.get("coverage"), r24a.get("reason"),
                     p24a.get("batch_event_count"), p24a.get("next_before_seq")))
            H.check("D24-1 成功页后中断：已保存页保留（batchEvents>0、next_before 有值）",
                    int(p24a.get("batch_event_count") or 0) > 0
                    and p24a.get("next_before_seq") is not None,
                    "events=%s next_before=%s"
                    % (p24a.get("batch_event_count"), p24a.get("next_before_seq")))
            for _ in range(20):
                r = usagex.observe_incremental(st24, real_inst12, sid24,
                                               max_pages=10, budget_sec=10.0)
                if r.get("committed"):
                    break
            row24 = usage_get(db_path, sid24, inst=real_inst12) or {}
            ref24 = reference_totals(fake, sid24)
            H.out("续扫完成：events=%s through=%s（基准 %s/%s）"
                  % (row24.get("observed_event_count"),
                     row24.get("observed_through_seq"),
                     ref24["eventCount"], ref24["maxSeq"]))
            H.check("D24-2 续扫不重计，最终与全量基准一致",
                    int(row24.get("observed_event_count") or 0) == ref24["eventCount"]
                    and int(row24.get("observed_through_seq") or 0) == ref24["maxSeq"],
                    "产品=%s/%s 基准=%s/%s"
                    % (row24.get("observed_event_count"),
                       row24.get("observed_through_seq"),
                       ref24["eventCount"], ref24["maxSeq"]))
        finally:
            st24.close()

        # D25：多批提交后同内容复查（无新增）→ 正常空增量，不长期报并发冲突
        sid25 = "sess-d25"
        fake.state.page_limit = 10
        # 清掉前面用例可能残留的注入（否则 D25b 会读到被污染的假上游，误判 trimmed）
        fake.state.events_fail_times = 0
        fake.state.events_empty_anomaly_times = 0
        fake.state.events_drop_seq_times = 0
        fake.state.page_missing_seq_times = 0
        fake.state.trim_keep_after = None
        seed_session(fake, sid25, 30)
        st25 = stmod.Store(path=db_path)
        try:
            for _ in range(10):
                r = usagex.observe_incremental(st25, real_inst12, sid25,
                                               max_pages=10, budget_sec=10.0)
                if r.get("committed"):
                    break
            row25a = usage_get(db_path, sid25, inst=real_inst12) or {}
            n25 = int(row25a.get("observed_event_count") or 0)
            reasons = []
            for _ in range(3):
                r = usagex.observe_incremental(st25, real_inst12, sid25,
                                               max_pages=10, budget_sec=10.0)
                reasons.append(r.get("reason"))
            row25b = usage_get(db_path, sid25, inst=real_inst12) or {}
            H.out("同内容复查 3 次 reason=%s events=%s→%s"
                  % (reasons, n25, row25b.get("observed_event_count")))
            H.check("D25 多批提交后同内容复查：不报 stale_boundary、计数不变",
                    all(x == "committed" for x in reasons)
                    and int(row25b.get("observed_event_count") or 0) == n25,
                    "reasons=%s events=%s→%s"
                    % (reasons, n25, row25b.get("observed_event_count")))
            # 锚点实际替换对照仍能重建（历史被改）
            p25 = progress_get(db_path, sid25) or {}
            if p25.get("anchor_digest"):
                victim25 = None
                for rec in (fake.state.events.get(sid25) or []):
                    if rec["event"]["seq"] <= int(p25.get("confirmed_seq") or 0):
                        victim25 = rec
                if victim25 is not None:
                    # 只改内容（不动 seq/cursor）→ 下次触达同一 C 时锚点摘要必变
                    victim25["event"]["data"] = {"replaced": True}
                    r25b = usagex.observe_incremental(st25, real_inst12, sid25,
                                                      max_pages=10, budget_sec=10.0)
                    p25b = progress_get(db_path, sid25) or {}
                    H.out("锚点替换：reason=%s stop=%s C=%s→%s H=%s before=%s "
                          "minSeq=%s gen=%s→%s"
                          % (r25b.get("reason"), r25b.get("stop"),
                             p25.get("confirmed_seq"), p25b.get("confirmed_seq"),
                             p25.get("batch_upper_seq"), p25.get("next_before_seq"),
                             r25b.get("minSeq"), p25.get("scan_generation"),
                             p25b.get("scan_generation")))
                    H.check("D25b 锚点实际替换后仍能检出并重建（generation+1）",
                            r25b.get("reason") == "anchor_mismatch"
                            and int(p25b.get("scan_generation") or 0)
                            == int(p25.get("scan_generation") or 0) + 1,
                            "reason=%s gen=%s" % (r25b.get("reason"),
                                                  p25b.get("scan_generation")))
        finally:
            st25.close()

        # ================= D26 usageObservation：本次观测状态（军师 D-4） =================
        H.out("\n## D26 usageObservation：快照 vs 本次观测（D-4）")
        sid26 = "sess-d26"
        fake.state.page_limit = 20
        fake.state.trim_keep_after = None
        fake.state.events_fail_times = 0
        seed_session(fake, sid26, 60)

        def obs_qs(sid):
            st, resp = call("GET", "/v2/sessions/usage?dshSessionId=%s&observe=1" % sid,
                            timeout=120)
            data = (resp or {}).get("data") or {}
            return st, data, (data.get("usageObservation") or {})

        # ① 完整提交
        st26a, d26a, o26a = obs_qs(sid26)
        H.out("① 完整：usageObservation=%s usage.coverage=%s"
              % (json.dumps(o26a, ensure_ascii=False),
                 (d26a.get("usage") or {}).get("coverage")))
        H.check("D26-1 observe=1 完整提交 → usageObservation=complete/committed/true",
                st26a == 200 and o26a.get("coverage") == "complete"
                and o26a.get("reason") == "committed" and o26a.get("committed") is True,
                o26a)
        H.check("D26-2 usage 与 items[0] 一致（仍是上次已提交快照）",
                (d26a.get("usage") or {}) == ((d26a.get("items") or [{}])[0]),
                "")
        snap26a = dict(d26a.get("usage") or {})

        # ② 裁剪缺口 → partial/trimmed，但旧快照 usage 不变
        seed_session(fake, sid26, 20)
        fake.state.trim_keep_after = (fake.state.sessions[sid26]["cursor"] - 3)
        st26b, d26b, o26b = obs_qs(sid26)
        H.out("② 裁剪：usageObservation=%s usage.coverage=%s"
              % (json.dumps(o26b, ensure_ascii=False),
                 (d26b.get("usage") or {}).get("coverage")))
        H.check("D26-3 裁剪 → usageObservation=partial/trimmed/false；"
                "usage 仍为上次快照（complete）",
                o26b.get("coverage") == "partial" and o26b.get("reason") == "trimmed"
                and o26b.get("committed") is False
                and (d26b.get("usage") or {}).get("coverage") == "complete",
                "obs=%s snap_cov=%s" % (o26b.get("reason"),
                                        (d26b.get("usage") or {}).get("coverage")))
        H.check("D26-4 失败不刷新 lastObservedAt（旧快照时间不变），"
                "usage 其余字段也不因失败被改写",
                (d26b.get("usage") or {}).get("lastObservedAt")
                == snap26a.get("lastObservedAt")
                and (d26b.get("usage") or {}).get("observedEventCount")
                == snap26a.get("observedEventCount"),
                "lastObservedAt %s → %s"
                % (snap26a.get("lastObservedAt"),
                   (d26b.get("usage") or {}).get("lastObservedAt")))
        fake.state.trim_keep_after = None

        # ③ 断页 → partial/page_error
        fake.state.events_fail_times = 99
        st26c, d26c, o26c = obs_qs(sid26)
        fake.state.events_fail_times = 0
        H.out("③ 断页：usageObservation=%s" % json.dumps(o26c, ensure_ascii=False))
        H.check("D26-5 断页 → usageObservation=partial/page_error",
                o26c.get("coverage") == "partial"
                and o26c.get("reason") == "page_error",
                o26c)

        # ④ 离线 → unavailable/session_state_failed
        # 用法：停掉假上游 → observe=1 应报 unavailable；随后**在同一个 state 上**重启，
        # 保证 seq 空间连续（新上游若从 1 重新计数，C 与 cursor 不可比，会误判 cursor_backwards）。
        saved_state = fake.state
        fake.stop()
        try:
            st26d, d26d, o26d = obs_qs(sid26)
        finally:
            fake2 = FakeDsh(port=FAKE_PORT)
            fake2.state = saved_state        # 复用同一 seq 空间，模拟「上游恢复」
            fake2.start()
            fake = fake2
            call("POST", "/v2/connection",
                 {"browserAccessUrl": fake.access_url()}, timeout=30)
        H.out("④ 离线：usageObservation=%s" % json.dumps(o26d, ensure_ascii=False))
        H.check("D26-6 离线 → usageObservation=unavailable/session_state_failed",
                o26d.get("coverage") == "unavailable"
                and o26d.get("reason") == "session_state_failed",
                o26d)

        # ⑤ 恢复 → 重新 complete（同一 seq 空间，会话继续增长）
        seed_session(fake, sid26, 5)
        st26e, d26e, o26e = obs_qs(sid26)
        H.out("⑤ 恢复：usageObservation=%s" % json.dumps(o26e, ensure_ascii=False))
        H.check("D26-7 恢复后 → usageObservation=complete/committed",
                o26e.get("coverage") == "complete"
                and o26e.get("reason") == "committed",
                o26e)

        # ⑥ observe=0 与 /v2/send 不触发上游翻页，且回包无当次观测状态
        fake.state.event_calls.clear()
        st26f, resp26f = call("GET", "/v2/sessions/usage?dshSessionId=%s" % sid26,
                              timeout=30)
        d26f = (resp26f or {}).get("data") or {}
        H.check("D26-8 observe=0：不带 usageObservation，且不触发上游翻页",
                st26f == 200 and "usageObservation" not in d26f
                and len(fake.state.event_calls) == 0,
                "calls=%d hasObs=%s" % (len(fake.state.event_calls),
                                        "usageObservation" in d26f))
        fake.state.event_calls.clear()
        st26g, r26g = call("POST", "/v2/send",
                           {"clientMessageId": "cm-d26-%d" % int(time.time() * 1000),
                            "text": "d26 no implicit pull", "dshSessionId": sid26},
                           timeout=90)
        H.check("D26-9 /v2/send 不触发上游翻页",
                len(fake.state.event_calls) == 0,
                len(fake.state.event_calls))

        # ================= D27 D-B7：重建中标记与换代同事务（原子性） =================
        H.out("\n## D27 重建中标记与换代同事务（D-B7）")
        sid27 = "sess-d27"
        fake.state.page_limit = 20
        fake.state.trim_keep_after = None
        fake.state.events_fail_times = 0
        fake.state.events_empty_anomaly_times = 0
        fake.state.events_drop_seq_times = 0
        fake.state.page_missing_seq_times = 0
        seed_session(fake, sid27, 110)
        seqs27 = sorted(r["event"]["seq"] for r in (fake.state.events.get(sid27) or []))
        c_old27 = seqs27[99]        # 旧 through = 第 100 条
        H27 = seqs27[-1]            # 本批 H = 最后一条
        st27 = stmod.Store(path=db_path)
        try:
            # 造旧行：coverage=partial（不可信）、count=30、through=第 100 条
            st27.usage_upsert(real_inst12, sid27, {
                "observed_through_seq": c_old27, "observed_event_count": 30,
                "observed_payload_bytes": 3000, "observed_turn_count": 6,
                "first_event_at": 1000, "last_event_at": 2000,
                "last_observed_at": 1111, "coverage": "partial",
                "measurement_version": 1, "warning_stage": 1,
            })
            st27.conn.commit()
            st27.usage_progress_save_batch(real_inst12, sid27, {
                "confirmed_seq": None, "batch_upper_seq": None, "next_before_seq": None,
                "batch_event_count": 0, "batch_payload_bytes": 0, "batch_turn_count": 0,
                "scan_generation": 0, "anchor_digest": None,
                "calibrated_version": -1,
            })
            st27.conn.commit()

            # D27-1：模拟「换代那一刻之后进程就崩」——
            # 让换代之后的第一次 fetch_batch 立刻抛错（等价于进程在两步写之间死掉）。
            # 修法正确的话，换代事务本身已把 calib 写成 -2，库里不会停在 calib=0。
            orig_fetch27 = drmod12.fetch_batch

            def explode(*a, **kw):
                raise RuntimeError("simulated crash right after generation reset")

            drmod12.fetch_batch = explode
            try:
                r27a = usagex.observe_incremental(st27, real_inst12, sid27,
                                                  max_pages=10, budget_sec=10.0)
            except Exception as exc:  # noqa: BLE001 崩溃本身可接受
                H.out("  [info] 模拟崩溃抛出：%s" % exc)
                r27a = {}
            finally:
                drmod12.fetch_batch = orig_fetch27
            p27a = progress_get(db_path, sid27) or {}
            row27a = usage_get(db_path, sid27, inst=real_inst12) or {}
            H.out("崩溃后状态：gen=%s calib=%s H=%s C=%s | 摘要 count=%s through=%s cov=%s"
                  % (p27a.get("scan_generation"), p27a.get("calibrated_version"),
                     p27a.get("batch_upper_seq"), p27a.get("confirmed_seq"),
                     row27a.get("observed_event_count"),
                     row27a.get("observed_through_seq"), row27a.get("coverage")))
            H.check("D27-1 中断后库里已是 calib=-2（不是 0），gen+1，旧摘要仍 30/旧 through/partial",
                    int(p27a.get("scan_generation") or 0) == 1
                    and int(p27a.get("calibrated_version") or 0) == -2
                    and int(row27a.get("observed_event_count") or 0) == 30
                    and int(row27a.get("observed_through_seq") or 0) == c_old27
                    and row27a.get("coverage") == "partial",
                    "gen=%s calib=%s count=%s through=%s cov=%s"
                    % (p27a.get("scan_generation"), p27a.get("calibrated_version"),
                       row27a.get("observed_event_count"),
                       row27a.get("observed_through_seq"), row27a.get("coverage")))

            # D27-2：重启后 observe 应走「替换重建」，不是把 110 加到旧 30 上
            for _ in range(30):
                r = usagex.observe_incremental(st27, real_inst12, sid27,
                                               max_pages=10, budget_sec=10.0)
                if r.get("committed"):
                    break
            row27b = usage_get(db_path, sid27, inst=real_inst12) or {}
            p27b = progress_get(db_path, sid27) or {}
            ref27 = reference_totals(fake, sid27)
            H.out("重启重建后：count=%s through=%s cov=%s calib=%s "
                  "（基准 %s/%s；错误值是 140）"
                  % (row27b.get("observed_event_count"),
                     row27b.get("observed_through_seq"), row27b.get("coverage"),
                     p27b.get("calibrated_version"),
                     ref27["eventCount"], ref27["maxSeq"]))
            H.check("D27-2 重启后走替换重建：count=%d、through=H、complete、calib>=1（不是 140）"
                    % ref27["eventCount"],
                    int(row27b.get("observed_event_count") or 0) == ref27["eventCount"]
                    and int(row27b.get("observed_through_seq") or 0) == H27
                    and row27b.get("coverage") == "complete"
                    and int(p27b.get("calibrated_version") or 0) >= 1
                    and int(row27b.get("observed_event_count") or 0) != 30 + ref27["eventCount"],
                    "count=%s（期望 %s，不是 %s）through=%s cov=%s calib=%s"
                    % (row27b.get("observed_event_count"), ref27["eventCount"],
                       30 + ref27["eventCount"], row27b.get("observed_through_seq"),
                       row27b.get("coverage"), p27b.get("calibrated_version")))
            H.check("D27-2b 字节/轮次/首尾与基准逐字段一致",
                    int(row27b.get("observed_payload_bytes") or 0) == ref27["payloadBytes"]
                    and int(row27b.get("observed_turn_count") or 0) == ref27["turnCount"]
                    and row27b.get("first_event_at") == ref27["firstEventAt"]
                    and row27b.get("last_event_at") == ref27["lastEventAt"],
                    "bytes=%s turns=%s first=%s last=%s"
                    % (row27b.get("observed_payload_bytes"),
                       row27b.get("observed_turn_count"),
                       row27b.get("first_event_at"), row27b.get("last_event_at")))

            # D27-3：对照组 —— clear_summary=True 的换代（cursor_backwards）仍写 calib=0 且摘要清零
            sid27b = "sess-d27b"
            seed_session(fake, sid27b, 30)
            usagex.observe_incremental(st27, real_inst12, sid27b,
                                       max_pages=10, budget_sec=10.0)
            row27c = usage_get(db_path, sid27b, inst=real_inst12) or {}
            p27c_before = progress_get(db_path, sid27b) or {}
            # 截断到更早，制造 cursor_backwards
            first10 = sorted(r["event"]["seq"]
                             for r in (fake.state.events.get(sid27b) or []))[:10]
            fake.state.truncate(sid27b, int(first10[-1]))
            r27c = usagex.observe_incremental(st27, real_inst12, sid27b,
                                              max_pages=10, budget_sec=10.0)
            p27c = progress_get(db_path, sid27b) or {}
            row27d = usage_get(db_path, sid27b, inst=real_inst12) or {}
            H.out("cursor_backwards 对照：reason=%s gen=%s→%s calib=%s 摘要 count=%s"
                  % (r27c.get("reason"), p27c_before.get("scan_generation"),
                     p27c.get("scan_generation"), p27c.get("calibrated_version"),
                     row27d.get("observed_event_count")))
            H.check("D27-3 clear_summary=True 的换代仍写 calib=0、摘要清零"
                    "（与重建路径的 -2 区分开）",
                    r27c.get("reason") == "cursor_backwards"
                    and int(p27c.get("calibrated_version") or 0) == 0
                    and int(row27d.get("observed_event_count") or 0) == 0,
                    "reason=%s calib=%s count=%s"
                    % (r27c.get("reason"), p27c.get("calibrated_version"),
                       row27d.get("observed_event_count")))

            # D27-4：新建会话连续两次提交，calib 仍 0（D19 保留）
            sid27c = "sess-d27c"
            seed_session(fake, sid27c, 15)
            usagex.observe_incremental(st27, real_inst12, sid27c,
                                       max_pages=10, budget_sec=10.0)
            p27e1 = progress_get(db_path, sid27c) or {}
            seed_session(fake, sid27c, 10)
            usagex.observe_incremental(st27, real_inst12, sid27c,
                                       max_pages=10, budget_sec=10.0)
            p27e2 = progress_get(db_path, sid27c) or {}
            row27e = usage_get(db_path, sid27c, inst=real_inst12) or {}
            H.out("新建会话两次提交：calib %s→%s count=%s"
                  % (p27e1.get("calibrated_version"), p27e2.get("calibrated_version"),
                     row27e.get("observed_event_count")))
            H.check("D27-4 新建会话连续两次提交 calib 仍 0（不被误标为旧行）",
                    int(p27e1.get("calibrated_version") or 0) == 0
                    and int(p27e2.get("calibrated_version") or 0) == 0
                    and int(row27e.get("observed_event_count") or 0) == 25,
                    "calib=%s→%s count=%s"
                    % (p27e1.get("calibrated_version"),
                       p27e2.get("calibrated_version"),
                       row27e.get("observed_event_count")))

            # OBS-D7（可选观察）：旧行可信 + 无新增 → 应顺手置校准标记，不再每轮待校准
            sid27d = "sess-d27d"
            seed_session(fake, sid27d, 20)
            usagex.observe_incremental(st27, real_inst12, sid27d,
                                       max_pages=10, budget_sec=10.0)
            row27f = usage_get(db_path, sid27d, inst=real_inst12) or {}
            # 把它改造成「旧行可信且已到 H」（calib=-1，无新增）
            st27.usage_progress_save_batch(real_inst12, sid27d, {
                "confirmed_seq": row27f.get("observed_through_seq"),
                "batch_upper_seq": row27f.get("observed_through_seq"),
                "next_before_seq": None,
                "batch_event_count": 0, "batch_payload_bytes": 0, "batch_turn_count": 0,
                "scan_generation": int((progress_get(db_path, sid27d) or {})
                                       .get("scan_generation") or 0),
                "anchor_digest": None, "calibrated_version": -1})
            st27.conn.commit()
            p27f_before = progress_get(db_path, sid27d) or {}
            r27f = usagex.observe_incremental(st27, real_inst12, sid27d,
                                              max_pages=10, budget_sec=10.0)
            p27f_after = progress_get(db_path, sid27d) or {}
            H.out("OBS-D7：无新增前 calib=%s → 后 calib=%s（reason=%s）"
                  % (p27f_before.get("calibrated_version"),
                     p27f_after.get("calibrated_version"), r27f.get("reason")))
            H.check("D27-5 OBS-D7：旧行可信且无新增时置校准标记（不再每轮待校准）",
                    int(p27f_before.get("calibrated_version") or 0) == -1
                    and int(p27f_after.get("calibrated_version") or 0) >= 1,
                    "calib %s → %s"
                    % (p27f_before.get("calibrated_version"),
                       p27f_after.get("calibrated_version")))
        finally:
            st27.close()
    finally:
        stop_proc(proc)
        fake.stop()

    # ================= D9~D11 迁移（不依赖运行实例） =================
    H.out("\n## D9 schema 7 迁移")
    mig_dir = os.path.join(TMP, "mig")
    # 迁移校验整段交给**独立子进程**（tests/_d9_migrate_probe.py）：
    # 主测试进程为了直调 observe_incremental 长期持有 DSH_WATCHDOG_DATA 与多个 sqlite 连接，
    # 在进程内 checkpoint / 只读校验会读到陈旧的页状态——本轮 D9 反复 FAIL 的真凶就是这个。
    # 子进程做完把结构化结果打到 stdout，主进程只解析，不碰库。
    probe = os.path.join(SRC, "tests", "_d9_migrate_probe.py")
    H.check("D9-0 旧库样例存在", os.path.isfile(OLD_SAMPLE), OLD_SAMPLE)
    H.check("D9-0b 迁移探针脚本存在", os.path.isfile(probe), probe)
    mig = {}
    if os.path.isfile(OLD_SAMPLE) and os.path.isfile(probe):
        env9 = os.environ.copy()
        env9["PYTHONIOENCODING"] = "utf-8"
        env9.pop("DSH_WATCHDOG_DATA", None)
        p9 = subprocess.run(
            [sys.executable, "-X", "utf8", probe,
             "--old", OLD_SAMPLE, "--work", mig_dir,
             "--port", "18878", "--app", os.path.join(SRC, "app.py")],
            cwd=SRC, env=env9, capture_output=True, timeout=600)
        out9 = p9.stdout.decode("utf-8", "replace")
        err9 = p9.stderr.decode("utf-8", "replace")
        line = ""
        for ln in out9.splitlines():
            if ln.startswith("RESULT_JSON:"):
                line = ln[len("RESULT_JSON:"):]
                break
        try:
            mig = json.loads(line) if line else {}
        except ValueError:
            mig = {}
        H.out("迁移探针退出码=%s" % p9.returncode)
        if err9.strip():
            H.out("  探针 stderr（末 300 字）：%s" % err9.strip()[-300:])
        H.out("  before: %s" % json.dumps(mig.get("before"), ensure_ascii=False))
        H.out("  status: %s" % json.dumps(mig.get("status"), ensure_ascii=False))
        H.out("  after : %s" % json.dumps(mig.get("after"), ensure_ascii=False))
        H.out("  backups: %s integrity=%s"
              % (mig.get("backups"), mig.get("backupIntegrity")))

    before9 = mig.get("before") or {}
    after9 = mig.get("after") or {}
    st9 = mig.get("status") or {}
    H.check("D9-1 迁移后 schema=7（实例 /status 与磁盘快照一致）",
            st9.get("schema") == 7 and after9.get("schema") == "7",
            "status=%s disk=%s" % (st9.get("schema"), after9.get("schema")))
    bks9 = mig.get("backups") or []
    H.check("D9-2 迁移前备份存在（watchdog-schema-6-to-7-*.db）", bool(bks9), bks9)
    H.check("D9-2b 备份 integrity_check = ok",
            mig.get("backupIntegrity") == "ok", mig.get("backupIntegrity"))
    want_cols = ["instance_id", "dsh_session_id", "confirmed_seq", "batch_upper_seq",
                 "next_before_seq", "batch_event_count", "batch_payload_bytes",
                 "batch_turn_count", "batch_first_event_at", "batch_last_event_at",
                 "scan_generation", "anchor_digest", "calibrated_version", "updated_at"]
    H.check("D9-3 新表恰好 14 列、列名与顺序和契约 §2.2 一致",
            after9.get("columns") == want_cols,
            "%d 列：%s" % (len(after9.get("columns") or []), after9.get("columns")))
    H.check("D9-3b 主键 (instance_id,dsh_session_id) 且索引 ix_usage_progress_gc 存在",
            after9.get("pk") == ["instance_id", "dsh_session_id"]
            and "ix_usage_progress_gc" in (after9.get("indexes") or []),
            "pk=%s idx=%s" % (after9.get("pk"), after9.get("indexes")))
    same_keys = ("request", "request_evidence", "pending_notify", "session_usage",
                 "inbox_message", "pendingAcked", "pendingUnacked",
                 "requestHash", "configHash", "usageHash")
    diff9 = {k: (before9.get(k), after9.get(k)) for k in same_keys
             if before9.get(k) != after9.get(k)}
    H.check("D9-4 迁移后 config/request/evidence/pending/usage 逐项相同"
            "（行数+内容哈希+已确认/未确认分开）", not diff9, diff9)

    # ================= D10 迁移中断再启 =================
    H.out("\n## D10 迁移中断再启")
    # (a) 事务未提交时中断 → 库仍 version 6、无半截表 → 再启成功到 7
    ab_dir = os.path.join(TMP, "mig-abort")
    os.makedirs(ab_dir, exist_ok=True)
    ab_db = os.path.join(ab_dir, "watchdog.db")
    s = sqlite3.connect("file:%s?mode=ro" % OLD_SAMPLE.replace("\\", "/"), uri=True)
    try:
        d = sqlite3.connect(ab_db)
        try:
            s.backup(d)
        finally:
            d.close()
    finally:
        s.close()
    # 模拟：迁移事务未提交就被杀死 —— 手动开事务建表然后回滚
    conn = sqlite3.connect(ab_db)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("CREATE TABLE IF NOT EXISTS usage_observe_progress("
                     "instance_id TEXT NOT NULL, dsh_session_id TEXT NOT NULL, "
                     "confirmed_seq INTEGER, batch_upper_seq INTEGER, "
                     "next_before_seq INTEGER, batch_event_count INTEGER NOT NULL DEFAULT 0, "
                     "batch_payload_bytes INTEGER NOT NULL DEFAULT 0, "
                     "batch_turn_count INTEGER NOT NULL DEFAULT 0, "
                     "batch_first_event_at INTEGER, batch_last_event_at INTEGER, "
                     "scan_generation INTEGER NOT NULL DEFAULT 0, anchor_digest TEXT, "
                     "calibrated_version INTEGER NOT NULL DEFAULT 0, "
                     "updated_at INTEGER NOT NULL, "
                     "PRIMARY KEY (instance_id, dsh_session_id))")
        conn.rollback()   # ← 中断：回滚
    finally:
        conn.close()
    conn = sqlite3.connect("file:%s?mode=ro" % ab_db.replace("\\", "/"), uri=True)
    try:
        ver_after_abort = conn.execute(
            "SELECT value FROM schema_meta WHERE key='version'").fetchone()[0]
        tables_after_abort = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND "
            "name='usage_observe_progress'").fetchall()]
    finally:
        conn.close()
    H.out("中断后：version=%s 半截表=%s" % (ver_after_abort, tables_after_abort))
    proc10 = start_proc(ab_dir, port=18879)
    try:
        import urllib.request as _u
        with _u.urlopen("http://127.0.0.1:18879/status", timeout=10) as resp:
            s10 = json.loads(resp.read().decode("utf-8"))
        sd10 = (s10 or {}).get("data") or {}
        H.out("重启后：schema=%s" % (sd10.get("db") or {}).get("schema"))
        H.check("D10-1 中断后库仍 version 6 且无半截表；再启成功迁移到 7",
                str(ver_after_abort) == "6" and not tables_after_abort
                and (sd10.get("db") or {}).get("schema") == 7,
                "abort_ver=%s abort_tables=%s after=%s"
                % (ver_after_abort, tables_after_abort,
                   (sd10.get("db") or {}).get("schema")))
    finally:
        stop_proc(proc10)

    # (b) 半截态：表已存在但 version 仍 6
    hf_dir = os.path.join(TMP, "mig-half")
    os.makedirs(hf_dir, exist_ok=True)
    hf_db = os.path.join(hf_dir, "watchdog.db")
    s = sqlite3.connect("file:%s?mode=ro" % OLD_SAMPLE.replace("\\", "/"), uri=True)
    try:
        d = sqlite3.connect(hf_db)
        try:
            s.backup(d)
        finally:
            d.close()
    finally:
        s.close()
    conn = sqlite3.connect(hf_db)
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS usage_observe_progress("
                     "instance_id TEXT NOT NULL, dsh_session_id TEXT NOT NULL, "
                     "confirmed_seq INTEGER, batch_upper_seq INTEGER, "
                     "next_before_seq INTEGER, batch_event_count INTEGER NOT NULL DEFAULT 0, "
                     "batch_payload_bytes INTEGER NOT NULL DEFAULT 0, "
                     "batch_turn_count INTEGER NOT NULL DEFAULT 0, "
                     "batch_first_event_at INTEGER, batch_last_event_at INTEGER, "
                     "scan_generation INTEGER NOT NULL DEFAULT 0, anchor_digest TEXT, "
                     "calibrated_version INTEGER NOT NULL DEFAULT 0, "
                     "updated_at INTEGER NOT NULL, "
                     "PRIMARY KEY (instance_id, dsh_session_id))")
        conn.commit()   # 表建好了，但 version 还没写（模拟迁移中途崩）
    finally:
        conn.close()
    proc10b = start_proc(hf_dir, port=18880)
    try:
        import urllib.request as _u
        with _u.urlopen("http://127.0.0.1:18880/status", timeout=10) as resp:
            s10b = json.loads(resp.read().decode("utf-8"))
        sd10b = (s10b or {}).get("data") or {}
        H.check("D10-2 半截态（表已在、version 仍 6）再启能补齐到 7（DDL 幂等）",
                (sd10b.get("db") or {}).get("schema") == 7,
                (sd10b.get("db") or {}).get("schema"))
    finally:
        stop_proc(proc10b)

    # ================= D11 空库/重复启动/已是 7 =================
    H.out("\n## D11 空库直接 7 / 重复启动幂等 / 已是 7 不重复备份")
    e_dir = os.path.join(TMP, "mig-empty")
    os.makedirs(e_dir, exist_ok=True)
    proc11 = start_proc(e_dir, port=18881)
    try:
        import urllib.request as _u
        with _u.urlopen("http://127.0.0.1:18881/status", timeout=10) as resp:
            s11 = json.loads(resp.read().decode("utf-8"))
        sd11 = (s11 or {}).get("data") or {}
        H.check("D11-1 空库新建直接 schema=7",
                (sd11.get("db") or {}).get("schema") == 7,
                (sd11.get("db") or {}).get("schema"))
    finally:
        stop_proc(proc11)
    e_db = os.path.join(e_dir, "watchdog.db")
    bdir11 = os.path.join(e_dir, "backups")
    n_bk1 = len(os.listdir(bdir11)) if os.path.isdir(bdir11) else 0
    # 重复启动两次
    for i in range(2):
        p = start_proc(e_dir, port=18881)
        stop_proc(p)
    n_bk2 = len(os.listdir(bdir11)) if os.path.isdir(bdir11) else 0
    conn = sqlite3.connect("file:%s?mode=ro" % e_db.replace("\\", "/"), uri=True)
    try:
        ver11 = conn.execute("SELECT value FROM schema_meta WHERE key='version'").fetchone()[0]
    finally:
        conn.close()
    H.check("D11-2 重复启动幂等：仍是 7 且不重复产生迁移备份",
            str(ver11) == "7" and n_bk2 == n_bk1,
            "ver=%s backups=%d→%d" % (ver11, n_bk1, n_bk2))

    # 已 7 的库（D9 迁移后的那份）再启动不重复备份
    prof_dir = os.path.join(TMP, "mig-repeat")
    os.makedirs(prof_dir, exist_ok=True)
    prof_db = os.path.join(prof_dir, "watchdog.db")
    migrated_db = os.path.join(mig_dir, "watchdog.db")
    if os.path.isfile(migrated_db):
        s = sqlite3.connect(migrated_db, timeout=8)
        try:
            d = sqlite3.connect(prof_db)
            try:
                s.backup(d)
            finally:
                d.close()
        finally:
            s.close()
    bdirp = os.path.join(prof_dir, "backups")
    n_before = len(os.listdir(bdirp)) if os.path.isdir(bdirp) else 0
    p = start_proc(prof_dir, port=18882)
    stop_proc(p)
    n_after = len(os.listdir(bdirp)) if os.path.isdir(bdirp) else 0
    H.check("D11-3 已是 7 的库再启动：不重复迁移、不新增备份",
            n_after == n_before, "backups=%d→%d" % (n_before, n_after))

    return H.finish(TMP)


if __name__ == "__main__":
    sys.exit(main())
