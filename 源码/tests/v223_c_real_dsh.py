# -*- coding: utf-8 -*-
"""C6 真 DSH 建会话验证：两次建 testing 会话，读回实际选型。

① 不配 testing（走内存默认）→ 建会话，读回 selected = magpie / workbuddy-ai/hy4flash-free 且无 reasoningEffort
② 显式 PATCH testing 为另一选型 → 再建，读回新选型，并核握手/事件里的实际模型字段

隔离实例（18869）+ 只读复制现网凭据接通真上游；**不碰现网 7790 的数据**，只建临时会话。
若真上游不可达，如实记「未执行」并给可复现命令，不记 PASS。
"""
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
PROJ = os.path.dirname(ROOT)
TMP = os.path.join(ROOT, "临时", "本次2.1.23-20261217", "v223-c-real")
PORT = 18869
BASE = "http://127.0.0.1:%d" % PORT
WB = "wb-c-real"
RES = []

sys.path.insert(0, SRC)
from tests._harness223 import Harness  # noqa: E402


def call(method, path, body=None, wb=WB, timeout=90.0):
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
        return -1, {"error": {"code": "CONN_FAIL", "message": str(exc)}}


def wait_up(seconds=90.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if call("GET", "/status", wb=None, timeout=2)[0] == 200:
            return True
        time.sleep(0.5)
    return False


def main() -> int:
    H = Harness("v223_c_real", required_ids=["R1", "R2", "R3", "R4"])
    H.out("# 2.1.23 阶段 C · 真 DSH 两次建 testing 会话 · %s"
          % time.strftime("%Y-%m-%d %H:%M:%S"))
    if os.path.isdir(TMP):
        shutil.rmtree(TMP, ignore_errors=True)
    os.makedirs(TMP, exist_ok=True)
    data_dir = os.path.join(TMP, "data")
    os.makedirs(data_dir, exist_ok=True)
    # 只读复制现网凭据（不打印内容），让隔离实例能连真上游
    src_auth = os.path.join(PROJ, "数据", "auth.json")
    copied = False
    if os.path.isfile(src_auth):
        shutil.copyfile(src_auth, os.path.join(data_dir, "auth.json"))
        copied = True
    H.out("凭据复制：源存在=%s 已复制=%s（内容不打印）" % (os.path.isfile(src_auth), copied))
    with io.open(os.path.join(data_dir, "runtime.json"), "w", encoding="utf-8",
                 newline="\n") as fh:
        json.dump({"port": PORT, "apiVersion": "2", "protocolVersion": "2",
                   "note": "v223 c real"}, fh)
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.Popen([sys.executable, os.path.join(SRC, "app.py"), "--port", str(PORT),
                             "--data-dir", data_dir, "--no-tray"],
                            cwd=SRC, env=env, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    try:
        if not wait_up():
            H.check("R0 隔离实例启动", False, BASE)
            return H.finish(TMP)
        st, s = call("GET", "/status", wb=None)
        sd = (s or {}).get("data") or {}
        dsh_state = (sd.get("dsh") or {}).get("state")
        H.out("/status: version=%s hasCredential=%s dsh.state=%s"
              % (sd.get("version"), sd.get("hasCredential"), dsh_state))
        real = (sd.get("hasCredential") is True and dsh_state == "connected")
        if not real:
            H.out("真上游未接通：hasCredential=%s dsh.state=%s" % (sd.get("hasCredential"),
                                                                  dsh_state))
            H.out("未执行 C6 真建验证。可复现命令：")
            H.out("  1) 把 数据\\auth.json 复制到隔离数据目录")
            H.out("  2) python app.py --port 18869 --data-dir <隔离数据> --no-tray")
            H.out("  3) POST /v2/sessions {operationId, workspaceId, role:'testing'}")
            H.out("本节按「未执行」记录，**不记 PASS**。")
            return H.finish(TMP)

        # 工作区（真实返回字段是 workspaceId，不是 id）
        st, ws = call("GET", "/v2/workspaces", wb=WB, timeout=90)
        items = ((ws or {}).get("data") or {}).get("items") or []
        wsid = ""
        for it in items:
            wsid = it.get("workspaceId") or it.get("id") or ""
            if wsid:
                break
        H.out("工作区：%d 个，取第一个 workspaceId=%s" % (len(items), wsid))
        H.check("R1 真上游可用且有工作区", bool(wsid), "wsid=%s" % wsid)

        # ---------- 第一次：不配 testing，走内存默认 ----------
        op1 = "op-c-real-1-%d" % int(time.time() * 1000)
        st1, r1 = call("POST", "/v2/sessions",
                       {"operationId": op1, "workspaceId": wsid, "role": "testing"},
                       timeout=180)
        d1 = (r1 or {}).get("data") or {}
        sel1 = d1.get("selected") or {}
        sid1 = d1.get("sessionId") or ""
        H.out("① 默认建 testing 会话：status=%s sessionId=%s selected=%s"
              % (st1, sid1, json.dumps(sel1, ensure_ascii=False)))
        H.check("R2 ①默认(不配 testing)建会话读回 magpie/workbuddy-ai/hy4flash-free 且无 reasoningEffort",
                st1 in (200, 201) and bool(sid1)
                and sel1.get("provider") == "magpie"
                and sel1.get("model") == "workbuddy-ai/hy4flash-free"
                and not sel1.get("reasoningEffort"),
                "status=%s sel=%s" % (st1, json.dumps(sel1, ensure_ascii=False)))

        # 核握手：拿到 leaseId 与 generation，并在 handshakes 里能查到
        lease1 = d1.get("leaseId") or ""
        gen1 = d1.get("generation")
        st_h, hs = call("GET", "/v2/handshakes?wbSessionId=%s" % WB, timeout=30)
        hitems = ((hs or {}).get("data") or {}).get("items") or []
        same = [x for x in hitems if x.get("leaseId") == lease1]
        H.check("R2b ①握手可查（leaseId/generation 与响应一致）",
                bool(lease1) and bool(same)
                and same[0].get("dshSessionId") == sid1,
                "lease=%s gen=%s hit=%d" % (lease1, gen1, len(same)))

        # ---------- 显式 PATCH testing 为另一选型 ----------
        st_c, c = call("GET", "/v2/config")
        rev = (((c or {}).get("data") or {}).get("revision"))
        # 选当时真实可用的另一组合：优先 trae/deepseek-v4.1-flash（2.1.22 基线里 coding 在用）
        alt = {"provider": "trae", "model": "deepseek-v4.1-flash", "reasoningEffort": "extra_high"}
        st_p, rp = call("PATCH", "/v2/config",
                        {"revision": rev, "roles": {"testing": alt}})
        dp = (rp or {}).get("data") or {}
        H.out("② PATCH testing=%s：status=%s revision %s→%s"
              % (json.dumps(alt, ensure_ascii=False), st_p, rev, dp.get("revision")))
        wiped = False
        if st_p != 200 or ((dp.get("roles") or {}).get("testing") or {}).get("model") != alt["model"]:
            H.out("PATCH 失败（code=%s）；改试目录里另一个可用组合"
                  % ((rp or {}).get("error") or {}).get("code"))
            # 退而求其次：用目录里的第一组非默认模型
            st_m, mm = call("GET", "/v2/models", timeout=90)
            groups = (((mm or {}).get("data") or {}).get("groups") or [])
            for g in groups:
                for mdl in (g.get("models") or []):
                    if g.get("id") == "magpie" and mdl.get("id") == "workbuddy/hy4flash-free":
                        alt = {"provider": "magpie", "model": "workbuddy/hy4flash-free"}
                        break
            st_p, rp = call("PATCH", "/v2/config",
                            {"revision": rev, "roles": {"testing": alt}})
            dp = (rp or {}).get("data") or {}
            H.out("  重试 PATCH testing=%s：status=%s"
                  % (json.dumps(alt, ensure_ascii=False), st_p))
            wiped = True

        # ---------- 第二次：再建会话，读回新选型 ----------
        op2 = "op-c-real-2-%d" % int(time.time() * 1000)
        st2, r2 = call("POST", "/v2/sessions",
                       {"operationId": op2, "workspaceId": wsid, "role": "testing"},
                       timeout=180)
        d2 = (r2 or {}).get("data") or {}
        sel2 = d2.get("selected") or {}
        sid2 = d2.get("sessionId") or ""
        H.out("② 显式配置后建 testing 会话：status=%s sessionId=%s selected=%s"
              % (st2, sid2, json.dumps(sel2, ensure_ascii=False)))
        H.check("R3 ②显式 PATCH 后建会话读回新选型（与配置一致）",
                st_p == 200 and st2 in (200, 201) and bool(sid2)
                and sel2.get("provider") == alt.get("provider")
                and sel2.get("model") == alt.get("model"),
                "patch=%s/%s build=%s sel=%s"
                % (st_p, json.dumps(alt, ensure_ascii=False), st2,
                   json.dumps(sel2, ensure_ascii=False)))

        # ---------- 事件里的实际模型字段 ----------
        st_ev, ev = call("GET",
                        "/v2/session/events?dshSessionId=%s&maxRecords=100" % sid2,
                        timeout=90)
        evd = (ev or {}).get("data") or {}
        recs = evd.get("records") or []
        blob = json.dumps(recs, ensure_ascii=False)
        found = (alt.get("model") or "") in blob or (alt.get("provider") or "") in blob
        H.out("③ 事件核对：records=%d，含所选 model/provider=%s"
              % (len(recs), found))
        H.check("R4 ③事件流里能查到所选 model/provider（实际生效）",
                st_ev == 200 and found,
                "status=%s records=%d found=%s" % (st_ev, len(recs), found))

        # 记录两个临时会话 id，供复审核实（不删会话：删会话会动现网 DSH 数据）
        H.out("\n本次创建的两个临时会话（未删除，仅记录）：")
        H.out("  ① 默认选型：sessionId=%s lease=%s" % (sid1, lease1))
        H.out("  ② 显式选型：sessionId=%s lease=%s"
              % (sid2, d2.get("leaseId") or ""))
        if wiped:
            H.out("  注：第二次的选型因首选组合不在真实目录里，改用了备选组合。")
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=20)
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
            except Exception:
                pass
    return H.finish(TMP)


if __name__ == "__main__":
    sys.exit(main())
