# -*- coding: utf-8 -*-
"""C-RW1 返工探针：无归属旧账连续 --check / --resume 是否重复补账。

复现协调方 probe_unowned.py 的场景（隔离 18827 + 假上游 18837 + 独立台账目录），
两种旧账各验：①只有 requestId ②只有幂等键（服务端唯一命中）。
对每种连续跑 3 次 --check、2 次 --resume，记录 ledger 行数、reconciled 行数、
是否重复打印 [归属已核实]、视图里同一 requestId 出现几行。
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

SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # 源码\
ROOT = os.path.dirname(SRC)                                        # 看门狗2.0\
TMP = os.path.join(ROOT, "临时", "本次2.1.22-20261216", "v222-crw1-fixture")
PORT = 18827
FAKE_PORT = 18837
BASE = "http://127.0.0.1:%d" % PORT
WB = "wb-crw1-A"
DISPATCH = os.path.join(ROOT, "_tools", "dispatch.py")

LOG: list[str] = []
import sys as _sys_iso
import os as _os_iso
_HERE_ISO = _os_iso.path.dirname(_os_iso.path.abspath(__file__))
if _HERE_ISO not in _sys_iso.path:
    _sys_iso.path.insert(0, _HERE_ISO)
from _harness223 import Harness as _H223

RESULTS: list[tuple] = []
_H223_OBJ = _H223("iso_S19", expect_count=19)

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


def call(method: str, path: str, body=None, wb=WB, timeout: float = 30.0):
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


def wait_up(seconds=25.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            if call("GET", "/status", wb=None, timeout=2)[0] == 200:
                return
        except Exception:  # noqa: BLE001
            time.sleep(0.25)
    raise SystemExit("隔离实例未启动：%s" % BASE)


def start_proc(data_dir: str):
    os.makedirs(data_dir, exist_ok=True)
    with io.open(os.path.join(data_dir, "runtime.json"), "w", encoding="utf-8",
                 newline="\n") as fh:
        json.dump({"port": PORT, "apiVersion": "2", "protocolVersion": "2",
                   "note": "crw1 fixture"}, fh)
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.Popen(_app_prefix() + [
                             "--port", str(PORT), "--data-dir", data_dir, "--no-tray"],
                            cwd=SRC, env=env, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    wait_up()
    return proc


def stop_proc(proc):
    try:
        proc.terminate()
        proc.wait(timeout=10)
    except Exception:  # noqa: BLE001
        try:
            proc.kill()
        except Exception:
            pass


def run_cmd(args, home):
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["DSH_DISPATCH_HOME"] = home
    env.setdefault("DSH_DISPATCH_MAX_ROUNDS", "1")
    env.setdefault("DSH_DISPATCH_ROUND_SEC", "1")
    p = subprocess.run([sys.executable, (_e2e_dispatch() or DISPATCH)] + list(args), cwd=ROOT, env=env,
                       capture_output=True, timeout=120)
    return p.returncode, p.stdout.decode("utf-8", "replace")


def ledger_stats(home):
    path = os.path.join(home, "ledger.jsonl")
    if not os.path.isfile(path):
        return 0, 0
    total = reconciled = 0
    for ln in io.open(path, encoding="utf-8"):
        ln = ln.strip()
        if not ln:
            continue
        total += 1
        try:
            if json.loads(ln).get("reconciled"):
                reconciled += 1
        except ValueError:
            pass
    return total, reconciled


def view_rows_for(home, rid):
    path = os.path.join(home, "派活台账.md")
    if not os.path.isfile(path):
        return 0
    return sum(1 for ln in io.open(path, encoding="utf-8") if rid in ln)


def complete(fake, sid, pid, turn=1):
    fake.state.add_record(sid, "turn/start", {"turn": turn})
    fake.state.add_record(sid, "user/message",
                          {"role": "user", "source": {"kind": "user", "rpcId": pid},
                           "content": [{"type": "text", "text": "crw1"}]})
    fake.state.add_record(sid, "turn/end", {"turn": turn, "reason": {"kind": "completed"}})


def main() -> int:
    if os.path.isdir(TMP):
        shutil.rmtree(TMP, ignore_errors=True)
    os.makedirs(TMP, exist_ok=True)
    out("# C-RW1 返工探针 · %s" % time.strftime("%Y-%m-%d %H:%M:%S"))
    out("隔离端口：watchdog=%d / fakeDsh=%d；目录=%s" % (PORT, FAKE_PORT, TMP))

    data_dir = os.path.join(TMP, "data")
    fake = FakeDsh(port=FAKE_PORT)
    fake.start()
    proc = None
    try:
        proc = start_proc(data_dir)
        call("POST", "/v2/connection", {"browserAccessUrl": fake.access_url()}, timeout=20)

        # 造两条已完成请求，供两类旧账核对
        made = {}
        for tag in ("rid", "idem"):
            cm = "cm-crw1-%s" % tag
            st_, payload = call("POST", "/v2/send",
                                {"clientMessageId": cm, "text": "crw1 task %s" % tag,
                                 "dshSessionId": "sess-crw1-%s" % tag})
            req = ((payload or {}).get("data") or {}).get("request") or {}
            if st_ != 200 or not req.get("requestId"):
                raise SystemExit("造请求失败：%s %s" % (st_, payload))
            complete(fake, "sess-crw1-%s" % tag, req.get("dshPromptRequestId") or "")
            made[tag] = {"rid": req["requestId"], "cm": cm,
                         "inst": req.get("instanceId") or "",
                         "sid": "sess-crw1-%s" % tag}
            time.sleep(0.02)
        out("已造两条终态请求：rid=%s idem=%s"
            % (made["rid"]["rid"], made["idem"]["rid"]))

        # ---------- 场景 1：只有 requestId 的无归属旧账 ----------
        out("\n## 场景 1 无归属旧账（只有 requestId）")
        home1 = os.path.join(TMP, "home-rid")
        os.makedirs(home1, exist_ok=True)
        with io.open(os.path.join(home1, "ledger.jsonl"), "w", encoding="utf-8",
                     newline="\n") as fh:
            fh.write(json.dumps({"at": "12-16 21:00:00", "state": "sent",
                                 "requestId": made["rid"]["rid"], "label": "无归属探针"},
                                ensure_ascii=False) + "\n")
        rows, stats = [], []
        for i in range(3):
            rc, so = run_cmd(["--check", "--port", str(PORT), "--session", WB], home1)
            total, rec = ledger_stats(home1)
            rows.append((i + 1, rc, total, rec, so.count("[归属已核实]")))
            stats.append((rc, total, rec, so))
            out("  check#%d rc=%d ledger_lines=%d reconciled=%d 归属已核实打印=%d"
                % (i + 1, rc, total, rec, so.count("[归属已核实]")))
        check("1a 第 1 次 --check 只增 1 行（1→2）",
              rows[0][2] == 2 and rows[0][3] == 1, "lines=%d rec=%d" % (rows[0][2], rows[0][3]))
        check("1b 第 2、3 次 --check 行数不再变化（都=2）",
              rows[1][2] == 2 and rows[2][2] == 2,
              "lines=%s" % [r[2] for r in rows])
        check("1c reconciled 行数稳定在 1（不再追加）",
              rows[1][3] == 1 and rows[2][3] == 1, "rec=%s" % [r[3] for r in rows])
        check("1d 第 2 次起不再打印 [归属已核实]",
              rows[1][4] == 0 and rows[2][4] == 0,
              "prints=%s" % [r[4] for r in rows])
        check("1e 三次退出码都=1（有终态待确认，未被跳过）",
              all(r[1] == 1 for r in rows), "rc=%s" % [r[1] for r in rows])
        check("1f 第 2、3 次仍列出该 requestId（没有为去重跳过正常检查）",
              rows[1][4] == 0 and made["rid"]["rid"] in stats[1][3]
              and made["rid"]["rid"] in stats[2][3],
              "hit2=%s hit3=%s" % (made["rid"]["rid"] in stats[1][3],
                                   made["rid"]["rid"] in stats[2][3]))
        vrows = view_rows_for(home1, made["rid"]["rid"])
        check("1g 派活台账.md 同一 requestId 只 1 行（旧行被已归属行替代显示）",
              vrows == 1, "view_rows=%d" % vrows)

        # ---------- 场景 2：只有幂等键的无归属旧账 ----------
        out("\n## 场景 2 无归属旧账（只有幂等键）")
        home2 = os.path.join(TMP, "home-idem")
        os.makedirs(home2, exist_ok=True)
        with io.open(os.path.join(home2, "ledger.jsonl"), "w", encoding="utf-8",
                     newline="\n") as fh:
            fh.write(json.dumps({"at": "12-16 21:00:00", "state": "sent",
                                 "idemKey": made["idem"]["cm"], "label": "无归属幂等探针"},
                                ensure_ascii=False) + "\n")
        rows2 = []
        for i in range(3):
            rc, so = run_cmd(["--check", "--port", str(PORT), "--session", WB], home2)
            total, rec = ledger_stats(home2)
            rows2.append((rc, total, rec, so.count("[归属已核实]")))
            out("  check#%d rc=%d ledger_lines=%d reconciled=%d 归属已核实打印=%d"
                % (i + 1, rc, total, rec, so.count("[归属已核实]")))
        check("2a 第 1 次 --check 只增 1 行（1→2）",
              rows2[0][1] == 2 and rows2[0][2] == 1,
              "lines=%d rec=%d" % (rows2[0][1], rows2[0][2]))
        check("2b 第 2、3 次行数不再变化", rows2[1][1] == 2 and rows2[2][1] == 2,
              "lines=%s" % [r[1] for r in rows2])
        check("2c 第 2 次起不再打印 [归属已核实]",
              rows2[1][3] == 0 and rows2[2][3] == 0, "prints=%s" % [r[3] for r in rows2])
        vrows2 = view_rows_for(home2, made["idem"]["rid"])
        check("2d 派活台账.md 同一 requestId 只 1 行", vrows2 == 1, "view_rows=%d" % vrows2)

        # ---------- 场景 3：--resume 同样不重复补账 ----------
        out("\n## 场景 3 --resume 不重复补账")
        home3 = os.path.join(TMP, "home-resume")
        os.makedirs(home3, exist_ok=True)
        with io.open(os.path.join(home3, "ledger.jsonl"), "w", encoding="utf-8",
                     newline="\n") as fh:
            fh.write(json.dumps({"at": "12-16 21:00:00", "state": "sent",
                                 "requestId": made["rid"]["rid"], "label": "resume 探针"},
                                ensure_ascii=False) + "\n")
        r3 = []
        for i in range(2):
            rc, so = run_cmd(["--resume", "--port", str(PORT), "--session", WB], home3)
            total, rec = ledger_stats(home3)
            r3.append((rc, total, rec, so.count("[归属已核实]")))
            out("  resume#%d rc=%d ledger_lines=%d reconciled=%d 归属已核实打印=%d"
                % (i + 1, rc, total, rec, so.count("[归属已核实]")))
        check("3a 两次 --resume 行数不增（第 2 次 = 第 1 次）",
              r3[0][1] == r3[1][1], "lines=%s" % [x[1] for x in r3])
        check("3a2 第 1 次 --resume 只补 1 行归属（reconciled 稳定在 1）",
              r3[0][2] == 1 and r3[1][2] == 1, "rec=%s" % [x[2] for x in r3])
        check("3b 第 2 次 --resume 不再打印 [归属已核实]",
              r3[1][3] == 0, "prints=%s" % [x[3] for x in r3])
        check("3c 两次 --resume 退出码都=0", all(x[0] == 0 for x in r3),
              "rc=%s" % [x[0] for x in r3])

        # ---------- 场景 4：补账只补归属、不改终态 ----------
        out("\n## 场景 4 补账只补归属，不改终态")
        conn = sqlite3.connect(os.path.join(data_dir, "watchdog.db"))
        try:
            conn.row_factory = sqlite3.Row
            row = dict(conn.execute("SELECT outcome, updated_at FROM request WHERE request_id=?",
                                    (made["rid"]["rid"],)).fetchone())
        finally:
            conn.close()
        rec_entries = [json.loads(ln) for ln in io.open(os.path.join(home1, "ledger.jsonl"),
                                                        encoding="utf-8") if ln.strip()]
        rec_entry = [e for e in rec_entries if e.get("reconciled")]
        check("4a 补账行只带归属/定位字段，state 与请求终态一致（completed）",
              len(rec_entry) == 1 and rec_entry[0].get("state") == "completed"
              and rec_entry[0].get("wb") == WB and rec_entry[0].get("reconciled") is True,
              json.dumps(rec_entry[0] if rec_entry else {}, ensure_ascii=False)[:220])
        check("4b 服务端请求 outcome 仍为 completed（补账没改终态）",
              row.get("outcome") == "completed", "outcome=%s" % row.get("outcome"))

        # ---------- 场景 5：foreign(404) 仍不写账、不计异常 ----------
        out("\n## 场景 5 foreign(404) 不写账、不计异常")
        home5 = os.path.join(TMP, "home-foreign")
        os.makedirs(home5, exist_ok=True)
        with io.open(os.path.join(home5, "ledger.jsonl"), "w", encoding="utf-8",
                     newline="\n") as fh:
            fh.write(json.dumps({"at": "12-16 21:00:00", "state": "sent",
                                 "requestId": "req-not-mine-000000", "label": "异主探针"},
                                ensure_ascii=False) + "\n")
        before5 = ledger_stats(home5)
        rc5, so5 = run_cmd(["--check", "--port", str(PORT), "--session", WB], home5)
        after5 = ledger_stats(home5)
        check("5a foreign(404) 不写账（行数 1→1，无 reconciled）",
              before5[0] == 1 and after5[0] == 1 and after5[1] == 0,
              "before=%s after=%s" % (before5, after5))
        check("5b foreign(404) 不计异常（退出码不是 2，且 stdout 标非本人）",
              rc5 != 2 and "非本人" in so5, "rc=%s out=%r" % (rc5, so5.strip()[:200]))

    finally:
        if proc is not None:
            stop_proc(proc)
        fake.stop()

    out("\n===== 结果 =====")
    passed = sum(1 for _, ok in RESULTS if ok)
    for name, ok in RESULTS:
        out(("PASS " if ok else "FAIL ") + name)
    out("合计：%d/%d 通过" % (passed, len(RESULTS)))
    log_path = os.path.join(TMP, "crw1-probe.log")
    with io.open(log_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(LOG))
    out("日志：%s" % log_path)
    _rc = _H223_OBJ.verdict()[0]
    if _rc == 0 and passed != len(RESULTS):
        _rc = 7
    return _rc


if __name__ == "__main__":
    sys.exit(main())
