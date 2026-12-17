# -*- coding: utf-8 -*-
"""复核证据 §9.5-9 的口径：无归属行被并入他人账后，当前身份是否还会打印/核实。

场景：账里同时有 (wb=B, requestId=X) 已归属行 与 (wb=空, requestId=X) 无归属行；
用 A 身份跑 --check，观察 stdout 是否出现「归属已核实」/「非本人」，以及行数是否增长。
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
TMP = os.path.join(ROOT, "临时", "本次2.1.22-20261216", "v222-crw1b-fixture")
PORT = 18828
FAKE_PORT = 18838
BASE = "http://127.0.0.1:%d" % PORT
DISPATCH = os.path.join(ROOT, "_tools", "dispatch.py")

sys.path.insert(0, SRC)
from tests.fake_dsh import FakeDsh  # noqa: E402
from _harness223 import Harness as _H223  # noqa: E402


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


def _h223_harness():
    """2.1.23 阶段 E：SCROSS 的 harness（3 条硬判定，走统一退出码口径）。"""
    return _H223("iso_SCROSS", expect_count=3,
                 required_ids=["SCROSS-1", "SCROSS-2", "SCROSS-3"])


def call(method, path, body=None, wb="wb-x", timeout=30.0):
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
    raise SystemExit("实例未起：%s" % BASE)


def run_cmd(args, home, session):
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["DSH_DISPATCH_HOME"] = home
    env.setdefault("DSH_DISPATCH_MAX_ROUNDS", "1")
    env.setdefault("DSH_DISPATCH_ROUND_SEC", "1")
    cmd = [sys.executable, (_e2e_dispatch() or DISPATCH)] + list(args)
    if "--session" not in args:
        cmd += ["--session", session]
    p = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, timeout=120)
    return p.returncode, p.stdout.decode("utf-8", "replace")


def lines(home):
    p = os.path.join(home, "ledger.jsonl")
    return 0 if not os.path.isfile(p) else sum(
        1 for ln in io.open(p, encoding="utf-8") if ln.strip())


def main() -> int:
    if os.path.isdir(TMP):
        shutil.rmtree(TMP, ignore_errors=True)
    os.makedirs(TMP, exist_ok=True)
    data_dir = os.path.join(TMP, "data")
    os.makedirs(data_dir, exist_ok=True)
    with io.open(os.path.join(data_dir, "runtime.json"), "w", encoding="utf-8",
                 newline="\n") as fh:
        json.dump({"port": PORT, "apiVersion": "2", "protocolVersion": "2",
                   "note": "crw1b"}, fh)
    fake = FakeDsh(port=FAKE_PORT)
    fake.start()
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.Popen(_app_prefix() + [ "--port", str(PORT),
                             "--data-dir", data_dir, "--no-tray"],
                            cwd=SRC, env=env, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    rc_fail = 0
    try:
        wait_up()
        call("POST", "/v2/connection", {"browserAccessUrl": fake.access_url()}, timeout=20)
        # B 身份造一条终态请求
        st_, p = call("POST", "/v2/send",
                      {"clientMessageId": "cm-crw1b", "text": "crw1b task",
                       "dshSessionId": "sess-crw1b"}, wb="wb-crw1b-B")
        req = ((p or {}).get("data") or {}).get("request") or {}
        rid = req.get("requestId") or ""
        fake.state.add_record("sess-crw1b", "turn/start", {"turn": 1})
        fake.state.add_record("sess-crw1b", "user/message",
                              {"role": "user", "source": {"kind": "user",
                                                          "rpcId": req.get("dshPromptRequestId")},
                               "content": [{"type": "text", "text": "crw1b"}]})
        fake.state.add_record("sess-crw1b", "turn/end",
                              {"turn": 1, "reason": {"kind": "completed"}})
        print("B 的请求：rid=%s status=%s" % (rid, st_))

        home = os.path.join(TMP, "home-cross")
        os.makedirs(home, exist_ok=True)
        with io.open(os.path.join(home, "ledger.jsonl"), "w", encoding="utf-8",
                     newline="\n") as fh:
            fh.write(json.dumps({"at": "12-16 21:00:00", "state": "completed",
                                 "wb": "wb-crw1b-B", "requestId": rid,
                                 "label": "B已归属"}, ensure_ascii=False) + "\n")
            fh.write(json.dumps({"at": "12-16 21:00:01", "state": "sent",
                                 "requestId": rid, "label": "无归属旧行"},
                                ensure_ascii=False) + "\n")
        before = lines(home)
        # A 身份跑：这条 rid 归属 B，A 不该核实、不该打印非本人
        rc_a, so_a = run_cmd(["--check", "--port", str(PORT)], home, "wb-crw1b-A")
        after_a = lines(home)
        print("A 视角 rc=%d 行数 %d→%d" % (rc_a, before, after_a))
        print("A stdout has归属已核实=%s has非本人=%s"
              % ("[归属已核实]" in so_a, "非本人" in so_a))
        print("--- A stdout ---")
        print(so_a.rstrip())
        # 再跑 B 身份：应能看到该 requestId 待确认（并集已归属 entry 在 B 名下）
        rc_b, so_b = run_cmd(["--check", "--port", str(PORT)], home, "wb-crw1b-B")
        print("\nB 视角 rc=%d has rid=%s" % (rc_b, rid in so_b))
        print("--- B stdout ---")
        print(so_b.rstrip())
        # 2.1.23 阶段 E（OBS-E2）：把原来的「单一 ok 自累加」拆成 3 条硬判定，
        # 走 _harness223 口径（0 全过 / 1 FAIL / 3 崩溃 / 5 零断言 / 6 缺必测 / 7 数量不符）。
        # 判定实质不变：A 不重复核实不写账、B 仍能看到该 request、账本行数不被 A 改动。
        H = _h223_harness()
        H.check("SCROSS-1 A 视角不重复核实（stdout 无 [归属已核实]）",
                "[归属已核实]" not in so_a,
                "has归属已核实=%s" % ("[归属已核实]" in so_a))
        H.check("SCROSS-2 A 视角不写账（ledger 行数不变）",
                after_a == before, "行数 %d→%d" % (before, after_a))
        H.check("SCROSS-3 B 视角仍能看到该 requestId",
                rid in so_b, "rid=%s" % rid)
        ok = all(r[2] for r in H.results)
        print("\n结论：A 不重复核实、不写账；B 仍能看到该 request = %s" % ok)
        rc_fail = H.verdict()[0]
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=10)
        except Exception:  # noqa: BLE001
            proc.kill()
        fake.stop()
    shutil.rmtree(TMP, ignore_errors=True)
    return rc_fail


if __name__ == "__main__":
    sys.exit(main())
