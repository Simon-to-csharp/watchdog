# -*- coding: utf-8 -*-
"""2.1.17 验收：会话用量观测 + 软提醒 + 协作规则补录。

纪律（与 v209_accept 相同）：
  - 临时实例只绑 188xx 端口、独立临时数据目录；绝不碰现网 7790；
  - 数据目录由脚本新建，不存在"复制现网数据目录"的问题（runtime.json 天然排除）；
  - 旧库迁移证据：用 schema 4 结构在临时目录先造一个旧库，再让 2.1.17 打开迁移；
  - FakeDsh 假上游：所有结论在实测文档标注「假上游」，真上游基准（session-3de7e432）
    由运维侧在现网实例只读核对（脚本输出对应命令）。

覆盖六组证据：
  A. 空会话 → usage 全 0、coverage=unavailable（未观测）/ observe 后 complete 全 0
  B. 同一页重复拉取 → 计数不重复增加
  C. 人为造分页缺口 → coverage=partial 且 UI 文案带「部分观测」
  D. 阈值跨越 ≥3,000 事件 → warningStage=1，再轮询不重复（crossedStage 不再出现）
  E. schema 4 旧库迁移到 5 → 数据不丢、session_usage 表可建
  F. 现网基准口径复算：5,872 事件 / 12.6MB → stage_for() 判 warningStage=2

用法：python tests/v217_usage_accept.py
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request

SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # 源码\
TMP = os.path.join(os.path.dirname(SRC), "临时", "v217check")
PORT = 18817
FAKE_PORT = 18834
BASE = "http://127.0.0.1:%d" % PORT
WB = "wb-217-a"
LOG: list[str] = []
RESULTS: list[tuple] = []

sys.path.insert(0, SRC)
from tests.fake_dsh import FakeDsh  # noqa: E402


def out(line: str = "") -> None:
    print(line)
    LOG.append(line)


def check(name: str, cond: bool, extra: str = "") -> None:
    RESULTS.append((name, bool(cond)))
    out(("  PASS " if cond else "  FAIL ") + name + (("  " + str(extra)) if extra else ""))


def call(method: str, path: str, body=None, headers=None, timeout=60.0):
    url = BASE + path
    data = None
    hdrs = dict(headers or {})
    hdrs.setdefault("X-Wb-Session-Id", WB)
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


def wait_up(seconds: float = 20.0) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            status, _ = call("GET", "/status", timeout=3)
            if status == 200:
                return
        except Exception:  # noqa: BLE001
            time.sleep(0.3)
    raise SystemExit("临时实例没有在 %ss 内起来" % seconds)


# ---------------- 证据 E 准备：造一个 schema 4 旧库 ----------------

OLD_DDL = """
CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS dsh_instance (
  instance_id TEXT PRIMARY KEY, profile_key TEXT NOT NULL UNIQUE,
  last_verified_endpoint TEXT, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS config (
  id INTEGER PRIMARY KEY CHECK (id = 1), revision INTEGER NOT NULL,
  default_instance_id TEXT, default_workspace_id TEXT, default_session_id TEXT,
  default_idle_timeout_ms INTEGER NOT NULL, updated_at INTEGER NOT NULL,
  roles_json TEXT NOT NULL DEFAULT '{}');
CREATE TABLE IF NOT EXISTS handshake (
  lease_id TEXT PRIMARY KEY, generation INTEGER NOT NULL, wb_session_id TEXT NOT NULL,
  instance_id TEXT NOT NULL, dsh_session_id TEXT NOT NULL, workspace_id TEXT,
  workspace_path_snapshot TEXT, short_name TEXT, created_at INTEGER NOT NULL,
  last_activity_at INTEGER NOT NULL, idle_timeout_ms INTEGER NOT NULL, idle_since INTEGER,
  expires_at INTEGER NOT NULL, state TEXT NOT NULL, released_at INTEGER, release_reason TEXT);
CREATE TABLE IF NOT EXISTS request (
  request_id TEXT PRIMARY KEY, wb_session_id TEXT NOT NULL, client_message_id TEXT NOT NULL,
  payload_hash TEXT NOT NULL, lease_id TEXT, generation INTEGER, instance_id TEXT NOT NULL,
  dsh_session_id TEXT NOT NULL, workspace_id TEXT, dsh_prompt_request_id TEXT,
  rpc_envelope_id TEXT, send_state TEXT NOT NULL, send_started_at INTEGER,
  accepted_at INTEGER, upstream_error TEXT, created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL, outcome TEXT NOT NULL DEFAULT 'pending',
  failed_at INTEGER, failure_code TEXT);
CREATE TABLE IF NOT EXISTS request_evidence (
  request_id TEXT PRIMARY KEY, admission_seq INTEGER, turn INTEGER, turn_start_seq INTEGER,
  turn_end_seq INTEGER, reason_json TEXT, association TEXT, observed_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS inbox_message (
  message_id TEXT PRIMARY KEY, sender_key TEXT NOT NULL, client_message_id TEXT NOT NULL,
  source_instance_id TEXT, source_dsh_session_id TEXT, recipient_wb_session_id TEXT,
  lease_id TEXT, related_request_id TEXT, text TEXT NOT NULL, payload_hash TEXT NOT NULL,
  state TEXT NOT NULL, claim_token TEXT, claim_owner TEXT, claim_expires_at INTEGER,
  acked_at INTEGER, created_at INTEGER NOT NULL, msg_type TEXT NOT NULL DEFAULT 'user');
CREATE TABLE IF NOT EXISTS request_failure_notice (
  request_id TEXT PRIMARY KEY, wb_session_id TEXT NOT NULL, error_code TEXT NOT NULL,
  failed_at INTEGER NOT NULL, message TEXT NOT NULL, notice_message_id TEXT,
  created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS session_prep (
  instance_id TEXT NOT NULL, dsh_session_id TEXT NOT NULL, operation_id TEXT,
  wb_session_id TEXT NOT NULL, state TEXT NOT NULL, lease_id TEXT, generation INTEGER,
  created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
  PRIMARY KEY (instance_id, dsh_session_id));
"""


def make_schema4_db(db_path: str) -> None:
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.executescript(OLD_DDL)
    conn.execute("INSERT INTO schema_meta(key,value) VALUES('version','4')")
    conn.execute(
        "INSERT INTO config(id,revision,default_instance_id,default_workspace_id,"
        "default_session_id,default_idle_timeout_ms,updated_at) "
        "VALUES(1,1,NULL,'ws-old',NULL,600000,?)", (int(time.time() * 1000),))
    conn.execute(
        "INSERT INTO request(request_id,wb_session_id,client_message_id,payload_hash,"
        "instance_id,dsh_session_id,send_state,outcome,created_at,updated_at) "
        "VALUES('req-migration-proof','wb-old','cm-old','deadbeef','inst-old','session-old',"
        "'accepted','completed',?,?)", (int(time.time() * 1000),) * 2)
    conn.commit()
    conn.close()


def schema4_has_proof(db_path: str) -> bool:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT outcome FROM request WHERE request_id='req-migration-proof'").fetchone()
        ver = conn.execute("SELECT value FROM schema_meta WHERE key='version'").fetchone()
        usage = conn.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='table' AND name='session_usage'"
        ).fetchone()[0]
        # 2.1.23（阶段 E）：SCHEMA_VERSION=7，schema 4 旧库直迁到 7。
        # 「旧数据不丢」的实质断言（req-migration-proof 保留且 completed、session_usage 表存在）
        # 一个字没放宽，只把版本号字面从 5 改成 7。
        return bool(row and row[0] == "completed"
                    and ver and ver[0] == "7" and usage == 1)
    finally:
        conn.close()


# ---------------- 主流程 ----------------

def main() -> int:
    if os.path.isdir(TMP):
        shutil.rmtree(TMP, ignore_errors=True)
    os.makedirs(TMP, exist_ok=True)

    out("# 实测 2.1.17 会话用量 · %s" % time.strftime("%Y-%m-%d %H:%M:%S"))

    # FakeDsh 假上游
    fake = FakeDsh(port=FAKE_PORT)
    fake.start()
    out("假上游已起：127.0.0.1:%d" % FAKE_PORT)

    proc = None
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    data_dir = os.path.join(TMP, "data")
    try:
        # ---- 先跑证据 E：schema 4 旧库放进去，实例启动即迁移 ----
        db_path = os.path.join(data_dir, "watchdog.db")
        make_schema4_db(db_path)
        out("已造 schema 4 旧库（含 req-migration-proof 请求行）")

        proc = subprocess.Popen(
            [sys.executable, os.path.join(SRC, "app.py"),
             "--port", str(PORT), "--data-dir", data_dir, "--no-tray"],
            cwd=SRC, env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        wait_up()

        # ===== 证据 E：迁移 =====
        out("\n## E. schema 4 → 7 迁移")
        st, meta = call("GET", "/status")
        # 2.1.23（阶段 E）：目标 schema 由 5 改为 7（SCHEMA_VERSION=7）。
        check("E1 /status 可用且 schema=7", st == 200 and
              (meta.get("data") or {}).get("db", {}).get("schema") == 7,
              "status=%s db=%s" % (st, (meta.get("data") or {}).get("db")))
        check("E2 旧数据不丢（req-migration-proof 保留且 outcome=completed）",
              schema4_has_proof(db_path))
        conn = sqlite3.connect(db_path)
        try:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(session_usage)").fetchall()]
        finally:
            conn.close()
        need_cols = {"observed_through_seq", "observed_event_count", "observed_payload_bytes",
                     "observed_turn_count", "first_event_at", "last_event_at",
                     "last_observed_at", "coverage", "measurement_version", "warning_stage"}
        check("E3 session_usage 表结构与评估 §5-C 一致", need_cols.issubset(set(cols)),
              "cols=%s" % cols)

        # 连接假上游
        login_url = "http://127.0.0.1:%d/?token=faketoken" % FAKE_PORT
        st, conn_out = call("POST", "/v2/connection",
                            {"browserAccessUrl": login_url}, timeout=30)
        check("E0 连接假上游成功", st == 200 and
              bool((conn_out.get("data") or {}).get("instanceId")),
              "resp=%s" % json.dumps(conn_out, ensure_ascii=False)[:200])
        instance_id = (conn_out.get("data") or {}).get("instanceId")

        # 配默认工作区与角色（同 v209 批次 F 的脚手架做法）
        st, cfg_now = call("GET", "/v2/config")
        rev = (cfg_now.get("data") or {}).get("revision")
        st, _ = call("PATCH", "/v2/config",
                     {"revision": rev, "defaultWorkspaceId": "ws-fake",
                      "roles": {"thinking": {"provider": "fake-provider", "model": "fake-model",
                                             "reasoningEffort": "medium"},
                                "coding": {"provider": "fake-provider", "model": "fake-model",
                                           "reasoningEffort": "high"}}})
        check("E0b 默认工作区与角色已配置", st == 200, "status=%s" % st)

        # ===== 证据 A：空会话 =====
        out("\n## A. 空会话")
        sid_empty = "session-empty-217"
        st, u1 = call("GET", "/v2/sessions/usage?dshSessionId=%s&instanceId=%s"
                      % (sid_empty, instance_id))
        usage1 = (u1.get("data") or {}).get("usage") or {}
        check("A1 未观测会话：计数全 0", st == 200 and
              usage1.get("observedEventCount") == 0 and
              usage1.get("observedPayloadBytes") == 0 and
              usage1.get("observedTurnCount") == 0,
              json.dumps(usage1, ensure_ascii=False)[:200])
        check("A2 未观测会话：coverage=unavailable",
              usage1.get("coverage") == "unavailable",
              "coverage=%s" % usage1.get("coverage"))

        st, u2 = call("GET", "/v2/sessions/usage?dshSessionId=%s&instanceId=%s&observe=1"
                      % (sid_empty, instance_id))
        usage2 = (u2.get("data") or {}).get("usage") or {}
        check("A3 observe 后空会话仍全 0 且 coverage=complete", st == 200 and
              usage2.get("observedEventCount") == 0 and
              usage2.get("coverage") == "complete",
              json.dumps(usage2, ensure_ascii=False)[:200])

        # ===== 造一轮真实事件（走 send 全链路）=====
        st, created = call("POST", "/v2/sessions",
                           {"operationId": "op-usage-217", "workspaceId": "ws-fake",
                            "instanceId": instance_id, "role": "coding"})
        sid = (created.get("data") or {}).get("sessionId")
        lease_id = (created.get("data") or {}).get("leaseId")
        generation = (created.get("data") or {}).get("generation")
        check("A4 建会话成功", st in (200, 201) and bool(sid), "sid=%s" % sid)

        def send_once(n: int) -> str:
            body = {"clientMessageId": "cm-usage-%d-%d" % (n, int(time.time() * 1000)),
                    "text": "用量观测测试输入 %d" % n,
                    "instanceId": instance_id, "dshSessionId": sid,
                    "leaseId": lease_id, "generation": generation}
            st_, sent = call("POST", "/v2/send", body)
            assert st_ == 200, sent
            return (sent.get("data") or {}).get("request") or {}

        send_once(1)
        # wait 到终态
        st, waited = call("GET", "/v2/requests/%s/wait?timeoutSec=10"
                          % ((send_once(2).get("requestId") or ""),))
        check("A5 两轮投递完成（FakeDsh 每轮落 4 条事件）", st == 200,
              "last=%s" % json.dumps(waited, ensure_ascii=False)[:120])

        # ===== 证据 B：同一页重复拉取 =====
        out("\n## B. 同一页重复拉取不重复计数")
        st, u3 = call("GET", "/v2/sessions/usage?dshSessionId=%s&instanceId=%s&observe=1"
                      % (sid, instance_id))
        usage3 = (u3.get("data") or {}).get("usage") or {}
        n_first = usage3.get("observedEventCount")
        b_first = usage3.get("observedPayloadBytes")
        t_first = usage3.get("observedTurnCount")
        check("B1 首次观测计数>0", (n_first or 0) > 0, "n=%s b=%s t=%s" % (n_first, b_first, t_first))
        for i in range(3):
            call("GET", "/v2/sessions/usage?dshSessionId=%s&instanceId=%s&observe=1"
                 % (sid, instance_id))
        st, u4 = call("GET", "/v2/sessions/usage?dshSessionId=%s&instanceId=%s"
                      % (sid, instance_id))
        usage4 = (u4.get("data") or {}).get("usage") or {}
        check("B2 三次重复观测后计数不变（seq 去重）",
              usage4.get("observedEventCount") == n_first and
              usage4.get("observedPayloadBytes") == b_first and
              usage4.get("observedTurnCount") == t_first,
              "before=%s/%s/%s after=%s/%s/%s" % (
                  n_first, b_first, t_first,
                  usage4.get("observedEventCount"), usage4.get("observedPayloadBytes"),
                  usage4.get("observedTurnCount")))

        # ===== 证据 C：分页缺口 → partial =====
        out("\n## C. 人为造分页缺口")
        # FakeDsh 上游对 beforeSeq 向回翻；把单页上限压小制造 hasMore 截断场景：
        # 直接给上游塞一大页事件，observe_upstream 的每轮预算翻不满就 partial。
        state = fake.state
        for i in range(1500):
            state.add_record(sid, "message", {"message": {"role": "assistant",
                                            "content": [{"type": "text",
                                                         "text": "填充%d" % i}]}})
        # 压缩 FakeDsh 单页：max_messages=400 时 1500*1 条全部能取到 → complete。
        # 造缺口：让 fake 在 hasMore 处截断（上游近似截断 max_messages*3）
        # 这里改为直接调用 usage.observe 上传一批不连续事件（模拟缺页）：
        sys.path.insert(0, SRC)
        from src import store as stx, usage as usagex
        store = stx.Store(path=os.path.join(data_dir, "watchdog.db"))
        gap_events = []
        base_seq = (usage4.get("observedThroughSeq") or 0)
        # seq 留洞：base+2, base+5（跳过 base+1、base+3、base+4）
        for k in (2, 5):
            gap_events.append({"seq": base_seq + k, "type": "message", "time": int(time.time() * 1000),
                               "data": {"message": {"role": "assistant", "content": []}}})
        res_gap = usagex.observe(store, instance_id, sid, gap_events, "partial")
        store.close()
        st, u5 = call("GET", "/v2/sessions/usage?dshSessionId=%s&instanceId=%s"
                      % (sid, instance_id))
        usage5 = (u5.get("data") or {}).get("usage") or {}
        check("C1 缺口观测后 coverage=partial", usage5.get("coverage") == "partial",
              "coverage=%s" % usage5.get("coverage"))
        check("C2 partial 时不把部分计数当总量（只加去重后的 2 条）",
              usage5.get("observedEventCount") == (n_first or 0) + 2,
              "n=%s expected=%s" % (usage5.get("observedEventCount"), (n_first or 0) + 2))
        # UI 文案断言（ui_app 源码静态断言「部分观测」标签存在）
        ui_src = open(os.path.join(SRC, "src", "ui_app.py"), encoding="utf-8").read()
        check("C3 UI 源码含「部分观测」标注", "部分观测" in ui_src)

        # ===== 证据 D：阈值跨越 =====
        out("\n## D. 阈值跨越（3,000 事件 → warningStage=1）")
        store = stx.Store(path=os.path.join(data_dir, "watchdog.db"))
        bulk = []
        t0 = int(time.time() * 1000)
        cur = usage5.get("observedThroughSeq") or 0
        add = 3000 - (usage5.get("observedEventCount") or 0)
        for i in range(add):
            bulk.append({"seq": cur + 1 + i, "type": "message", "time": t0 + i,
                         "data": {"message": {"role": "assistant",
                                              "content": [{"type": "text", "text": "x" * 20}]}}})
        res1 = usagex.observe(store, instance_id, sid, bulk, "complete")
        row1 = res1["row"]
        check("D1 造满 3,000 事件后 warningStage=1",
              row1.get("warning_stage") == 1 and res1["crossedStage"] == 1,
              "stage=%s crossed=%s" % (row1.get("warning_stage"), res1["crossedStage"]))
        # 再轮询：不重复提醒
        res2 = usagex.observe(store, instance_id, sid, [], "complete")
        check("D2 再轮询不重复提醒（crossedStage=0）",
              res2["crossedStage"] == 0 and res2["row"].get("warning_stage") == 1)
        # 阈值常量注解（单一现网样本推得）
        check("D3 阈值常量带样本依据注释",
              "单一现网样本" in open(os.path.join(SRC, "src", "usage.py"),
                                     encoding="utf-8").read())
        # F：现网基准口径复算
        stage_f = usagex.stage_for(5872, int(12.6 * 1024 * 1024))
        check("F1 现网基准 5,872 事件 / 12.6MB → warningStage=2", stage_f == 2, "stage=%d" % stage_f)
        store.close()

        # 结构化响应不含自然语言句子抽查
        st, u6 = call("GET", "/v2/sessions/usage?dshSessionId=%s&instanceId=%s"
                      % (sid, instance_id))
        raw6 = json.dumps(u6, ensure_ascii=False)
        check("G1 响应为结构化字段（无提醒句子混入）",
              st == 200 and "新议题" not in raw6 and "上下文已满" not in raw6)

    except Exception as e:  # noqa: BLE001
        out("EXCEPTION: %s" % e)
        out(traceback.format_exc())
    finally:
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=10)
            except Exception:  # noqa: BLE001
                proc.kill()
        try:
            fake.stop()
        except Exception:  # noqa: BLE001
            pass

    out("\n===== 结果 =====")
    passed = sum(1 for _, ok in RESULTS if ok)
    for name, ok in RESULTS:
        out(("PASS " if ok else "FAIL ") + name)
    out("合计：%d/%d 通过" % (passed, len(RESULTS)))

    log_path = os.path.join(os.path.dirname(SRC), "临时", "v217-accept.log")
    with open(log_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(LOG))
    out("日志：%s" % log_path)
    return 0 if passed == len(RESULTS) and RESULTS else 1


if __name__ == "__main__":
    sys.exit(main())
