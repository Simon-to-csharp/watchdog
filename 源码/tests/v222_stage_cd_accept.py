# -*- coding: utf-8 -*-
"""2.1.22 阶段 C + D 验收（隔离 188xx，假 DSH 上游）。

阶段 C（#11 #12 + --ack，脚本侧）：
  C-R1  --check 分级退出码：2 异常/无法核实 > 1 有终态待确认 > 3 仅跟踪中 > 0 全清
  C-R2  空账也查服务端；已确认后不再报待收
  C-R3  身份分区：同端口两个 WB 身份互不串账
  C-R4  缺 ID 旧账按原身份+幂等键核对；匹配多个/找不到列待核实，零发送
  C-R5  --resume 并入服务端终态、补结果文件，连续两次无重复发送
  C-R6  --ack 是唯一确认入口；--wait/--check/--resume 不自动 ACK
  C-R7  并发落盘互斥 + 结果文件原子写，无半截文件
  C-R8  漏传 --wait 退出 2 且零发送

阶段 D（#4 #5 #15 + 提示词 #1 #2 #6 #8）：
  D-R1  /v2/send 首次与幂等重放都带 sessionUsage（字段齐全）
  D-R2  无样本 → coverage=unavailable；部分样本 → partial 不被抹平
  D-R3  摘要异常不影响原发送结果
  D-R4  text 4096 字节不提示、4097 字节提示，拆成任务+交接摘要
  D-R5  与阶段 2 同时命中时 hints 两条各一次，且不阻断发送
  D-R6  阶段 1 连发两次都可见；重启后缓存仍可读
  D-R7  既有 usage 查询仍返回 usage，且与 send 的 sessionUsage 同字段（无第二份同义对象）
  D-R8  send 不触发上游翻页（无新增 session/events 调用）
  D-R9  两份提示词同口径：单入口、无「双轨盯单」、无写死开发机路径、游标硬步骤、一事一议
  D-R10 prompts.py 章节键与两份提示词结构一致，六个 section 都在

P 预检：
  P-1  版本仍 2.1.21（阶段 E 才改）
  P-2  OpenAPI 里 SendData 已含 sessionUsage/hints
  P-3  /v2/prompts/* 运行时占位符替换为真实安装根，正文无开发机路径

隔离：watchdog=18826 / fakeDsh=18836；数据目录与派活台账都在
临时\\本次2.1.22-20261216\\v222-cd-fixture 下，不碰 7790、不碰 运行\\ 与 数据\\。
"""
from __future__ import annotations

import io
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
TMP = os.path.join(ROOT, "临时", "本次2.1.22-20261216", "v222-cd-fixture")
PORT = 18826
FAKE_PORT = 18836
BASE = "http://127.0.0.1:%d" % PORT
WB_A = "wb-cd-A"
WB_B = "wb-cd-B"
DISPATCH = os.path.join(ROOT, "_tools", "dispatch.py")
LOG: list[str] = []
import sys as _sys_iso
import os as _os_iso
_HERE_ISO = _os_iso.path.dirname(_os_iso.path.abspath(__file__))
if _HERE_ISO not in _sys_iso.path:
    _sys_iso.path.insert(0, _HERE_ISO)
from _harness223 import Harness as _H223

RESULTS: list[tuple] = []
_H223_OBJ = _H223("iso_S65", expect_count=65)

sys.path.insert(0, SRC)
from tests.fake_dsh import FakeDsh  # noqa: E402


# ---------------------------------------------------------------- 基础设施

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


