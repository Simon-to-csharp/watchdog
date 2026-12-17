# -*- coding: utf-8 -*-
"""2.1.23 阶段 C · testing 角色转绿验证（C6 主入口）。

阶段 A 的 `v223_testing_role_red.py` 里 T-1/T-2 打的是**现网 7790**——现网仍跑 2.1.22，
阶段 C 改的是源码，现网当然还是没有 testing 的旧版。所以那两条在阶段 C 之后**无法转绿**，
它们原本只是「阶段 A 的现状证据」。

本脚本按**隔离实例**（源码态，18866）验证全部契约条款，是阶段 C 的正式转绿入口：
  T1  GET /v2/config 的 roles 含 testing = 默认选型（无 reasoningEffort）
  T2  GET 不改 revision、不落盘（查库 roles_json 无 testing 键）
  T3  建会话 role="testing" 被接受并冻结到默认选型（不需要连真上游就能验到冻结）
  T4  role 与 selection 双传 → 400 INVALID_REQUEST
  T5  单次覆盖只传 selection → 不改默认、返回 role 为 null
  T6  显式 PATCH testing 落盘且 revision 只 +1
  T7  只提交 {thinking,coding} 不清掉已设 testing
  T8  显式 testing:null → 变 null 且重启后仍 null（不被补默认）
  T9  未知角色键 → 400 INVALID_ROLE 带 unknownKeys
  T10 roles:null 三键都置 null
  T11 冲突 revision → 409 CONFIG_CONFLICT
  T12 角色未配置（显式 null 后建会话）→ 409 ROLE_UNCONFIGURED
  T13 型号不在目录 → 400 INVALID_SELECTION
  T14 改别的角色不会给 testing 落盘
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

SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(SRC)
TMP = os.path.join(ROOT, "临时", "本次2.1.23-20261217", "v223-c-testing")
PORT = 18866
FAKE_PORT = 18876
BASE = "http://127.0.0.1:%d" % PORT
WB = "wb-c223"
DEFAULT_PROVIDER = "magpie"
DEFAULT_MODEL = "workbuddy-ai/hy4flash-free"

sys.path.insert(0, SRC)
from tests.fake_dsh import FakeDsh  # noqa: E402
from tests._harness223 import Harness  # noqa: E402


def call(method, path, body=None, wb=WB, timeout=60.0):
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


def read_db_roles(db_path):
    """直接读库里的 roles_json（判断「有没有落盘」的唯一可信来源）。"""
    conn = sqlite3.connect("file:%s?mode=ro" % db_path.replace("\\", "/"), uri=True)
    try:
        row = conn.execute("SELECT revision, roles_json FROM config WHERE id=1").fetchone()
        if not row:
            return None, {}
        try:
            roles = json.loads(row[1] or "{}")
        except ValueError:
            roles = {}
        return row[0], (roles if isinstance(roles, dict) else {})
    finally:
        conn.close()


def start_proc(data_dir):
    os.makedirs(data_dir, exist_ok=True)
    with io.open(os.path.join(data_dir, "runtime.json"), "w", encoding="utf-8",
                 newline="\n") as fh:
        json.dump({"port": PORT, "apiVersion": "2", "protocolVersion": "2",
                   "note": "v223 c testing"}, fh)
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.Popen([sys.executable, os.path.join(SRC, "app.py"), "--port", str(PORT),
                             "--data-dir", data_dir, "--no-tray"],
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
        except Exception:
            pass


def main() -> int:
    H = Harness("v223_c_testing", required_ids=[
        "T1", "T2",
        # T14a*：C-B1 的核心验证（fresh 状态下 PATCH 其它角色不得落 testing）
        "T14a-0", "T14a-1", "T14a-2", "T14a-3",
        "T3", "T4", "T5", "T5b", "T6", "T7", "T8a", "T8b",
        "T9", "T10", "T11", "T12", "T13", "T14b", "T14c",
    ])
    H.out("# 2.1.23 阶段 C · testing 角色转绿 · %s" % time.strftime("%Y-%m-%d %H:%M:%S"))
    # 每轮必须从干净目录起：上一轮残留的 auth.json 会指向已停的旧假上游实例，
    # 导致本轮 models.fetch 报 503 DSH_AUTH_REQUIRED（C 阶段踩过，不是产品问题）。
    if os.path.isdir(TMP):
        shutil.rmtree(TMP, ignore_errors=True)
    os.makedirs(TMP, exist_ok=True)
    data_dir = os.path.join(TMP, "data")
    db_path = os.path.join(data_dir, "watchdog.db")

    fake = FakeDsh(port=FAKE_PORT)
    fake.start()
    proc = start_proc(data_dir)
    try:
        st, _ = call("POST", "/v2/connection", {"browserAccessUrl": fake.access_url()}, timeout=30)
        H.out("连接假上游：status=%s（假上游，非真 DSH）" % st)

        # ---------- T1 有效映射含 testing 默认 ----------
        st, c = call("GET", "/v2/config")
        cd = (c or {}).get("data") or {}
        roles = cd.get("roles") or {}
        t_sel = roles.get("testing") or {}
        H.check("T1 GET /v2/config roles.testing = 默认选型且无 reasoningEffort",
                st == 200
                and t_sel.get("provider") == DEFAULT_PROVIDER
                and t_sel.get("model") == DEFAULT_MODEL
                and "reasoningEffort" not in t_sel,
                json.dumps(t_sel, ensure_ascii=False))
        rev_after_get = cd.get("revision")

        # ---------- T2 GET 不落盘、不改 revision ----------
        db_rev, db_roles = read_db_roles(db_path)
        H.check("T2 GET 不落盘：库里 roles_json 仍无 testing 键，revision 未变",
                "testing" not in db_roles and db_rev == rev_after_get,
                "db_keys=%s rev=%s/%s" % (sorted(db_roles.keys()), db_rev, rev_after_get))

        # ---------- T14a（C-B1 正式验证）：fresh 状态下 PATCH 其它角色不得落 testing ----------
        # 这是复审要求的关键场景：所有 2.1.22 升级上来的老配置都没有 testing 键。
        # 修前：PATCH coding 会把 `"testing": null` 写进库，默认从此消失（ROLE-1/3/11 全破）。
        db_before14a = db_roles
        H.check("T14a-0 前置：此时库里确实没有 testing 键",
                "testing" not in db_before14a, sorted(db_before14a.keys()))
        st14a, r14a = call("PATCH", "/v2/config",
                           {"revision": rev_after_get,
                            "roles": {"coding": {"provider": "trae",
                                                 "model": "deepseek-v4.1-flash"}}})
        _, db14a = read_db_roles(db_path)
        st14a_g, c14a = call("GET", "/v2/config")
        eff14a = ((((c14a or {}).get("data") or {}).get("roles")) or {}).get("testing") or {}
        H.out("T14a PATCH coding 后库里 roles_json = %s"
              % json.dumps(db14a, ensure_ascii=False)[:220])
        H.check("T14a-1 fresh 库 PATCH coding 后**库里不得出现 testing 键**",
                st14a == 200 and "testing" not in db14a, sorted(db14a.keys()))
        H.check("T14a-2 之后 GET roles.testing 仍是默认选型（无 reasoningEffort）",
                st14a_g == 200
                and eff14a.get("provider") == DEFAULT_PROVIDER
                and eff14a.get("model") == DEFAULT_MODEL
                and "reasoningEffort" not in eff14a,
                json.dumps(eff14a, ensure_ascii=False))
        # 重启再验：默认不得因一次 PATCH 而永久消失
        stop_proc(proc)
        proc = start_proc(data_dir)
        st14a_r, c14a_r = call("GET", "/v2/config")
        eff14a_r = ((((c14a_r or {}).get("data") or {}).get("roles")) or {}).get("testing") or {}
        _, db14a_r = read_db_roles(db_path)
        H.check("T14a-3 重启后 GET roles.testing 仍为默认，库里仍无 testing 键",
                st14a_r == 200
                and eff14a_r.get("provider") == DEFAULT_PROVIDER
                and eff14a_r.get("model") == DEFAULT_MODEL
                and "testing" not in db14a_r,
                "eff=%s db_keys=%s"
                % (json.dumps(eff14a_r, ensure_ascii=False), sorted(db14a_r.keys())))
        # 重启后 revision 变了，后续用例重新取
        _, c_now = call("GET", "/v2/config")
        rev_after_get = (((c_now or {}).get("data") or {}).get("revision"))

        # ---------- T3 建会话 role=testing 被接受并冻结到默认 ----------
        op1 = "op-c-t3-%d" % int(time.time() * 1000)
        st3, r3 = call("POST", "/v2/sessions",
                       {"operationId": op1, "workspaceId": "ws-c", "role": "testing"},
                       timeout=90)
        d3 = (r3 or {}).get("data") or {}
        sel3 = d3.get("selected") or {}
        H.out("建 testing 会话：status=%s code=%s selected=%s"
              % (st3, ((r3 or {}).get("error") or {}).get("code"),
                 json.dumps(sel3, ensure_ascii=False)))
        # 假上游能建会话时应当 200/201；关键断言是「不是 INVALID_ROLE」
        err3 = ((r3 or {}).get("error") or {}).get("code")
        H.check("T3 role=testing 被接受（不再 INVALID_ROLE），冻结到默认选型",
                err3 != "INVALID_ROLE" and st3 in (200, 201)
                and sel3.get("provider") == DEFAULT_PROVIDER
                and sel3.get("model") == DEFAULT_MODEL,
                "status=%s code=%s sel=%s" % (st3, err3, json.dumps(sel3, ensure_ascii=False)))

        # ---------- T4 role 与 selection 双传 → 400 ----------
        st4, r4 = call("POST", "/v2/sessions",
                       {"operationId": "op-c-t4", "workspaceId": "ws-c",
                        "role": "testing", "selection": {"provider": "trae",
                                                         "model": "deepseek-v4.1-flash"}})
        e4 = (r4 or {}).get("error") or {}
        H.check("T4 role 与 selection 同时传 → 400 INVALID_REQUEST 且指明互斥",
                st4 == 400 and e4.get("code") == "INVALID_REQUEST",
                "status=%s code=%s msg=%s" % (st4, e4.get("code"), (e4.get("message") or "")[:80]))

        # ---------- T5 单次覆盖：只传 selection，不改默认、role 可为 null ----------
        _, db_roles_before = read_db_roles(db_path)
        st5, r5 = call("POST", "/v2/sessions",
                       {"operationId": "op-c-t5", "workspaceId": "ws-c",
                        "selection": {"provider": "trae", "model": "deepseek-v4.1-flash"}},
                       timeout=90)
        d5 = (r5 or {}).get("data") or {}
        _, db_roles_after = read_db_roles(db_path)
        H.out("单次覆盖：status=%s role=%r selected=%s"
              % (st5, d5.get("role"), json.dumps(d5.get("selected"), ensure_ascii=False)))
        H.check("T5 单次覆盖不改角色默认（库里 roles_json 不变）",
                db_roles_after == db_roles_before,
                "before=%s after=%s" % (sorted(db_roles_before.keys()),
                                        sorted(db_roles_after.keys())))
        H.check("T5b 单次覆盖返回的 role 允许为 null",
                st5 in (200, 201) and d5.get("role") in (None, ""),
                "role=%r" % d5.get("role"))

        # ---------- T6 显式 PATCH testing 落盘，revision 只 +1 ----------
        _, before_roles = read_db_roles(db_path)
        st_rev, c_rev = call("GET", "/v2/config")
        rev_now = (((c_rev or {}).get("data") or {}).get("revision"))
        st6, r6 = call("PATCH", "/v2/config",
                       {"revision": rev_now,
                        "roles": {"testing": {"provider": "trae",
                                              "model": "deepseek-v4.1-flash"}}})
        d6 = (r6 or {}).get("data") or {}
        rev6 = d6.get("revision")
        db_rev6, db_roles6 = read_db_roles(db_path)
        H.out("PATCH testing：status=%s revision %s→%s，库 roles=%s"
              % (st6, rev_now, rev6, json.dumps(db_roles6, ensure_ascii=False))[:260])
        H.check("T6 显式 PATCH testing 才落盘，且 revision 只 +1",
                st6 == 200 and rev6 == rev_now + 1
                and isinstance(db_roles6.get("testing"), dict)
                and db_roles6["testing"].get("provider") == "trae"
                and db_roles6["testing"].get("model") == "deepseek-v4.1-flash",
                "status=%s rev=%s→%s roles=%s"
                % (st6, rev_now, rev6, json.dumps(db_roles6, ensure_ascii=False))[:200])

        # ---------- T7 只提交 {thinking,coding} 不清 testing ----------
        st7, r7 = call("PATCH", "/v2/config",
                       {"revision": rev6,
                        "roles": {"thinking": {"provider": "beichen",
                                               "model": "gpt-6.3-astra",
                                               "reasoningEffort": "medium"}}})
        d7 = (r7 or {}).get("data") or {}
        _, db_roles7 = read_db_roles(db_path)
        H.check("T7 旧两键客户端保存不清掉已设 testing",
                st7 == 200 and isinstance(db_roles7.get("testing"), dict)
                and db_roles7["testing"].get("provider") == "trae",
                "status=%s roles=%s" % (st7, json.dumps(db_roles7, ensure_ascii=False))[:220])

        # ---------- T8 显式 testing:null → null，重启后仍 null ----------
        rev8_in = d7.get("revision")
        st8, r8 = call("PATCH", "/v2/config",
                       {"revision": rev8_in, "roles": {"testing": None}})
        d8 = (r8 or {}).get("data") or {}
        t8 = (d8.get("roles") or {}).get("testing")
        _, db8 = read_db_roles(db_path)
        H.check("T8a 显式 testing:null → 有效映射为 null 且库里写 null",
                st8 == 200 and t8 is None and db8.get("testing") is None,
                "status=%s eff=%r db=%r" % (st8, t8, db8.get("testing")))
        # 重启
        stop_proc(proc)
        proc = start_proc(data_dir)
        st8b, c8b = call("GET", "/v2/config")
        t8b = (((c8b or {}).get("data") or {}).get("roles") or {}).get("testing")
        H.check("T8b 重启后 testing 仍为 null（不被补回默认）",
                st8b == 200 and t8b is None, "eff_after_restart=%r" % (t8b,))

        # ---------- T9 未知角色键 → 400 INVALID_ROLE 带 unknownKeys ----------
        _, c9 = call("GET", "/v2/config")
        rev9 = (((c9 or {}).get("data") or {}).get("revision"))
        st9, r9 = call("PATCH", "/v2/config",
                       {"revision": rev9, "roles": {"qa": {"provider": "x", "model": "y"}}})
        e9 = (r9 or {}).get("error") or {}
        det9 = e9.get("details") or {}
        H.check("T9 未知角色键 → 400 INVALID_ROLE 且带 unknownKeys",
                st9 == 400 and e9.get("code") == "INVALID_ROLE"
                and "qa" in (det9.get("unknownKeys") or []),
                "status=%s code=%s details=%s"
                % (st9, e9.get("code"), json.dumps(det9, ensure_ascii=False)[:120]))

        # ---------- T10 roles:null 三键都置 null ----------
        _, c10 = call("GET", "/v2/config")
        rev10 = (((c10 or {}).get("data") or {}).get("revision"))
        # 先设一个 testing 值，确保下面能看出被清
        call("PATCH", "/v2/config",
             {"revision": rev10, "roles": {"testing": {"provider": "trae",
                                                       "model": "deepseek-v4.1-flash"}}})
        _, c10b = call("GET", "/v2/config")
        rev10b = (((c10b or {}).get("data") or {}).get("revision"))
        st10, r10 = call("PATCH", "/v2/config", {"revision": rev10b, "roles": None})
        d10 = (r10 or {}).get("data") or {}
        r10m = d10.get("roles") or {}
        _, db10 = read_db_roles(db_path)
        H.check("T10 roles:null → 三键都写 null（含 testing）",
                st10 == 200
                and all(r10m.get(k) is None for k in ("thinking", "coding", "testing"))
                and all(db10.get(k) is None for k in ("thinking", "coding", "testing")),
                "status=%s eff=%s" % (st10, json.dumps(r10m, ensure_ascii=False)[:200]))

        # 把 posting 恢复成一个可用值，供后面建会话错误档用
        _, c11 = call("GET", "/v2/config")
        rev11 = (((c11 or {}).get("data") or {}).get("revision"))

        # ---------- T11 冲突 revision → 409 ----------
        st11, r11 = call("PATCH", "/v2/config",
                         {"revision": rev11 - 1, "roles": {"coding": None}})
        e11 = (r11 or {}).get("error") or {}
        H.check("T11 revision 不符 → 409 CONFIG_CONFLICT",
                st11 == 409 and e11.get("code") == "CONFIG_CONFLICT",
                "status=%s code=%s" % (st11, e11.get("code")))

        # ---------- T12 角色未配置（显式 null 后建会话）→ 409 ROLE_UNCONFIGURED ----------
        # T10 已把三键都清空，直接建 testing 会话
        st12, r12 = call("POST", "/v2/sessions",
                         {"operationId": "op-c-t12", "workspaceId": "ws-c",
                          "role": "testing"})
        e12 = (r12 or {}).get("error") or {}
        det12 = e12.get("details") or {}
        H.check("T12 显式 null 后建会话 → 409 ROLE_UNCONFIGURED（带 role/roles/nextAction）",
                st12 == 409 and e12.get("code") == "ROLE_UNCONFIGURED"
                and det12.get("role") == "testing"
                and det12.get("nextAction") == "configure_role",
                "status=%s code=%s details=%s"
                % (st12, e12.get("code"), json.dumps(det12, ensure_ascii=False)[:200]))

        # ---------- T13 型号不在目录 → 400 INVALID_SELECTION ----------
        _, c13 = call("GET", "/v2/config")
        rev13 = (((c13 or {}).get("data") or {}).get("revision"))
        st13, r13 = call("PATCH", "/v2/config",
                         {"revision": rev13,
                          "roles": {"testing": {"provider": "magpie",
                                                "model": "definitely-not-a-model"}}})
        e13 = (r13 or {}).get("error") or {}
        H.check("T13 型号不在目录 → 400 INVALID_SELECTION",
                st13 == 400 and e13.get("code") == "INVALID_SELECTION",
                "status=%s code=%s" % (st13, e13.get("code")))

        # ---------- T14 改别的角色不给 testing 落盘（C-B1 修复的正式验证） ----------
        # 复审指出：原 T14 跑在整套最后，那时 testing 键早已被写进库，断言又带 `or` 宽松条件，
        # 属假安全。真正要紧的场景是「**从未写过 testing 键的 fresh 状态**下 PATCH 其它角色」。
        # 所以 T14 拆成两块：
        #   T14a 在脚本一开始（fresh 库）就做 —— 见文件顶部 `T14a` 块；
        #   这里做 T14b/T14c：显式保存后再改别的角色、显式 null 后再改，都不能串味。
        _, db14_before = read_db_roles(db_path)
        _, c14 = call("GET", "/v2/config")
        rev14 = (((c14 or {}).get("data") or {}).get("revision"))
        st14, r14 = call("PATCH", "/v2/config",
                         {"revision": rev14,
                          "roles": {"coding": {"provider": "trae",
                                               "model": "deepseek-v4.1-flash"}}})
        _, db14_after = read_db_roles(db_path)
        H.check("T14b 显式保存 testing 之后 PATCH coding，库里 testing 值不变",
                st14 == 200 and db14_after.get("testing") == db14_before.get("testing"),
                "before=%s after=%s"
                % (json.dumps(db14_before.get("testing"), ensure_ascii=False),
                   json.dumps(db14_after.get("testing"), ensure_ascii=False)))

        # T14c：显式 testing:null 后再 PATCH coding，testing 仍 null（不被默认补回）
        _, c14c = call("GET", "/v2/config")
        rev14c = (((c14c or {}).get("data") or {}).get("revision"))
        call("PATCH", "/v2/config", {"revision": rev14c, "roles": {"testing": None}})
        _, c14d = call("GET", "/v2/config")
        rev14d = (((c14d or {}).get("data") or {}).get("revision"))
        st14c, r14c = call("PATCH", "/v2/config",
                           {"revision": rev14d,
                            "roles": {"coding": {"provider": "trae",
                                                 "model": "deepseek-v4.1-flash"}}})
        _, db14c = read_db_roles(db_path)
        eff14c = ((((call("GET", "/v2/config")[1] or {}).get("data") or {})
                   .get("roles")) or {}).get("testing")
        H.check("T14c 显式 testing:null 之后 PATCH coding，testing 仍为 null（不被默认补回）",
                st14c == 200 and "testing" in db14c and db14c.get("testing") is None
                and eff14c is None,
                "db_testing=%r eff_testing=%r"
                % (db14c.get("testing"), eff14c))
    finally:
        stop_proc(proc)
        fake.stop()

    return H.finish(TMP)


if __name__ == "__main__":
    sys.exit(main())
