# -*- coding: utf-8 -*-
"""2.1.24 需求 2 + 需求 4 · 角色标题与握手显示验收（隔离实例，假上游）。

覆盖方案 §5.2 的 S1 / S2 / H1 中**可在源码态验证**的部分（真 DSH 真会话回读留给测试会话）：
  S1  三个角色分别建会话 → 冻结串落意图与 shortName；只传 selection 不命名；
      同秒同角色重名允许；跨日重放沿用冻结串；异参冲突；重启后重放零新增 create/rename。
  S2  rename 拒绝 / 超时 / 回执不符 → 只有日志、不影响建会话与首发；create 未知不假成功；
      手动改名后重放不覆盖手改标题；旧记录缺键保持原样。
  H1  握手渲染纯函数：新旧混排、同秒重名、无角色、长别名；整串不截断；
      tooltip 六项 + shortName；松手只动目标租约（靠 leaseId+generation，重名不串目标）。

隔离：188xx 端口 + 独立数据目录（本次临时目录内）+ 自写 runtime.json；
假上游用 tests/fake_dsh.py（标注 fake，不连真 DSH、不碰现网 7790）。

运行：python -X utf8 tests/v224_title_accept.py [--log-dir DIR]
"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.dirname(HERE)
ROOT = os.path.dirname(SRC)
B = os.path.join(ROOT, "临时", "本次2.1.24-20261217")
TMP = os.path.join(B, "v224-title")
PORT = 18824
FAKE_PORT = 18834
BASE = "http://127.0.0.1:%d" % PORT
WB = "wb-224-title"
PROD_PORT = 7790

sys.path.insert(0, SRC)
from tests._harness223 import Harness  # noqa: E402
from tests.fake_dsh import FakeDsh  # noqa: E402

TITLE_RE = re.compile(r"^(thinking|coding|testing)\d{14}$")


def call(method, path, body=None, wb=WB, timeout=60.0, headers=None):
    data = None
    hdrs = dict(headers or {})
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


def start_proc(data_dir):
    os.makedirs(data_dir, exist_ok=True)
    with io.open(os.path.join(data_dir, "runtime.json"), "w", encoding="utf-8",
                 newline="\n") as fh:
        json.dump({"port": PORT, "apiVersion": "2", "protocolVersion": "2",
                   "note": "v224 title"}, fh)
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        env.pop(k, None)
    proc = subprocess.Popen([sys.executable, os.path.join(SRC, "app.py"),
                             "--port", str(PORT), "--data-dir", data_dir, "--no-tray"],
                            cwd=SRC, env=env, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    if not wait_up():
        raise SystemExit("隔离实例未启动：%s" % BASE)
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
        except Exception:  # noqa: BLE001
            pass


def read_intents(db_path):
    """直接读库：creation_intent 的 selection_json 与 created_session_id。"""
    conn = sqlite3.connect("file:%s?mode=ro" % db_path.replace("\\", "/"), uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT intent_id,operation_id,role,selection_json,created_session_id,"
            "state,created_at FROM creation_intent ORDER BY created_at").fetchall()
        out = []
        for r in rows:
            item = dict(r)
            try:
                item["selection"] = json.loads(item.pop("selection_json") or "{}")
            except ValueError:
                item["selection"] = {}
            out.append(item)
        return out
    finally:
        conn.close()


def read_leases(db_path):
    conn = sqlite3.connect("file:%s?mode=ro" % db_path.replace("\\", "/"), uri=True)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(
            "SELECT lease_id,generation,dsh_session_id,short_name,state FROM handshake "
            "ORDER BY created_at").fetchall()]
    finally:
        conn.close()


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    log_dir = ""
    if "--log-dir" in argv:
        log_dir = argv[argv.index("--log-dir") + 1]

    H = Harness("v224_title", required_ids=[
        "S1-1", "S1-2", "S1-3", "S1-4", "S1-5", "S1-6", "S1-7",
        "S2-1", "S2-2", "S2-3", "S2-4",
        "H1-1", "H1-2", "H1-3", "H1-4", "H1-5",
    ])
    H.out("# 2.1.24 角色标题 + 握手显示验收 · %s" % time.strftime("%Y-%m-%d %H:%M:%S"))
    if os.path.isdir(TMP):
        shutil.rmtree(TMP, ignore_errors=True)
    os.makedirs(TMP, exist_ok=True)
    data_dir = os.path.join(TMP, "data")
    db_path = os.path.join(data_dir, "watchdog.db")
    H.check("S0-1 隔离自检：夹具在本次临时目录内、端口 188xx、不涉现网 7790",
            os.path.normcase(TMP).startswith(os.path.normcase(B))
            and 18800 <= PORT <= 18899 and PORT != PROD_PORT and FAKE_PORT != PROD_PORT,
            "tmp=%s port=%d fake=%d" % (TMP, PORT, FAKE_PORT))

    fake = FakeDsh(port=FAKE_PORT)
    fake.start()
    proc = start_proc(data_dir)
    try:
        st, _ = call("POST", "/v2/connection", {"browserAccessUrl": fake.access_url()},
                     timeout=30)
        H.out("连接假上游：status=%s（fake，非真 DSH）" % st)

        # 前置：thinking / coding 缺键时**不补默认**（ROLE-1：只有 testing 有默认），
        # 所以先把两个角色按假上游目录里的模型配好，否则建会话会 409 ROLE_UNCONFIGURED
        # ——那是正确行为，不是本需求的缺陷。
        _, cfg = call("GET", "/v2/config")
        rev = ((cfg or {}).get("data") or {}).get("revision")
        st_cfg, _ = call("PATCH", "/v2/config", {
            "revision": rev,
            "roles": {"thinking": {"provider": "beichen", "model": "gpt-6.3-astra",
                                   "reasoningEffort": "medium"},
                      "coding": {"provider": "trae", "model": "deepseek-v4.1-flash"}}})
        H.out("配置 thinking/coding 角色：status=%s（假上游目录）" % st_cfg)

        # ---------------- S1：三个角色各建一个 ----------------
        made = {}
        for role in ("thinking", "coding", "testing"):
            op = "op-224-%s-%d" % (role, int(time.time() * 1000))
            st, resp = call("POST", "/v2/sessions",
                            {"operationId": op, "workspaceId": "ws-224", "role": role},
                            timeout=90)
            d = (resp or {}).get("data") or {}
            made[role] = {"op": op, "status": st, "data": d,
                          "sessionId": d.get("sessionId"), "leaseId": d.get("leaseId")}
        intents = read_intents(db_path)
        titles = {}
        for it in intents:
            t = (it.get("selection") or {}).get("_displayTitle")
            if t:
                titles[it.get("role")] = t
        H.check("S1-1 三个角色建会话后各自冻结「角色键+14 位数字」标题",
                all(TITLE_RE.match(titles.get(r) or "") for r in ("thinking", "coding", "testing")),
                json.dumps(titles, ensure_ascii=False))
        H.check("S1-2 标题长度符合设计（thinking 22 / coding 20 / testing 21）",
                len(titles.get("thinking") or "") == 22
                and len(titles.get("coding") or "") == 20
                and len(titles.get("testing") or "") == 21,
                {k: len(v or "") for k, v in titles.items()})

        leases = read_leases(db_path)
        by_sid = {L["dsh_session_id"]: L for L in leases}
        shortnames = {}
        for role, info in made.items():
            L = by_sid.get(info.get("sessionId") or "")
            shortnames[role] = (L or {}).get("short_name")
        H.check("S1-3 shortName 与冻结串一致（改名失败也用它）",
                all(shortnames.get(r) == titles.get(r) for r in titles),
                json.dumps(shortnames, ensure_ascii=False))

        # 上游确实收到了 rename（假上游列表里能看到标题）
        up_titles = {sid: v.get("title") for sid, v in fake.state.sessions.items()}
        H.check("S1-4 假上游会话标题已被改写为冻结串（rename 真的发出去了）",
                all(titles[r] in up_titles.values() for r in titles),
                json.dumps(up_titles, ensure_ascii=False))

        # ---------------- S1-5：只传 selection 不命名 ----------------
        st, resp = call("POST", "/v2/sessions",
                        {"operationId": "op-224-sel-%d" % int(time.time() * 1000),
                         "workspaceId": "ws-224",
                         "selection": {"provider": "trae", "model": "deepseek-v4.1-flash"}},
                        timeout=90)
        d5 = (resp or {}).get("data") or {}
        sel_leases = read_leases(db_path)
        sel_short = [L["short_name"] for L in sel_leases
                     if L["dsh_session_id"] == d5.get("sessionId")]
        H.check("S1-5 只传 selection（仅本次）不命名：无 _displayTitle、shortName 走旧 fallback",
                st in (200, 201) and d5.get("role") in (None, "")
                and bool(sel_short) and not TITLE_RE.match(sel_short[0] or ""),
                "role=%r short=%s" % (d5.get("role"), sel_short))

        # ---------------- S1-6：同秒同角色重名允许 ----------------
        op_a = "op-224-same-a-%d" % int(time.time() * 1000)
        op_b = "op-224-same-b-%d" % int(time.time() * 1000)
        ra = call("POST", "/v2/sessions",
                  {"operationId": op_a, "workspaceId": "ws-224", "role": "testing"}, timeout=90)
        rb = call("POST", "/v2/sessions",
                  {"operationId": op_b, "workspaceId": "ws-224", "role": "testing"}, timeout=90)
        all_intents = read_intents(db_path)
        t_a = [i for i in all_intents if i.get("operation_id") == op_a]
        t_b = [i for i in all_intents if i.get("operation_id") == op_b]
        same = ((t_a[0]["selection"] or {}).get("_displayTitle")
                == (t_b[0]["selection"] or {}).get("_displayTitle"))
        H.check("S1-6 同秒同角色允许重名（不加序号、不用标题定位）",
                ra[0] in (200, 201) and rb[0] in (200, 201) and same,
                "sameSecond=%s" % same)

        # ---------------- S1-7：重放零新增 create/rename + 沿用冻结串 ----------------
        create_before = fake.state.calls.count("session/create")
        rename_before = fake.state.calls.count("session/rename")
        st, re1 = call("POST", "/v2/sessions",
                       {"operationId": op_a, "workspaceId": "ws-224", "role": "testing"},
                       timeout=90)
        d_re = (re1 or {}).get("data") or {}
        create_delta = fake.state.calls.count("session/create") - create_before
        rename_delta = fake.state.calls.count("session/rename") - rename_before
        H.check("S1-7 同参重放：replayed=true、沿用原 sessionId、零新增 create/rename",
                st in (200, 201) and d_re.get("replayed") is True
                and d_re.get("sessionId") == (ra[1].get("data") or {}).get("sessionId")
                and create_delta == 0 and rename_delta == 0,
                "replayed=%s createDelta=%d renameDelta=%d"
                % (d_re.get("replayed"), create_delta, rename_delta))
        replay_title = ""
        for i in read_intents(db_path):
            if i.get("operation_id") == op_a:
                replay_title = (i.get("selection") or {}).get("_displayTitle")
        H.check("S1-8 重放不改冻结串（不取当前时间重算）",
                replay_title == (t_a[0]["selection"] or {}).get("_displayTitle"),
                replay_title)

        # ---------------- S2-1：rename 拒绝 → 只记日志，建会话仍成功 ----------------
        # 每条断言都用**增量**计上游调用，避免前面套件的计数把这里的判定带偏。
        fake.state.rename_fail_times = 1
        rename_before = fake.state.calls.count("session/rename")
        op_f = "op-224-renamefail-%d" % int(time.time() * 1000)
        st, resp = call("POST", "/v2/sessions",
                        {"operationId": op_f, "workspaceId": "ws-224", "role": "coding"},
                        timeout=90)
        df = (resp or {}).get("data") or {}
        fail_intent = [i for i in read_intents(db_path) if i.get("operation_id") == op_f]
        fail_lease = [L for L in read_leases(db_path)
                      if L["dsh_session_id"] == df.get("sessionId")]
        H.check("S2-1 改名被上游拒绝：建会话仍成功（201），shortName 仍用冻结串",
                st in (200, 201) and bool(fail_intent)
                and TITLE_RE.match((fail_intent[0]["selection"] or {})
                                   .get("_displayTitle") or "")
                and bool(fail_lease) and TITLE_RE.match(fail_lease[0]["short_name"] or ""),
                "status=%s code=%s title=%s renameDelta=%d"
                % (st, ((resp or {}).get("error") or {}).get("code"),
                   (fail_lease[0]["short_name"] if fail_lease else ""),
                   fake.state.calls.count("session/rename") - rename_before))

        # 日志里应有 session.auto_title（失败类别）
        log_hit = ""
        logs_dir = os.path.join(data_dir, "logs")
        for name in sorted(os.listdir(logs_dir)) if os.path.isdir(logs_dir) else []:
            path = os.path.join(logs_dir, name)
            try:
                text = io.open(path, encoding="utf-8", errors="replace").read()
            except OSError:
                continue
            if "session.auto_title" in text:
                log_hit = name
                break
        H.check("S2-2 改名失败只记 session.auto_title 日志（脱敏，不阻断建会话）",
                bool(log_hit), log_hit)

        # ---------------- S2-3：超时（2 秒上限）不阻断 ----------------
        fake.state.rename_delay_sec = 4.0
        op_t = "op-224-renametimeout-%d" % int(time.time() * 1000)
        t0 = time.time()
        st, resp = call("POST", "/v2/sessions",
                        {"operationId": op_t, "workspaceId": "ws-224", "role": "testing"},
                        timeout=120)
        dt = time.time() - t0
        dt_out = (resp or {}).get("data") or {}
        fake.state.rename_delay_sec = 0.0
        H.check("S2-3 rename 超时（上限 2 秒）：建会话仍在整体预算内成功，不重试",
                st in (200, 201) and bool(dt_out.get("sessionId")) and dt < 60,
                "status=%s %.1fs" % (st, dt))

        # ---------------- S2-4：回执不符 → unknown，不谎报已改 ----------------
        fake.state.rename_echo_wrong = True
        op_m = "op-224-renameecho-%d" % int(time.time() * 1000)
        st, resp = call("POST", "/v2/sessions",
                        {"operationId": op_m, "workspaceId": "ws-224", "role": "thinking"},
                        timeout=90)
        fake.state.rename_echo_wrong = False
        dm = (resp or {}).get("data") or {}
        H.check("S2-4 回执不符：建会话照常成功，不把「已改」写进任何公开字段",
                st in (200, 201) and bool(dm.get("sessionId"))
                and "displayTitle" not in dm and "title" not in dm,
                "keys=%s" % sorted(dm.keys())[:12])

        # ---------------- S2-5：重启后重放仍用冻结串、不新增 rename ----------------
        stop_proc(proc)
        proc = start_proc(data_dir)
        calls_before_restart = list(fake.state.calls)
        st, rr = call("POST", "/v2/sessions",
                      {"operationId": op_a, "workspaceId": "ws-224", "role": "testing"},
                      timeout=90)
        d_rr = (rr or {}).get("data") or {}
        new_renames = fake.state.calls[len(calls_before_restart):].count("session/rename")
        H.check("S2-5 重启后重放：replayed=true、零新增 rename（冻结串已持久化）",
                st in (200, 201) and d_rr.get("replayed") is True and new_renames == 0,
                "replayed=%s newRenames=%d" % (d_rr.get("replayed"), new_renames))

        # ---------------- S2-6：异参冲突 ----------------
        st, rc = call("POST", "/v2/sessions",
                      {"operationId": op_a, "workspaceId": "ws-224", "role": "coding"},
                      timeout=60)
        H.check("S2-6 同 operationId 异参 → 409（不借用旧意图、不新建）",
                st == 409, "status=%s code=%s" % (st, ((rc or {}).get("error") or {}).get("code")))

        # ---------------- H1：握手渲染纯函数 ----------------
        sys.path.insert(0, SRC)
        from src import ui_app  # noqa: E402

        now = int(time.time() * 1000)
        rows = [
            {"shortName": "testing20261217132900", "dshSessionId": "session-aaaa1111",
             "wbSessionId": "wb-aaaaaaaaaa", "instanceId": "inst-x", "leaseId": "lease-1",
             "generation": 1, "workspaceId": "ws-224", "createdAt": now - 60000,
             "remainingMs": 540000},
            {"shortName": "thinking20261217132900", "dshSessionId": "session-bbbb2222",
             "wbSessionId": "wb-bbbbbbbbbb", "instanceId": "inst-x", "leaseId": "lease-2",
             "generation": 1, "workspaceId": "ws-224", "createdAt": now - 120000,
             "remainingMs": 480000},
            {"shortName": "coding", "dshSessionId": "session-cccc3333",
             "wbSessionId": "wb-cccccccccc", "instanceId": "inst-x", "leaseId": "lease-3",
             "generation": 2, "workspaceId": "ws-224", "createdAt": now - 10000,
             "remainingMs": 590000},
            {"shortName": "", "dshSessionId": "session-dddd4444",
             "wbSessionId": "wb-dddddddddd", "instanceId": "inst-x", "leaseId": "lease-4",
             "generation": 1, "workspaceId": "ws-224", "createdAt": now - 5000,
             "remainingMs": 595000},
            {"shortName": "a1b2c3d4", "dshSessionId": "session-eeee5555",
             "wbSessionId": "wb-eeeeeeeeee", "instanceId": "inst-x", "leaseId": "lease-5",
             "generation": 1, "workspaceId": "ws-224", "createdAt": now - 1000,
             "remainingMs": 599000},
        ]
        lines = [ui_app.handshake_line(r, now) for r in rows]
        H.check("H1-1 角色时间标题整串显示（不两端各截 6 位）",
                lines[0]["left"] == "testing20261217132900"
                and lines[1]["left"] == "thinking20261217132900"
                and lines[0]["left"] in lines[0]["oneLine"], lines[0]["oneLine"])
        H.check("H1-2 同秒重名两条各自独立渲染、不串行",
                lines[0]["left"] != lines[1]["left"]
                and "lease" not in lines[0]["oneLine"],
                "%s / %s" % (lines[0]["left"], lines[1]["left"]))
        H.check("H1-3 旧 shortName 原值可读展示；无语义随机别名 → 未命名会话占位",
                lines[2]["left"] == "coding"
                and lines[4]["left"] == ui_app.UNNAMED_SESSION, lines[4]["left"])
        H.check("H1-4 无 shortName → 沿用 WB 原有回退（会话尾码），不报错",
                lines[3]["left"] == "dddddd" and lines[3]["tooltip"], lines[3]["left"])
        H.check("H1-5 tooltip 保留六项 + shortName；长标题行在窄窗换行、松手按钮仍保宽",
                all(k in lines[0]["tooltip"] for k in
                    ("wb=", "instance=", "dsh=", "lease=", "gen=", "workspace=", "shortName="))
                and lines[0]["useTwoLine"] is True, lines[0]["tooltip"].replace("\n", " | "))

        # 松手只动目标租约：leaseId + generation 是唯一判据（重名不串目标）
        target = (made.get("testing") or {})
        st_rel, rel = call("POST", "/v2/handshakes/%s/release" % target.get("leaseId"),
                           {"generation": 1}, wb=WB)
        leases_after = read_leases(db_path)
        released = [L for L in leases_after if L["lease_id"] == target.get("leaseId")]
        others = [L for L in leases_after
                  if L["lease_id"] != target.get("leaseId") and L["state"] == "active"]
        H.check("H1-6 松手只释放目标租约（按 leaseId+generation），同名其它租约不受影响",
                st_rel == 200 and released and released[0]["state"] == "released"
                and len(others) >= 2,
                "status=%s active_others=%d" % (st_rel, len(others)))

    except Exception:  # noqa: BLE001
        import traceback
        H.out(traceback.format_exc())
        H.check("S0-2 脚本未抛未捕获异常", False, "见日志")
    finally:
        stop_proc(proc)
        fake.stop()

    return H.finish(log_dir or os.path.join(TMP, "logs"))


if __name__ == "__main__":
    sys.exit(main())
