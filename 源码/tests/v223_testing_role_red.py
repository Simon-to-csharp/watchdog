# -*- coding: utf-8 -*-
"""2.1.23 A3：testing 角色现状反例（RED，阶段 C 转绿）。

只打现网只读 + 一个隔离实例，记录「当前 testing 不存在、建会话被拒」的事实，
不修改任何配置（不写 roles、不改 revision）。

RED 判定：本脚本用「期望 testing 已经可用」的断言写，所以现在应当 FAIL。
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

PROJ = r"D:\AI\ToolSpace\015-DSH看门狗"
ROOT2 = os.path.join(PROJ, "看门狗2.0")
TMP = os.path.join(ROOT2, "临时", "本次2.1.23-20261217")
LOG: list = []
RESULTS: list = []

sys.path.insert(0, os.path.join(ROOT2, "源码"))
from tests._harness223 import Harness  # noqa: E402

PROD = "http://127.0.0.1:7790"
WB = "wb-223a-testing-probe"
PORT_ISO = 18862
ISO = "http://127.0.0.1:%d" % PORT_ISO


def out(line=""):
    print(line)
    LOG.append(line)


def call(base, method, path, body=None, wb=WB, timeout=40.0):
    data = None
    hdrs = {}
    if wb:
        hdrs["X-Wb-Session-Id"] = wb
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, headers=hdrs, method=method)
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


def wait_up(base, seconds=60.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if call(base, "GET", "/status", wb=None, timeout=2)[0] == 200:
            return True
        time.sleep(0.4)
    return False


def main() -> int:
    h = Harness("v223_testing_red", required_ids=["T-1", "T-2", "T-3", "T-4", "T-5"])
    h.out("# 2.1.23 A3 testing 角色现状反例 · %s" % time.strftime("%Y-%m-%d %H:%M:%S"))
    h.out("现网只读：%s  隔离实例：%s" % (PROD, ISO))

    # ---------- 现网只读事实 ----------
    st, c = call(PROD, "GET", "/v2/config")
    cd = (c or {}).get("data") or {}
    roles = cd.get("roles") or {}
    h.out("现网 /v2/config roles keys = %s  revision=%s"
          % (sorted(roles.keys()), cd.get("revision")))
    h.out("  thinking=%s" % json.dumps(roles.get("thinking"), ensure_ascii=False))
    h.out("  coding  =%s" % json.dumps(roles.get("coding"), ensure_ascii=False))

    # 期望（阶段 C 之后）：roles 里有 testing 键且指向用户指定组合
    eff = roles.get("testing") or {}
    h.check("T-1 GET /v2/config 的 roles 含 testing 键（阶段 C 后应为 magpie/workbuddy-ai/hy4flash-free）",
            isinstance(roles.get("testing"), dict)
            and eff.get("provider") == "magpie"
            and eff.get("model") == "workbuddy-ai/hy4flash-free",
            "testing=%s" % json.dumps(roles.get("testing"), ensure_ascii=False))

    # 现网 role=testing 建会话
    st_cs, cr = call(PROD, "POST", "/v2/sessions",
                     {"operationId": "op-223a-probe-prod-%d" % int(time.time() * 1000),
                      "workspaceId": cd.get("defaultWorkspaceId")
                      or "638fc020-1429-46ca-8a10-cf245bfd6eb4",
                      "role": "testing"}, timeout=60)
    perr = (cr or {}).get("error") or {}
    h.out("现网 POST /v2/sessions role=testing => status=%s code=%s message=%s"
          % (st_cs, perr.get("code"), perr.get("message")))
    h.check("T-2 现网可按 role=testing 建会话（当前被拒 = RED 证据）",
            st_cs in (200, 201) and not perr.get("code"),
            "status=%s code=%s" % (st_cs, perr.get("code")))

    # ---------- 隔离实例（纯源码态，仅为记录 testing 被拒事实）----------
    data_dir = os.path.join(TMP, "testing-probe-data")
    os.makedirs(data_dir, exist_ok=True)
    with io.open(os.path.join(data_dir, "runtime.json"), "w", encoding="utf-8",
                 newline="\n") as fh:
        json.dump({"port": PORT_ISO, "apiVersion": "2", "protocolVersion": "2",
                   "note": "v223 testing probe"}, fh)
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.Popen(
        [sys.executable, os.path.join(ROOT2, "源码", "app.py"), "--port", str(PORT_ISO),
         "--data-dir", data_dir, "--no-tray"],
        cwd=os.path.join(ROOT2, "源码"), env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        if not wait_up(ISO):
            h.check("T-3 隔离实例启动", False, ISO)
        else:
            h.check("T-3 隔离实例启动（18862）", True)
            st_i, c_i = call(ISO, "GET", "/v2/config")
            roles_i = (((c_i or {}).get("data") or {}).get("roles") or {})
            h.out("隔离实例 fresh 库 roles keys = %s" % sorted(roles_i.keys()))
            h.check("T-4 隔离 fresh 库里 roles 含 testing（阶段 C 后应内存补默认、不落盘）",
                    "testing" in roles_i, sorted(roles_i.keys()))
            st_ci, cr_i = call(ISO, "POST", "/v2/sessions",
                               {"operationId": "op-223a-probe-iso",
                                "workspaceId": "ws-probe", "role": "testing"}, timeout=45)
            ierr = (cr_i or {}).get("error") or {}
            h.out("隔离 POST /v2/sessions role=testing => status=%s code=%s message=%s"
                  % (st_ci, ierr.get("code"), ierr.get("message")))
            h.check("T-5 隔离实例接受 role=testing（当前 INVALID_ROLE = RED 证据）",
                    st_ci in (200, 201),
                    "status=%s code=%s" % (st_ci, ierr.get("code")))
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=15)
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
            except Exception:
                pass

    code = h.finish(TMP)
    h.out("\nRED 说明：T-1/T-2/T-4/T-5 现在失败是**预期**——testing 角色还没实现（阶段 C 做）。")
    h.out("阶段 C 转绿标准：上述四条全 PASS，且 GET 不改 revision、不落盘 testing 键。")
    # 本脚本自身遵守 OBS-E2：有 FAIL 就非 0
    return code


if __name__ == "__main__":
    sys.exit(main())
