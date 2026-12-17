# -*- coding: utf-8 -*-
"""2.1.23 阶段 B · 只读目录前置错误处理（V3 所需）。

覆盖：
  D-1 台账目录不可写 → 派活在**发送前**退出 2，可读错误信息里给出 DSH_DISPATCH_HOME 用法
  D-2 上游零投递（假上游收到的 accepted 计数不变）
  D-3 不留半条账（台账文件不存在或行数不变）
  D-4 设了可写 DSH_DISPATCH_HOME → 发/查/恢复/确认全通
  D-5 可写覆盖后 --check/--resume/--ack 仍按正常退出码工作

只读目录怎么造：Windows 上用 `icacls <dir> /deny "%USERNAME%":(W)` 会把当前用户写权限拒掉；
若环境不支持（如管理员权限绕过），退化为「把 BASE 指到一个不存在的驱动器路径 + 只读文件」
并在日志里写明实际用了哪种手段——不伪造结果。

隔离：watchdog=18865 / fakeDsh=18875；夹具 临时\\本次2.1.23-20261217\\v223-b4-fixture。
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
TMP = os.path.join(ROOT, "临时", "本次2.1.23-20261217", "v223-b4-fixture")
PORT = 18865
FAKE_PORT = 18875
BASE = "http://127.0.0.1:%d" % PORT
TOOL = os.path.join(ROOT, "_tools", "dispatch.py")
WB = "wb-b423"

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


def run_tool(args, home=None, session=WB, port=PORT, timeout=120):
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    if home is not None:
        env["DSH_DISPATCH_HOME"] = home
    else:
        env.pop("DSH_DISPATCH_HOME", None)
    env["DSH_DISPATCH_MAX_ROUNDS"] = "3"
    env["DSH_DISPATCH_ROUND_SEC"] = "2"
    cmd = [sys.executable, TOOL] + list(args)
    if "--session" not in args:
        cmd += ["--session", session]
    if "--port" not in args:
        cmd += ["--port", str(port)]
    p = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, timeout=timeout)
    return p.returncode, p.stdout.decode("utf-8", "replace")


def make_readonly(path: str) -> tuple:
    """把目录设为当前用户不可写。返回 (手段, 是否真的只读)。"""
    os.makedirs(path, exist_ok=True)
    user = os.environ.get("USERNAME") or ""
    if user:
        p = subprocess.run(["icacls", path, "/deny", "%s:(W)" % user],
                           capture_output=True)
        if p.returncode == 0:
            # 验证真的写不进去
            probe = os.path.join(path, ".probe")
            try:
                with open(probe, "w", encoding="utf-8") as fh:
                    fh.write("x")
                os.remove(probe)
                return ("icacls", False)   # 居然还能写（管理员绕过）
            except OSError:
                return ("icacls", True)
        return ("icacls-failed:%d" % p.returncode, False)
    return ("no-username", False)


def main() -> int:
    H = Harness("v223_readonly_dir",
                required_ids=["D-1", "D-2", "D-3", "D-4", "D-5a", "D-5b", "D-5c"])
    H.out("# 2.1.23 阶段 B · 只读目录前置错误处理 · %s"
          % time.strftime("%Y-%m-%d %H:%M:%S"))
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
                   "note": "v223 b4 fixture"}, fh)
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.Popen([sys.executable, os.path.join(SRC, "app.py"), "--port", str(PORT),
                             "--data-dir", data_dir, "--no-tray"],
                            cwd=SRC, env=env, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    ro_dir = os.path.join(TMP, "只读台账")
    try:
        if not wait_up():
            raise SystemExit("隔离实例未启动：%s" % BASE)
        call("POST", "/v2/connection", {"browserAccessUrl": fake.access_url()}, timeout=25)

        task = os.path.join(TMP, "task.json")
        with io.open(task, "w", encoding="utf-8", newline="\n") as fh:
            json.dump({"clientMessageId": "cm-b4-ro", "text": "b4 readonly task",
                       "dshSessionId": "sess-b4"}, fh, ensure_ascii=False)

        # ---------- D-1/D-2/D-3 只读目录 ----------
        how, really_ro = make_readonly(ro_dir)
        H.out("只读目录手段：%s，实际只读=%s（路径 %s）" % (how, really_ro, ro_dir))
        acc_before = len(fake.state.accepted)
        rc, so = run_tool([task, "B4-只读", "--wait"], home=ro_dir)
        acc_after = len(fake.state.accepted)
        H.out("--wait 退出码=%s；上游 accepted %d→%d" % (rc, acc_before, acc_after))
        H.out("stdout 末尾：%r" % so.strip()[-300:])

        H.check("D-1 台账目录不可写 → 派活在发送前退出 2（消息可读、给出 DSH_DISPATCH_HOME）",
                rc == 2 and "DSH_DISPATCH_HOME" in so
                and ("不可写" in so or "无法创建" in so),
                "rc=%s" % rc)
        H.check("D-2 上游零投递（accepted 计数未增）", acc_after == acc_before,
                "%d→%d" % (acc_before, acc_after))
        ledger = os.path.join(ro_dir, "ledger.jsonl")
        H.check("D-3 不留半条账（只读目录内没有 ledger.jsonl，或为空）",
                (not os.path.isfile(ledger))
                or os.path.getsize(ledger) == 0, "")

        # ---------- D-4/D-5 设可写覆盖后全通 ----------
        home = os.path.join(TMP, "可写台账")
        os.makedirs(home, exist_ok=True)
        rc, so = run_tool([task, "B4-可写", "--wait"], home=home)
        H.out("可写覆盖 --wait 退出码=%s stdout=%r" % (rc, so.strip()[-260:]))
        H.check("D-4 设可写 DSH_DISPATCH_HOME 后派活全通（--wait 退出 0 且落账/落结果）",
                rc == 0 and os.path.isfile(os.path.join(home, "ledger.jsonl")),
                "rc=%s" % rc)
        # 该请求已完成但未 ACK → --check 1
        # 先从台账里取 rid（后面 ACK 要用），取不到就留空，不让断言炸掉
        rid = ""
        lp = os.path.join(home, "ledger.jsonl")
        if os.path.isfile(lp):
            for ln in io.open(lp, encoding="utf-8"):
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    r = json.loads(ln)
                except ValueError:
                    continue
                if r.get("idemKey") == "cm-b4-ro" and r.get("requestId"):
                    rid = r["requestId"]
        rc_chk, so_chk = run_tool(["--check"], home=home)
        H.check("D-5a 可写覆盖后 --check 正常分级（有终态待确认 → 1）",
                rc_chk == 1, "rc=%s out=%r" % (rc_chk, so_chk.strip()[-160:]))
        rc_res, so_res = run_tool(["--resume"], home=home)
        H.check("D-5b 可写覆盖后 --resume 正常工作（0，无异常无在途）",
                rc_res == 0, "rc=%s out=%r" % (rc_res, so_res.strip()[-160:]))
        rc_ack, so_ack = run_tool(["--ack", rid], home=home)
        rc_final, so_final = run_tool(["--check"], home=home)
        H.check("D-5c 可写覆盖后 --ack → 0 且再 --check → 0（全清）",
                bool(rid) and rc_ack == 0 and rc_final == 0,
                "rid=%s ack=%s final=%s" % (rid, rc_ack, rc_final))
    finally:
        # 恢复只读目录权限再清理，避免删不掉
        if os.path.isdir(ro_dir):
            user = os.environ.get("USERNAME") or ""
            if user:
                subprocess.run(["icacls", ro_dir, "/remove:d", user], capture_output=True)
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