def wait_up(seconds=25.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            status, _ = call("GET", "/status", wb=None, timeout=2)
            if status == 200:
                return
        except Exception:  # noqa: BLE001
            time.sleep(0.25)
    raise SystemExit("隔离实例未启动：%s" % BASE)


def start_proc(data_dir: str, port: int):
    os.makedirs(data_dir, exist_ok=True)
    with open(os.path.join(data_dir, "runtime.json"), "w", encoding="utf-8") as fh:
        json.dump({"port": int(port), "apiVersion": "2", "protocolVersion": "2",
                   "note": "v222 cd fixture"}, fh)
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.Popen(
        _app_prefix() + [ "--port", str(port),
         "--data-dir", data_dir, "--no-tray"],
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


def send(sid: str, cm: str, text: str, wb: str = WB_A):
    st_, payload = call("POST", "/v2/send",
                        {"clientMessageId": cm, "text": text, "dshSessionId": sid}, wb=wb)
    d = (payload or {}).get("data") or {}
    return st_, d, (d.get("request") or {})


def ack(rid: str, wb: str = WB_A):
    return call("POST", "/v2/notifications/%s/ack" % rid, {}, wb=wb)


def pending(wb: str = WB_A, query: str = "limit=100&observe=1&observeLimit=20"):
    return call("GET", "/v2/notifications/pending?" + query, wb=wb)


def complete_prompt(fake: FakeDsh, sid: str, prompt_id: str, kind: str = "completed",
                    turn: int = 1):
    fake.state.add_record(sid, "turn/start", {"turn": turn})
    fake.state.add_record(sid, "user/message",
                          {"role": "user", "source": {"kind": "user", "rpcId": prompt_id},
                           "content": [{"type": "text", "text": "cd"}]})
    reason = ({"kind": "error",
               "error": {"code": "PI_AI_ERROR", "message": "402: insufficient"}}
              if kind == "error" else {"kind": "completed"})
    fake.state.add_record(sid, "turn/end", {"turn": turn, "reason": reason})


# ---------------------------------------------------------------- dispatch 驱动

def run_dispatch(args, dispatch_home: str, env_extra: dict | None = None,
                 timeout: float = 120.0):
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["DSH_DISPATCH_HOME"] = dispatch_home
    env.setdefault("DSH_DISPATCH_MAX_ROUNDS", "2")
    env.setdefault("DSH_DISPATCH_ROUND_SEC", "2")
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run([sys.executable, (_e2e_dispatch() or DISPATCH)] + list(args), cwd=ROOT, env=env,
                          capture_output=True, timeout=timeout)
    stdout = proc.stdout.decode("utf-8", "replace")
    stderr = proc.stderr.decode("utf-8", "replace")
    return proc.returncode, stdout, stderr


def task_file(dirpath: str, name: str, body: dict) -> str:
    path = os.path.join(dirpath, name)
    os.makedirs(dirpath, exist_ok=True)
    with io.open(path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(body, fh, ensure_ascii=False)
    return path


def read_ledger(home: str) -> list:
    path = os.path.join(home, "ledger.jsonl")
    if not os.path.isfile(path):
        return []
    items = []
    with io.open(path, encoding="utf-8") as fh:
        for ln in fh:
            ln = ln.strip()
            if not ln:
                continue
            try:
                items.append(json.loads(ln))
            except ValueError:
                pass
    return items


# ---------------------------------------------------------------- 主流程

def main() -> int:
    if os.path.isdir(TMP):
        shutil.rmtree(TMP, ignore_errors=True)
    os.makedirs(TMP, exist_ok=True)
    out("# 2.1.22 阶段 C+D 验收 · %s" % time.strftime("%Y-%m-%d %H:%M:%S"))
    out("隔离端口：watchdog=%d / fakeDsh=%d；目录=%s" % (PORT, FAKE_PORT, TMP))

    data_dir = os.path.join(TMP, "data")
    db_path = os.path.join(data_dir, "watchdog.db")
    home_a = os.path.join(TMP, "dispatch-A")
    home_b = os.path.join(TMP, "dispatch-B")
    tasks = os.path.join(TMP, "tasks")
    fake = FakeDsh(port=FAKE_PORT)
    fake.start()
    out("假上游已起：127.0.0.1:%d（非真 DSH）" % FAKE_PORT)
    proc = None
    try:
        proc = start_proc(data_dir, PORT)

        # ---------------- P. 预检 ----------------
        out("\n## P. 预检")
        st_, s = call("GET", "/status", wb=None)
        sd = (s or {}).get("data") or {}
        # 2.1.24：版本断言不再写死（旧断言写死 2.1.23，每升一版都会假红）。
        # 判据改为「/status 报的版本 == 源码 version.py 的版本」，schema 仍必须恰好是 7。
        from src.version import VERSION as _SRC_VERSION
        check("P-1 版本与源码一致（%s）、schema=7" % _SRC_VERSION,
              st_ == 200 and sd.get("version") == _SRC_VERSION
              and ((sd.get("db") or {}).get("schema") == 7),
              "version=%s expect=%s schema=%s"
              % (sd.get("version"), _SRC_VERSION, (sd.get("db") or {}).get("schema")))
        st_, oa = call("GET", "/openapi.json", wb=None)
        send_props = (((oa or {}).get("components") or {}).get("schemas") or {}).get(
            "SendData", {}).get("properties") or {}
        check("P-2 OpenAPI SendData 已含 sessionUsage/hints",
              st_ == 200 and "sessionUsage" in send_props and "hints" in send_props,
              "props=%s" % sorted(send_props))
        st_, conn_out = call("POST", "/v2/connection",
                             {"browserAccessUrl": fake.access_url()}, timeout=20)
        check("P-3 连接假上游成功", st_ == 200 and bool(((conn_out.get("data") or {}).get("instanceId"))),
              "status=%s" % st_)

        # ---------------- D. #4 #5 #15 ----------------
        out("\n## D. send 的 sessionUsage 与 hints")
        st_, d1, r1 = send("sess-usage", "cm-usage-1", "plain task")
        rid1 = r1.get("requestId") or ""
        u1 = d1.get("sessionUsage") or {}
        check("D-R1a 首次 send 带 sessionUsage，字段齐全",
              st_ == 200 and all(k in u1 for k in (
                  "observedEventCount", "observedPayloadBytes", "warningStage",
                  "coverage", "lastObservedAt")),
              "keys=%s" % sorted(u1))
        check("D-R2a 无样本时 coverage=unavailable 且计数为 0",
              u1.get("coverage") == "unavailable" and int(u1.get("observedEventCount") or 0) == 0
              and int(u1.get("observedPayloadBytes") or 0) == 0,
              "coverage=%s events=%s bytes=%s" % (u1.get("coverage"),
                                                  u1.get("observedEventCount"),
                                                  u1.get("observedPayloadBytes")))
        st_, d1b, r1b = send("sess-usage", "cm-usage-1", "plain task")
        u1b = d1b.get("sessionUsage") or {}
        check("D-R1b 幂等重放同样带 sessionUsage，且 requestId 不变",
              st_ == 200 and d1b.get("replayed") is True
              and (r1b.get("requestId") or "") == rid1
              and bool(u1b) and u1b.get("coverage") == u1.get("coverage"),
              "replayed=%s rid=%s/%s coverage=%s" % (d1b.get("replayed"), rid1,
                                                     r1b.get("requestId"), u1b.get("coverage")))
        complete_prompt(fake, "sess-usage", r1.get("dshPromptRequestId") or "", "completed", 1)
        # 让用量缓存有真实样本
        call("GET", "/v2/sessions/usage?observe=1&dshSessionId=sess-usage", timeout=60)
        st_, d2, r2 = send("sess-usage", "cm-usage-2", "second task")
        u2 = d2.get("sessionUsage") or {}
        check("D-R2b 有样本后 coverage 变为 complete/partial（不再是 unavailable），观测计数>0",
              st_ == 200 and u2.get("coverage") in ("complete", "partial")
              and int(u2.get("observedEventCount") or 0) > 0,
              "coverage=%s events=%s bytes=%s" % (u2.get("coverage"),
                                                  u2.get("observedEventCount"),
                                                  u2.get("observedPayloadBytes")))
        st_, d2p, _ = send("sess-usage", "cm-usage-2b", "second task b")
        u2p = d2p.get("sessionUsage") or {}
        check("D-R2d 连发两次读到同一份缓存（不因发送而改变）",
              (u2p.get("coverage") == u2.get("coverage"))
              and u2p.get("observedEventCount") == u2.get("observedEventCount"),
              "cov=%s/%s events=%s/%s" % (u2.get("coverage"), u2p.get("coverage"),
                                          u2.get("observedEventCount"),
                                          u2p.get("observedEventCount")))
        # 部分样本：直接落一条 coverage=partial 的缓存行，send 必须原样透出 partial
        side_p = sqlite3.connect(db_path)
        try:
            side_p.execute(
                "INSERT OR REPLACE INTO session_usage(instance_id,dsh_session_id,"
                "observed_through_seq,observed_event_count,observed_payload_bytes,"
                "observed_turn_count,first_event_at,last_event_at,last_observed_at,"
                "coverage,measurement_version,warning_stage) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (r1.get("instanceId") or "", "sess-partial", 500, 1200, 2500000, 4,
                 None, None, int(time.time() * 1000), "partial", 1, 0))
            side_p.commit()
        finally:
            side_p.close()
        st_, dpart, _ = send("sess-partial", "cm-partial", "partial sample task")
        upart = dpart.get("sessionUsage") or {}
        check("D-R2e 部分样本时 sessionUsage.coverage=partial，不被抹平成 complete",
              st_ == 200 and upart.get("coverage") == "partial"
              and int(upart.get("observedEventCount") or 0) == 1200,
              "coverage=%s events=%s" % (upart.get("coverage"),
                                         upart.get("observedEventCount")))
        st_, d3, r3 = send("sess-usage", "cm-usage-3", "third task")
        u3 = d3.get("sessionUsage") or {}
        check("D-R2c 同一缓存第二次发送仍可见（阶段 1 连发两次均可见）",
              st_ == 200 and int(u3.get("observedEventCount") or 0) ==
              int(u2.get("observedEventCount") or 0),
              "events2=%s events3=%s" % (u2.get("observedEventCount"),
                                         u3.get("observedEventCount")))

        # 边界：4096 / 4097 字节
        text_4096 = "a" * 4096
        text_4097 = "a" * 4097
        st_, d4, _ = send("sess-hint", "cm-hint-ok", text_4096)
        h4 = d4.get("hints") or []
        st_, d5, _ = send("sess-hint", "cm-hint-long", text_4097)
        h5 = d5.get("hints") or []
        check("D-R4a 4096 字节不提示、4097 字节提示（UTF-8 字节口径）",
              st_ == 200 and len(text_4096.encode("utf-8")) == 4096
              and len(text_4097.encode("utf-8")) == 4097
              and not any("指令较长" in x for x in h4)
              and any("指令较长" in x and "交接摘要" in x for x in h5),
              "hints4096=%s hints4097=%s" % (h4, h5))
        # 中文边界：2048 个汉字 = 6144 字节 → 应提示
        zh = "字" * 2049
        st_, d6, _ = send("sess-hint", "cm-hint-zh", zh)
        h6 = d6.get("hints") or []
        check("D-R4b 中文按 UTF-8 字节计（2049 汉字=6147 字节 → 提示）",
              st_ == 200 and len(zh.encode("utf-8")) == 6147
              and any("指令较长" in x for x in h6),
              "bytes=%d hints=%s" % (len(zh.encode("utf-8")), h6))

        # 阶段 2 + 长文本同时命中：两条各一次
        side = sqlite3.connect(db_path)
        try:
            inst_id = r1.get("instanceId") or ""
            side.execute(
                "INSERT INTO session_usage(instance_id,dsh_session_id,observed_through_seq,"
                "observed_event_count,observed_payload_bytes,observed_turn_count,"
                "first_event_at,last_event_at,last_observed_at,coverage,"
                "measurement_version,warning_stage) VALUES(?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(instance_id,dsh_session_id) DO UPDATE SET "
                "warning_stage=2, observed_event_count=6000, observed_payload_bytes=12000000",
                (inst_id, "sess-stage2", 100, 6000, 12000000, 10, None, None,
                 int(time.time() * 1000), "complete", 1, 2))
            side.commit()
        finally:
            side.close()
        st_, d7, r7 = send("sess-stage2", "cm-stage2-long", "b" * 4097)
        h7 = d7.get("hints") or []
        long_hits = [x for x in h7 if "指令较长" in x]
        stage_hits = [x for x in h7 if "阶段 2" in x]
        check("D-R5 阶段 2 + 超长文本同时命中：hints 两条各一次，发送照常成功",
              st_ == 200 and (r7.get("sendState") == "accepted")
              and len(long_hits) == 1 and len(stage_hits) == 1 and len(h7) == 2,
              "hints=%s state=%s" % (h7, r7.get("sendState")))
        u7 = d7.get("sessionUsage") or {}
        check("D-R6b 阶段≥2 时 sessionUsage.warningStage=2（建议换会话由 hints 承载）",
              u7.get("warningStage") == 2 and u7.get("coverage") == "complete",
              "stage=%s coverage=%s" % (u7.get("warningStage"), u7.get("coverage")))

        # 摘要异常不影响原发送
        from src import usage as usagex  # noqa: E402
        orig_snap = usagex.send_snapshot
        try:
            def boom(*a, **kw):
                raise RuntimeError("snapshot exploded")
            usagex.send_snapshot = boom
            # 直接调 handler 走同一条路径（HTTP 进程里改不到，这里用进程内副本验证降级分支）
            from src import handlers as hx, store as stmod
            local = stmod.Store(path=os.path.join(TMP, "local-copy.db"))
            try:
                payload = {"request": {"requestId": "req-local", "instanceId": "inst-x",
                                       "dshSessionId": "sess-x"},
                           "replayed": False}
                hx._send_meta(local, {"text": "x"}, payload)
                ok_meta = (payload.get("sessionUsage") or {}).get("coverage") == "unavailable"
                ok_hints = isinstance(payload.get("hints"), list)
            finally:
                local.close()
        finally:
            usagex.send_snapshot = orig_snap
        check("D-R3 摘要异常时仍返回结构化 unavailable，且 hints 结构完整（不影响发送）",
              ok_meta and ok_hints, "meta_ok=%s hints_ok=%s" % (ok_meta, ok_hints))

        # 既有 usage 查询仍返回 usage，且字段与 sessionUsage 一致
        st_, uq = call("GET", "/v2/sessions/usage?dshSessionId=sess-stage2")
        ud = (uq or {}).get("data") or {}
        usage_obj = ud.get("usage") or {}
        check("D-R7 既有 usage 查询仍返回 usage，且与 sessionUsage 同为一份字段集",
              st_ == 200 and bool(usage_obj)
              and set(usage_obj.keys()) == set((d7.get("sessionUsage") or {}).keys())
              and usage_obj.get("warningStage") == 2,
              "usage_keys_eq=%s stage=%s"
              % (set(usage_obj.keys()) == set((d7.get("sessionUsage") or {}).keys()),
                 usage_obj.get("warningStage")))

        # send 不触发上游翻页
        calls_before = len(fake.state.event_calls)
        send("sess-nopage", "cm-nopage", "no upstream paging")
        calls_delta = len(fake.state.event_calls) - calls_before
        check("D-R8 send 不新增上游 session/events 翻页",
              calls_delta == 0, "callsDelta=%s" % calls_delta)

        # 重启后缓存仍可读
        stop_proc(proc)
        proc = start_proc(data_dir, PORT)
        st_, d8, _ = send("sess-stage2", "cm-stage2-after-restart", "after restart")
        u8 = d8.get("sessionUsage") or {}
        check("D-R6a 重启后缓存仍可读（warningStage/coverage 与重启前一致）",
              st_ == 200 and u8.get("warningStage") == 2 and u8.get("coverage") == "complete",
              "stage=%s coverage=%s" % (u8.get("warningStage"), u8.get("coverage")))
        st_, uq2 = call("GET", "/v2/sessions/usage")
        check("D-R7b 重启后 GET /v2/sessions/usage 仍返回 usage",
              st_ == 200 and bool(((uq2 or {}).get("data") or {}).get("usage")),
              "status=%s" % st_)

        # 提示词
        out("\n## 提示词同口径（#1 #2 #6 #8）")
        docdir = os.path.join(ROOT, "文档")
        for name in ("提示词-WorkBuddy.md", "提示词-DSH.md"):
            text = io.open(os.path.join(docdir, name), encoding="utf-8").read()
            check("D-R9a %s 单入口：含 dispatch.py 且含 --wait/--check/--resume/--ack" % name,
                  "dispatch.py" in text and "--wait" in text and "--check" in text
                  and "--resume" in text and "--ack" in text)
            check("D-R9b %s 已删除「双轨盯单」与写死的开发机路径" % name,
                  "双轨" not in text and "D:\\AI\\" not in text
                  and "ToolSpace" not in text)
            check("D-R9c %s 取消息硬步骤（必须传 sinceSeq）与三轮口径" % name,
                  "必须传" in text and "sinceSeq" in text and "nextSinceSeq" in text)
            check("D-R9d %s 一事一议 + ≤300 字交接摘要" % name,
                  "一事一议" in text and "300" in text and "交接摘要" in text)
            check("D-R9e %s 游标按 (instanceId, dshSessionId) 保存" % name,
                  "instanceId, dshSessionId" in text or "instanceId、dshSessionId" in text)
        st_, pw = call("GET", "/v2/prompts/workbuddy", wb=None)
        st2, pd_ = call("GET", "/v2/prompts/dsh", wb=None)
        wc = ((pw or {}).get("data") or {}).get("content") or ""
        dc = ((pd_ or {}).get("data") or {}).get("content") or ""

        def _tool_path(content: str) -> str:
            for ln in content.splitlines():
                if ln.startswith("- 派活工具："):
                    return ln.split("：", 1)[1].strip().strip('"')
            return ""

        TOOL_RENDER_WB = _tool_path(wc)
        TOOL_RENDER_DSH = _tool_path(dc)
        check("P-4 两份提示词运行时给出真实存在的工具路径，且正文不含开发机绝对路径",
              st_ == 200 and st2 == 200
              and "{dispatchTool}" not in wc and "{installRoot}" not in wc and "{toolRoot}" not in wc
              and "{dispatchTool}" not in dc and "{installRoot}" not in dc and "{toolRoot}" not in dc
              and "_tools" in wc and "_tools" in dc
              and os.path.isfile(TOOL_RENDER_WB) and os.path.isfile(TOOL_RENDER_DSH)
              and TOOL_RENDER_WB == TOOL_RENDER_DSH,
              "wb_tool=%s dsh_tool=%s exists=%s" % (TOOL_RENDER_WB, TOOL_RENDER_DSH,
                                                    os.path.isfile(TOOL_RENDER_WB)))
        check("P-5 prompts.sections 六个章节键与正文结构一致",
              sorted(((pw or {}).get("data") or {}).get("sections") or []) ==
              sorted(["identity", "status", "send", "wait", "inbox", "rules"])
              and sorted(((pd_ or {}).get("data") or {}).get("sections") or []) ==
              sorted(["identity", "status", "send", "wait", "inbox", "rules"]),
              "wb=%s dsh=%s" % (((pw or {}).get("data") or {}).get("sections"),
                                ((pd_ or {}).get("data") or {}).get("sections")))
        check("D-R10 两份提示词都不再把 7790 写成示例端口（用 {port}）",
              "127.0.0.1:7790/v2/session/events" not in wc
              and "127.0.0.1:7790/v2/session/events" not in dc)

        # ---------------- C. dispatch 脚本 ----------------
        out("\n## C. dispatch --check / --resume / --ack")

        # 从干净账本开始：把前面 D 段造的记录全部确认掉
        st_, pal = pending(WB_A)
        for it in ((pal or {}).get("data") or {}).get("items") or []:
            ack(it.get("requestId"))
        st_, pal_b = pending(WB_B)
        for it in ((pal_b or {}).get("data") or {}).get("items") or []:
            ack(it.get("requestId"), wb=WB_B)

        # C-R8 漏传 --wait
        tf = task_file(tasks, "t-nowait.json",
                       {"clientMessageId": "cm-nowait", "text": "no wait", "dshSessionId": "sess-c8"})
        rc, so, se = run_dispatch([tf, "漏传wait", "--port", str(PORT), "--session", WB_A], home_a)
        nowait_sent = [a for a in fake.state.accepted if "no wait" == (a.get("text") or "")]
        check("C-R8 漏传 --wait 退出 2 且零发送",
              rc == 2 and "缺少 --wait" in so and not nowait_sent,
              "rc=%s accepted=%d out=%r" % (rc, len(nowait_sent), so.strip()[:80]))

        # C-R2 空账 --check：0 = 全清（也要查服务端）
        rc, so, se = run_dispatch(["--check", "--port", str(PORT), "--session", WB_A], home_a)
        check("C-R2a 空账 --check 全清退出 0",
              rc == 0 and "待确认 0" in so, "rc=%s out=%r" % (rc, so.strip()[-160:]))

        # --wait 完整跑一次
        tf = task_file(tasks, "t-ok.json",
                       {"clientMessageId": "cm-c-ok", "text": "cd ok task",
                        "dshSessionId": "sess-c-ok"})
        rc, so, se = run_dispatch([tf, "CD-正常派活", "--wait", "--port", str(PORT),
                                   "--session", WB_A], home_a)
        rid_ok = ""
        for ln in so.splitlines():
            if ln.startswith("requestId:"):
                rid_ok = ln.split(":", 1)[1].strip()
        check("C-R1a --wait 正常派活返回 0 且落结果文件",
              rc == 0 and bool(rid_ok) and os.path.isfile(
                  os.path.join(home_a, ".results", rid_ok + ".json")),
              "rc=%s rid=%s" % (rc, rid_ok))
        ledger_a = read_ledger(home_a)
        check("C-R3a 台账保留身份/端口/实例/目标会话/幂等键",
              any(r.get("wb") == WB_A and r.get("port") == PORT
                  and r.get("session") == "sess-c-ok" and r.get("idemKey") == "cm-c-ok"
                  and r.get("requestId") == rid_ok for r in ledger_a),
              "rows=%d" % len(ledger_a))
        # 未 ACK：--check 应报 1（有终态待确认）
        rc, so, se = run_dispatch(["--check", "--port", str(PORT), "--session", WB_A], home_a)
        check("C-R1b 有终态未确认时 --check 退出 1",
              rc == 1 and rid_ok in so, "rc=%s out=%r" % (rc, so.strip()[-200:]))
        # 显式 ACK 后才 0
        rc, so, se = run_dispatch(["--ack", rid_ok, "--port", str(PORT), "--session", WB_A], home_a)
        check("C-R6a --ack 显式确认成功退出 0",
              rc == 0 and "已确认" in so and rid_ok in so, "rc=%s out=%r" % (rc, so.strip()[:120]))
        rc, so, se = run_dispatch(["--check", "--port", str(PORT), "--session", WB_A], home_a)
        check("C-R2b 确认后 --check 不再报待收，退出 0",
              rc == 0 and "待确认 0" in so, "rc=%s out=%r" % (rc, so.strip()[-200:]))
        # 重复 ACK 仍 0
        rc, so, se = run_dispatch(["--ack", rid_ok, "--port", str(PORT), "--session", WB_A], home_a)
        check("C-R6b 重复 --ack 幂等成功（alreadyAcked=True）",
              rc == 0 and "alreadyAcked=True" in so, "rc=%s out=%r" % (rc, so.strip()[:160]))

        # C-R1c 仅跟踪中 → 3
        fake.state.hold_prompts = True
        tf = task_file(tasks, "t-inflight.json",
                       {"clientMessageId": "cm-c-inflight", "text": "cd inflight",
                        "dshSessionId": "sess-c-inflight"})
        rc, so, se = run_dispatch([tf, "CD-在途", "--wait", "--port", str(PORT),
                                   "--session", WB_A], home_a,
                                  env_extra={"DSH_DISPATCH_MAX_ROUNDS": "1",
                                             "DSH_DISPATCH_ROUND_SEC": "2"})
        rid_inf = ""
        for ln in so.splitlines():
            if ln.startswith("requestId:"):
                rid_inf = ln.split(":", 1)[1].strip()
        check("C-R1c --wait 轮次耗尽仍 unknown 时退出 3",
              rc == 3 and bool(rid_inf), "rc=%s rid=%s" % (rc, rid_inf))
        rc, so, se = run_dispatch(["--check", "--port", str(PORT), "--session", WB_A], home_a)
        check("C-R1d 仅跟踪中时 --check 退出 3",
              rc == 3 and "跟踪中" in so, "rc=%s out=%r" % (rc, so.strip()[-200:]))
        # 上游不可达 → 2
        fake.state.hold_prompts = False
        fake.stop()
        rc, so, se = run_dispatch(["--check", "--port", str(PORT), "--session", WB_A], home_a)
        check("C-R1e 通知清单无法核实（查询异常）时 --check 退出 2",
              rc == 2 and "异常" in so, "rc=%s out=%r" % (rc, so.strip()[-200:]))
        fake.start()
        # 恢复上游后把在途项推终态
        st_, pdet = call("GET", "/v2/requests/%s" % rid_inf)
        pid_inf = ((pdet or {}).get("data") or {}).get("request", {}).get("dshPromptRequestId") or ""
        complete_prompt(fake, "sess-c-inflight", pid_inf, "completed", 1)
        rc, so, se = run_dispatch(["--check", "--port", str(PORT), "--session", WB_A], home_a)
        check("C-R1f 在途项转终态后 --check 变为 1（有终态待确认）",
              rc == 1 and rid_inf in so, "rc=%s out=%r" % (rc, so.strip()[-200:]))
        run_dispatch(["--ack", rid_inf, "--port", str(PORT), "--session", WB_A], home_a)
        rc, so, se = run_dispatch(["--check", "--port", str(PORT), "--session", WB_A], home_a)
        check("C-R1g 确认后回到 0 全清", rc == 0, "rc=%s" % rc)

        # C-R3 身份分区
        tf = task_file(tasks, "t-b.json",
                       {"clientMessageId": "cm-c-b", "text": "cd b task",
                        "dshSessionId": "sess-c-b"})
        rc, so, se = run_dispatch([tf, "CD-B身份", "--wait", "--port", str(PORT),
                                   "--session", WB_B], home_b)
        rc_a, so_a, _ = run_dispatch(["--check", "--port", str(PORT), "--session", WB_A], home_a)
        rc_b, so_b, _ = run_dispatch(["--check", "--port", str(PORT), "--session", WB_B], home_b)
        b_rids = [x.get("requestId") for x in ((call("GET", "/v2/notifications/pending?limit=100",
                                                     wb=WB_B)[1] or {}).get("data") or {}).get("items") or []]
        check("C-R3b 两个身份各记各账：A 全清 0，B 有待确认 1",
              rc_a == 0 and rc_b == 1, "A_rc=%s B_rc=%s" % (rc_a, rc_b))
        check("C-R3c A 的 --check 输出里没有 B 的 requestId",
              bool(b_rids) and all(r not in so_a for r in b_rids)
              and any(r in so_b for r in b_rids),
              "A_out=%r b_rids=%s" % (so_a[-160:], b_rids))
        b_items = [x for x in ((call("GET", "/v2/notifications/pending?limit=100",
                                     wb=WB_B)[1] or {}).get("data") or {}).get("items") or []]
        for it in b_items:
            ack(it.get("requestId"), wb=WB_B)
        rc_b, _, _ = run_dispatch(["--check", "--port", str(PORT), "--session", WB_B], home_b)
        check("C-R3d B 确认后也回到 0", rc_b == 0, "B_rc=%s" % rc_b)

        # C-R4 缺 ID 旧账按幂等键核对
        fake.state.hold_prompts = True
        st_, ds, rs = send("sess-c-idem", "cm-c-idem", "cd idem task")
        rid_idem = rs.get("requestId") or ""
        prompt_idem = rs.get("dshPromptRequestId") or ""
        # 手工造一条「缺 requestId」的旧账（模拟中断）
        home_orphan = os.path.join(TMP, "dispatch-orphan")
        os.makedirs(home_orphan, exist_ok=True)
        with io.open(os.path.join(home_orphan, "ledger.jsonl"), "w", encoding="utf-8",
                     newline="\n") as fh:
            fh.write(json.dumps({"at": "12-16 22:00:00", "state": "intent", "wb": WB_A,
                                 "port": PORT, "instanceId": rs.get("instanceId") or "",
                                 "session": "sess-c-idem", "idemKey": "cm-c-idem",
                                 "label": "缺ID旧账"}, ensure_ascii=False) + "\n")
        complete_prompt(fake, "sess-c-idem", prompt_idem, "completed", 1)
        fake.state.hold_prompts = False
        rc, so, se = run_dispatch(["--check", "--port", str(PORT), "--session", WB_A], home_orphan)
        rec = [r for r in read_ledger(home_orphan) if r.get("reconciled")]
        check("C-R4a 缺 ID 旧账按原身份+幂等键核对出唯一 requestId，并补进账",
              rc == 1 and bool(rec) and rec[0].get("requestId") == rid_idem,
              "rc=%s reconciled=%s out=%r" % (rc, bool(rec), so.strip()[-200:]))
        check("C-R4b 核对过程零发送（服务端 accepted 未增加）",
              sum(1 for a in fake.state.accepted if a.get("text") == "cd idem task") == 1,
              "accepted=%d" % sum(1 for a in fake.state.accepted
                                  if a.get("text") == "cd idem task"))
        # 匹配不到 → 待核实 + 退出 2
        home_miss = os.path.join(TMP, "dispatch-miss")
        os.makedirs(home_miss, exist_ok=True)
        accepted_before_miss = len(fake.state.accepted)
        with io.open(os.path.join(home_miss, "ledger.jsonl"), "w", encoding="utf-8",
                     newline="\n") as fh:
            fh.write(json.dumps({"at": "12-16 22:00:00", "state": "intent", "wb": WB_A,
                                 "port": PORT, "instanceId": "", "session": "",
                                 "idemKey": "cm-never-sent", "label": "从未发出"},
                                ensure_ascii=False) + "\n")
        rc, so, se = run_dispatch(["--check", "--port", str(PORT), "--session", WB_A], home_miss)
        check("C-R4c 幂等键在服务端找不到 → 列待核实并退出 2，不盲发",
              rc == 2 and "待核实" in so
              and len(fake.state.accepted) == accepted_before_miss,
              "rc=%s accepted=%d/%d out=%r"
              % (rc, len(fake.state.accepted), accepted_before_miss, so.strip()[-200:]))
        # 无归属旧账：有 requestId 且服务端证明属于本人 → 核实补账；异主 404 → 记 foreign 不算异常
        home_unowned = os.path.join(TMP, "dispatch-unowned")
        os.makedirs(home_unowned, exist_ok=True)
        with io.open(os.path.join(home_unowned, "ledger.jsonl"), "w", encoding="utf-8",
                     newline="\n") as fh:
            fh.write(json.dumps({"at": "12-16 21:00:00", "state": "sent",
                                 "requestId": rid_idem, "label": "无归属本人"},
                                ensure_ascii=False) + "\n")
            fh.write(json.dumps({"at": "12-16 21:00:01", "state": "sent",
                                 "requestId": "req-not-mine-000000", "label": "无归属异主"},
                                ensure_ascii=False) + "\n")
        rc, so, se = run_dispatch(["--check", "--port", str(PORT), "--session", WB_A], home_unowned)
        unowned_rows = [r for r in read_ledger(home_unowned) if r.get("reconciled")]
        check("C-R4d 无归属旧账：本人可见的补归属，异主 404 记非本人、不计入异常",
              "归属已核实" in so and "非本人/已不存在" in so
              and any(r.get("requestId") == rid_idem for r in unowned_rows)
              and rc == 1,
              "rc=%s matched=%s out=%r" % (rc, len(unowned_rows), so.strip()[:260]))

        # C-RW1（复审返工）：无归属旧账补账必须幂等 —— 再跑两次 --check 不许再增行、不再重打
        def _ledger_lines(home):
            p = os.path.join(home, "ledger.jsonl")
            if not os.path.isfile(p):
                return 0
            return sum(1 for ln in io.open(p, encoding="utf-8") if ln.strip())

        def _view_rows(home, rid):
            p = os.path.join(home, "派活台账.md")
            if not os.path.isfile(p):
                return 0
            return sum(1 for ln in io.open(p, encoding="utf-8") if rid in ln)

        lines_after_first = _ledger_lines(home_unowned)
        rc2u, so2u, _ = run_dispatch(["--check", "--port", str(PORT), "--session", WB_A],
                                     home_unowned)
        lines_after_second = _ledger_lines(home_unowned)
        rc3u, so3u, _ = run_dispatch(["--check", "--port", str(PORT), "--session", WB_A],
                                     home_unowned)
        lines_after_third = _ledger_lines(home_unowned)
        check("C-RW1a 无归属旧账连续 3 次 --check：第 1 次增 1 行，第 2、3 次行数不变",
              lines_after_second == lines_after_first
              and lines_after_third == lines_after_first,
              "lines=%d/%d/%d" % (lines_after_first, lines_after_second, lines_after_third))
        check("C-RW1b 第 2、3 次不再打印 [归属已核实]",
              "[归属已核实]" not in so2u and "[归属已核实]" not in so3u,
              "so2_has=%s so3_has=%s" % ("[归属已核实]" in so2u, "[归属已核实]" in so3u))
        check("C-RW1c 第 2、3 次退出码仍=1（仍列出该 requestId，未跳过正常检查）",
              rc2u == 1 and rc3u == 1 and rid_idem in so2u and rid_idem in so3u,
              "rc=%s/%s hit=%s/%s" % (rc2u, rc3u, rid_idem in so2u, rid_idem in so3u))
        check("C-RW1d 派活台账.md 同一 requestId 只 1 行（旧行被已归属行替代，不重复）",
              _view_rows(home_unowned, rid_idem) == 1,
              "view_rows=%d" % _view_rows(home_unowned, rid_idem))
        # 只有幂等键的无归属旧账同样幂等
        home_idem_only = os.path.join(TMP, "dispatch-idemonly")
        os.makedirs(home_idem_only, exist_ok=True)
        with io.open(os.path.join(home_idem_only, "ledger.jsonl"), "w", encoding="utf-8",
                     newline="\n") as fh:
            fh.write(json.dumps({"at": "12-16 21:30:00", "state": "sent",
                                 "idemKey": "cm-c-idem", "label": "只有幂等键的旧账"},
                                ensure_ascii=False) + "\n")
        i1, _, _ = run_dispatch(["--check", "--port", str(PORT), "--session", WB_A],
                                home_idem_only)
        n1 = _ledger_lines(home_idem_only)
        i2, so_i2, _ = run_dispatch(["--check", "--port", str(PORT), "--session", WB_A],
                                    home_idem_only)
        n2 = _ledger_lines(home_idem_only)
        i3, so_i3, _ = run_dispatch(["--check", "--port", str(PORT), "--session", WB_A],
                                    home_idem_only)
        n3 = _ledger_lines(home_idem_only)
        check("C-RW1e 只有幂等键的无归属旧账：3 次 --check 行数只在第 1 次增长",
              n1 == 2 and n2 == 2 and n3 == 2
              and "[归属已核实]" not in so_i2 and "[归属已核实]" not in so_i3,
              "lines=%s/%s/%s rc=%s/%s/%s" % (n1, n2, n3, i1, i2, i3))
        check("C-RW1f 只有幂等键的旧账视图也不重复（该 requestId 只 1 行）",
              _view_rows(home_idem_only, rid_idem) == 1,
              "view_rows=%d" % _view_rows(home_idem_only, rid_idem))

        # C-R5 --resume 合并服务端终态 + 幂等
        home_resume = os.path.join(TMP, "dispatch-resume")
        os.makedirs(home_resume, exist_ok=True)
        fake.state.hold_prompts = True
        st_, dres, rres = send("sess-c-resume", "cm-c-resume", "cd resume task")
        rid_res = rres.get("requestId") or ""
        with io.open(os.path.join(home_resume, "ledger.jsonl"), "w", encoding="utf-8",
                     newline="\n") as fh:
            fh.write(json.dumps({"at": "12-16 22:10:00", "state": "sent", "wb": WB_A,
                                 "port": PORT, "instanceId": rres.get("instanceId") or "",
                                 "session": "sess-c-resume", "idemKey": "cm-c-resume",
                                 "requestId": rid_res, "label": "续查项"},
                                ensure_ascii=False) + "\n")
        complete_prompt(fake, "sess-c-resume", rres.get("dshPromptRequestId") or "",
                        "completed", 1)
        fake.state.hold_prompts = False
        rc, so, se = run_dispatch(["--resume", "--port", str(PORT), "--session", WB_A], home_resume)
        res_file = os.path.join(home_resume, ".results", rid_res + ".json")
        res_body = json.loads(io.open(res_file, encoding="utf-8").read()) if os.path.isfile(res_file) else {}
        accepted_before = len(fake.state.accepted)
        rc2, so2, _ = run_dispatch(["--resume", "--port", str(PORT), "--session", WB_A], home_resume)
        check("C-R5a --resume 补出终态结果文件并退出 0",
              rc == 0 and res_body.get("outcome") == "completed" and rid_res in so,
              "rc=%s res=%s out=%r" % (rc, res_body.get("outcome"), so.strip()[-200:]))
        check("C-R5b 连续两次 --resume 无重复发送、退出 0",
              rc2 == 0 and len(fake.state.accepted) == accepted_before,
              "rc2=%s accepted=%d/%d" % (rc2, len(fake.state.accepted), accepted_before))
        # 「--resume 不自动 ACK」要用服务端事实验：查库看 acked_at 仍为 NULL
        acked_at_after_resume = db_rows(db_path,
                                        "SELECT acked_at FROM pending_notify WHERE request_id=?",
                                        (rid_res,))
        check("C-R6c --resume / --check 不自动 ACK（服务端 acked_at 仍为 NULL）",
              bool(acked_at_after_resume) and acked_at_after_resume[0]["acked_at"] is None,
              "acked_at=%s so2=%r" % (acked_at_after_resume, so2.strip()[-120:]))
        st_a, ack_res = ack(rid_res)
        check("C-R6d 显式 --ack 后才写入 acked_at",
              st_a == 200 and isinstance(((ack_res or {}).get("data") or {}).get("ackedAt"), int),
              "status=%s" % st_a)

        # C-R7 并发落盘互斥 + 原子写
        out("\n## C-R7 并发落盘")
        home_conc = os.path.join(TMP, "dispatch-conc")
        os.makedirs(home_conc, exist_ok=True)
        fake.state.hold_prompts = True
        conc = []
        for i in range(2):
            st_, dc, rc_ = send("sess-c-conc-%d" % i, "cm-c-conc-%d" % i, "cd conc %d" % i)
            conc.append((rc_.get("requestId") or "", "sess-c-conc-%d" % i,
                         rc_.get("dshPromptRequestId") or ""))
        with io.open(os.path.join(home_conc, "ledger.jsonl"), "w", encoding="utf-8",
                     newline="\n") as fh:
            for rid, sid, _p in conc:
                fh.write(json.dumps({"at": "12-16 22:20:00", "state": "sent", "wb": WB_A,
                                     "port": PORT, "instanceId": rres.get("instanceId") or "",
                                     "session": sid, "idemKey": "cm-c-conc",
                                     "requestId": rid, "label": "并发项"},
                                    ensure_ascii=False) + "\n")
        for rid, sid, p in conc:
            complete_prompt(fake, sid, p, "completed", 1)
        fake.state.hold_prompts = False
        codes = []
        outs = []

        def worker():
            rc_w, so_w, _ = run_dispatch(["--resume", "--port", str(PORT), "--session", WB_A],
                                         home_conc)
            codes.append(rc_w)
            outs.append(so_w)

        ths = [threading.Thread(target=worker) for _ in range(3)]
        [t.start() for t in ths]
        [t.join() for t in ths]
        tmp_left = []
        for dirpath, _dirnames, filenames in os.walk(os.path.join(home_conc, ".results")):
            tmp_left.extend(f for f in filenames if f.endswith(".tmp"))
        parsed_ok = True
        for rid, _sid, _p in conc:
            p = os.path.join(home_conc, ".results", rid + ".json")
            if not os.path.isfile(p):
                parsed_ok = False
                continue
            try:
                json.loads(io.open(p, encoding="utf-8").read())
            except ValueError:
                parsed_ok = False
        ledger_json_ok = True
        for ln in io.open(os.path.join(home_conc, "ledger.jsonl"), encoding="utf-8"):
            ln = ln.strip()
            if not ln:
                continue
            try:
                json.loads(ln)
            except ValueError:
                ledger_json_ok = False
        check("C-R7a 三进程并发 --resume：退出码全 0、结果文件完整可解析、无残留 .tmp",
              codes and all(c == 0 for c in codes) and parsed_ok and not tmp_left,
              "codes=%s parsed=%s tmp=%s" % (codes, parsed_ok, tmp_left))
        check("C-R7b 并发写后台账每行仍是完整 JSON（互斥生效）",
              ledger_json_ok, "ledger_json_ok=%s" % ledger_json_ok)
        for rid, _sid, _p in conc:
            ack(rid)

        # C-R2c 空账但服务端有待收：--check 必须查服务端并报 1
        out("\n## C-R2c 空账也查服务端")
        home_empty = os.path.join(TMP, "dispatch-empty")
        os.makedirs(home_empty, exist_ok=True)
        st_, de, re_ = send("sess-c-noledger", "cm-c-noledger", "no ledger task")
        rid_nl = re_.get("requestId") or ""
        complete_prompt(fake, "sess-c-noledger", re_.get("dshPromptRequestId") or "", "completed", 1)
        rc, so, se = run_dispatch(["--check", "--port", str(PORT), "--session", WB_A], home_empty)
        check("C-R2c 本地空账但服务端有待收 → --check 仍退出 1 并列出该 requestId",
              rc == 1 and rid_nl in so and "本地账未记" in so,
              "rc=%s out=%r" % (rc, so.strip()[-240:]))
        ack(rid_nl)

    finally:
        stop_proc(proc)
        fake.stop()

    out("\n===== 结果 =====")
    passed = sum(1 for _, ok in RESULTS if ok)
    for name, ok in RESULTS:
        out(("PASS " if ok else "FAIL ") + name)
    out("合计：%d/%d 通过" % (passed, len(RESULTS)))
    log_path = os.path.join(TMP, "v222-stage-cd-accept.log")
    with io.open(log_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(LOG))
    out("日志：%s" % log_path)
    _rc = _H223_OBJ.verdict()[0]
    if _rc == 0 and passed != len(RESULTS):
        _rc = 7
    return _rc


if __name__ == "__main__":
    sys.exit(main())
