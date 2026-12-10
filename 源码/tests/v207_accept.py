# -*- coding: utf-8 -*-
"""2.0.7 验收：源码起临时实例（仅 HTTP），逐条打真实请求并打印原始响应。"""
import json, os, shutil, sqlite3, subprocess, sys, time, urllib.request, urllib.error

SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # 源码\
TMP = os.path.join(SRC, "临时")
DATA = os.path.join(TMP, "v207check")
DB = os.path.join(DATA, "watchdog.db")
MIG = os.path.join(TMP, "v206db")
PORT = 7807
PORT2 = 7808
BASE = "http://127.0.0.1:%d" % PORT
WB = "session-acctest-0001"
LOG = []
# 本脚本同时充当后续版本的回归：期望版本从 VERSION.txt 读，不写死
try:
    with open(os.path.join(SRC, "VERSION.txt"), encoding="utf-8") as _vf:
        EXPECT_VERSION = _vf.read().strip().lstrip("Vv")
except Exception:
    EXPECT_VERSION = "2.0.8"

def out(line=""):
    print(line)
    LOG.append(line)

def call(method, path, body=None, headers=None, base=None):
    url = (base or BASE) + path
    data = None
    hdrs = dict(headers or {})
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")

def show(method, path, body=None, headers=None, limit=1200, base=None):
    st, text = call(method, path, body, headers, base)
    out("REQ  %s %s%s%s" % (method, path, (" body=" + json.dumps(body, ensure_ascii=False)) if body is not None else "",
                            (" headers=" + ",".join(sorted((headers or {}).keys())))))
    out(("RESP %d %s" % (st, text[:limit])).replace("\n", " "))
    return st, text

def kill_port(port):
    net = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True)
    pids = set()
    for line in net.stdout.decode("gbk", "replace").splitlines():
        if (":%d" % port) in line and "LISTENING" in line.upper():
            pids.add(line.split()[-1])
    for pid in pids:
        out("  清理监听 %d 的 pid=%s" % (port, pid))
        subprocess.run(["taskkill", "/PID", pid, "/F"], capture_output=True)
    return pids

def start(port, data, db=None, log=None):
    env = dict(os.environ, DSH_WATCHDOG_DATA=data, PYTHONPATH=SRC, PYTHONIOENCODING="utf-8")
    argv = [sys.executable, "-m", "src.server", "--port", str(port)]
    if db:
        argv += ["--db", db]
    proc = subprocess.Popen(argv, cwd=SRC, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    base = "http://127.0.0.1:%d" % port
    for _ in range(100):
        time.sleep(0.25)
        try:
            st, t = call("GET", "/v2/meta", headers={"X-Wb-Session-Id": WB}, base=base)
            if st == 200 and json.loads(t)["data"].get("dataDir") == os.path.abspath(data):
                return proc, base
        except Exception:
            pass
    err = b""
    try:
        err = proc.stdout.read(4000)
    except Exception:
        pass
    out("START FAILED rc=%r out=%s" % (proc.poll(), err.decode("utf-8", "replace")[:2000]))
    proc.kill()
    return None, base

def main():
    kill_port(PORT)
    kill_port(PORT2)
    shutil.rmtree(DATA, ignore_errors=True)
    shutil.rmtree(MIG, ignore_errors=True)
    os.makedirs(DATA, exist_ok=True)
    proc, _b = start(PORT, DATA)
    out("### 实例已起 pid=%r port=%d data=%s" % (proc.pid if proc else None, PORT, DATA))
    if proc is None:
        return 1

    owner = open(os.path.join(DATA, "owner.key"), encoding="utf-8").read().strip()
    H = {"X-Wb-Session-Id": WB}
    HO = {"X-Wb-Session-Id": WB, "X-Watchdog-Owner": owner}

    out("\n### 1. GET /status")
    st, t = show("GET", "/status")
    d = json.loads(t)["data"]
    out("CHECK version=%s bootId=%s -> %s" % (d.get("version"), d.get("bootId"),
        "PASS" if d.get("version") == EXPECT_VERSION and d.get("bootId") else "FAIL"))

    out("\n### 2. GET /v2/meta")
    st, t = show("GET", "/v2/meta", headers=H, limit=1600)
    d = json.loads(t)["data"]
    abs_ok = True
    for k in ("dataDir", "logDir", "todayLogPath"):
        v = d.get(k) or ""
        abs_ok = abs_ok and os.path.isabs(v) and bool(v)
        out("  %s = %r" % (k, v))
    out("  version=%s sourceBuild=%s" % (d.get("version"), d.get("sourceBuild")))
    out("CHECK 三路径非空绝对 -> %s" % ("PASS" if abs_ok else "FAIL"))

    out("\n### 3. 坏参数 400 -> 日志可查 + 不落正文/token")
    st, t = show("GET", "/v2/requests?limit=abc", headers=H)
    out("CHECK 400 -> %s" % ("PASS" if st == 400 else "FAIL"))
    show("POST", "/v2/session/cancel", body={"instanceId": "x", "dshSessionId": "y",
         "leaseId": "LEASE-NOT-EXIST", "generation": 1, "operationId": "op-accept-1",
         "expectedTurn": None, "secret": "SECRETTOKEN-MUST-NOT-LOG"}, headers=HO)
    st, t = show("GET", "/v2/logs?tail=20", headers=H, limit=2400)
    items = json.loads(t)["data"]["items"]
    acc = [i for i in items if i["event"] == "http.access"]
    bad = [i for i in acc if i["status"] == 400]
    out("  日志条数=%d http.access=%d 其中400=%d" % (len(items), len(acc), len(bad)))
    if bad:
        out("  400 样例=%s" % json.dumps(bad[0], ensure_ascii=False))
    blob = ""
    for n in os.listdir(os.path.join(DATA, "logs")):
        blob += open(os.path.join(DATA, "logs", n), encoding="utf-8", errors="replace").read()
    leaks = [w for w in ("SECRETTOKEN-MUST-NOT-LOG", "accept 0", "验收消息", "X-Watchdog-Owner",
                         "owner.key", "Bearer", "set-cookie", "Authorization") if w.lower() in blob.lower()]
    out("  日志文件共 %d 字节；泄露词=%s" % (len(blob.encode("utf-8")), leaks or "无"))
    out("CHECK 400 可查且无正文/token -> %s" % ("PASS" if bad and not leaks else "FAIL"))

    out("\n### 4. GET /v2/requests?limit=5 翻页（先直插 7 条请求行）")
    conn = sqlite3.connect(DB)
    now = int(time.time() * 1000)
    for i in range(7):
        conn.execute("INSERT OR REPLACE INTO request (request_id, wb_session_id, client_message_id, payload_hash,"
                     " lease_id, generation, instance_id, dsh_session_id, workspace_id, dsh_prompt_request_id,"
                     " rpc_envelope_id, send_state, send_started_at, accepted_at, upstream_error, created_at, updated_at)"
                     " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     ("req-accept-%02d" % i, WB, "cmid-r%d" % i, "h%d" % i, None, 1, "inst-1", "dsh-1",
                      None, "pr-%d" % i, None, "accepted", now, now, None, now - i * 1000, now))
    conn.commit()
    st, t = show("GET", "/v2/requests?limit=5&sendState=bogus", headers=H)
    st, t = show("GET", "/v2/requests?limit=5", headers=H, limit=900)
    d1 = json.loads(t)["data"]
    ids1 = [i["requestId"] for i in d1["items"]]
    out("  第1页 items=%d ids=%s nextCursor=%s" % (len(ids1), ids1, "有" if d1.get("nextCursor") else "无"))
    st2, t2 = show("GET", "/v2/requests?limit=5&cursor=" + str(d1.get("nextCursor")), headers=H, limit=900)
    d2 = json.loads(t2)["data"]
    ids2 = [i["requestId"] for i in d2["items"]]
    out("  第2页 items=%d ids=%s nextCursor=%s" % (len(ids2), ids2, "有" if d2.get("nextCursor") else "无"))
    st3, t3 = show("GET", "/v2/requests?limit=5&cursor=not-a-cursor", headers=H)
    ok = st == 200 and st2 == 200 and len(ids1) == 5 and not (set(ids1) & set(ids2)) and st3 == 400
    out("CHECK 第1页5条/第2页2条无重叠/坏游标400 -> %s" % ("PASS" if ok else "FAIL"))

    out("\n### 5. GET /v2/inbox/peek 三次不变")
    for i in range(3):
        conn.execute("INSERT INTO inbox_message (message_id, sender_key, client_message_id, source_instance_id,"
                     " source_dsh_session_id, recipient_wb_session_id, lease_id, related_request_id, text,"
                     " payload_hash, state, claim_token, claim_owner, claim_expires_at, acked_at, created_at)"
                     " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     ("msg-accept-%d" % i, "sess-src", "cmid-%d" % i, "inst-1", "dsh-1", WB, None, None,
                      "验收消息 %d 号（正文不应出现在日志里）" % i, "h%d" % i, "available", None, None, None, None,
                      now - i * 1000))
    conn.commit()
    snap0 = conn.execute("SELECT message_id,state,claim_owner,claim_expires_at,acked_at,claim_token"
                         " FROM inbox_message WHERE recipient_wb_session_id=? ORDER BY message_id", (WB,)).fetchall()
    views = []
    for k in range(3):
        st, t = show("GET", "/v2/inbox/peek?limit=10", headers=H, limit=1000)
        d = json.loads(t)["data"]
        views.append([(i["messageId"], i["state"], i["truncated"]) for i in d["items"]])
        out("  第%d次 items=%d state=%s" % (k + 1, len(d["items"]), sorted({i["state"] for i in d["items"]})))
    snap1 = conn.execute("SELECT message_id,state,claim_owner,claim_expires_at,acked_at,claim_token"
                         " FROM inbox_message WHERE recipient_wb_session_id=? ORDER BY message_id", (WB,)).fetchall()
    same_rows, same_view = snap0 == snap1, views[0] == views[1] == views[2]
    out("CHECK 行未变=%s 三次一致=%s（领取人/过期时间全 NULL 且保持） -> %s" %
        (same_rows, same_view, "PASS" if same_rows and same_view else "FAIL"))

    out("\n### 6. POST /v2/selftest")
    st, t = show("POST", "/v2/selftest", body={}, headers=H, limit=2600)
    d = json.loads(t)["data"]
    out("  status=%s checks=%d" % (d.get("status"), len(d.get("checks", []))))
    for c in d.get("checks", []):
        out("   - %-13s %-8s code=%s detail=%s" % (c.get("name"), c.get("status"), c.get("code"),
                                                   str(c.get("detail"))[:150]))
    out("CHECK 五项均有状态 -> %s" % ("PASS" if len(d.get("checks", [])) >= 5 else "FAIL"))
    st, t = show("POST", "/v2/selftest", body={"checks": ["nope"]}, headers=H)
    out("CHECK 未知 check 400 -> %s" % ("PASS" if st == 400 else "FAIL"))

    out("\n### 7. GET /openapi.json")
    st, t = call("GET", "/openapi.json")
    doc = json.loads(t)
    paths = set((m.upper(), u) for u, v in doc["paths"].items() for m in v)
    sys.path.insert(0, SRC)
    from src import routes
    spec = set((s["m"], s["t"]) for s in routes.ROUTE_SPECS)
    banned = [p for p in paths if "/v2/roles" in p[1]]
    need = [p for p in (("GET", "/v2/models"), ("POST", "/v2/sessions")) if p not in paths]
    out("  openapi=%s paths=%d 只差=%s 多出=%s 禁用=%s 缺=%s" % (doc.get("openapi"), len(paths),
        sorted(spec - paths), sorted(paths - spec), banned or "无", need or "无"))
    out("CHECK 与本版一致/有 models 与 sessions/无 roles -> %s"
        % ("PASS" if paths == spec and not banned and not need else "FAIL"))

    out("\n### 8a. POST /v2/admin/lifecycle shutdown")
    boot_id = json.loads(call("GET", "/v2/meta", headers=H)[1])["data"]["bootId"]
    st, t = show("POST", "/v2/admin/lifecycle",
                 body={"operationId": "op-shutdown-1", "expectedBootId": boot_id, "action": "shutdown"}, headers=HO)
    exited = False
    for _ in range(60):
        time.sleep(0.25)
        if proc.poll() is not None:
            exited = True
            break
    out("  旧进程 rc=%r -> exited=%s" % (proc.poll(), exited))
    out("CHECK shutdown 进程退出 -> %s" % ("PASS" if exited else "FAIL"))
    if proc.poll() is None:
        proc.kill()

    out("\n### 8b. restart：bootId 必须变化（源码运行重启后是无头 server，同端口）")
    proc2, _b = start(PORT, DATA)
    boot2 = json.loads(call("GET", "/v2/meta", headers=H)[1])["data"]["bootId"]
    out("  restart 前 bootId=%s pid=%r" % (boot2, proc2.pid if proc2 else None))
    st, t = show("POST", "/v2/admin/lifecycle",
                 body={"operationId": "op-restart-1", "expectedBootId": boot2, "action": "restart"}, headers=HO)
    new_boot, new_port_ok = None, False
    for _ in range(80):
        time.sleep(0.25)
        if proc2.poll() is not None:
            try:
                st, t = call("GET", "/v2/meta", headers=H)
                dd = json.loads(t)["data"]
                if dd.get("bootId") and dd["bootId"] != boot2:
                    new_boot, new_port_ok = dd["bootId"], dd.get("port") == PORT
                    break
            except Exception:
                pass
    out("  restart 后 bootId=%s 同端口=%s 旧进程 rc=%r" % (new_boot, new_port_ok, proc2.poll()))
    st, t = show("GET", "/v2/admin/operations/op-restart-1", headers=H)
    d = json.loads(t)["data"]
    out("  操作记录 action=%s state=%s oldBootId=%s" % (d.get("action"), d.get("state"), d.get("oldBootId")))
    ok = st == 200 and new_boot and new_port_ok and d.get("action") == "restart"
    out("CHECK bootId 变化 + 操作可查 -> %s" % ("PASS" if ok else "FAIL"))
    # 收掉 restart 拉起的新实例（按端口定位 PID）
    kill_port(PORT)
    if proc2.poll() is None:
        proc2.kill()

    out("\n### 9. 生产库副本上跑本版：自动备份 + schema 迁移（2→3）")
    prod = os.path.join(os.environ.get("LOCALAPPDATA", ""), "DSHWatchdog", "watchdog.db")
    os.makedirs(MIG, exist_ok=True)
    src_db = sqlite3.connect("file:" + prod.replace("\\", "/") + "?mode=ro", uri=True)
    dst = sqlite3.connect(os.path.join(MIG, "watchdog.db"))
    src_db.backup(dst)
    dst.close()
    before = sqlite3.connect(os.path.join(MIG, "watchdog.db"))
    v_before = before.execute("SELECT value FROM schema_meta WHERE key='version'").fetchone()[0]
    n_before = before.execute("SELECT count(*) FROM request").fetchone()[0]
    before.close()
    out("  源库=%s（只读备份） schema_meta=%s request=%d" % (prod, v_before, n_before))
    proc3, base3 = start(PORT2, MIG, db=os.path.join(MIG, "watchdog.db"))
    if proc3 is None:
        out("CHECK 迁移实例未起来 -> FAIL")
    else:
        st, t = show("GET", "/status", base=base3)
        d = json.loads(t)["data"]
        after = sqlite3.connect(os.path.join(MIG, "watchdog.db"))
        v_after = after.execute("SELECT value FROM schema_meta WHERE key='version'").fetchone()[0]
        n_after = after.execute("SELECT count(*) FROM request").fetchone()[0]
        idx = [r[0] for r in after.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        cfg_cols = [r[1] for r in after.execute("PRAGMA table_info(config)")]
        cfg_rev = after.execute("SELECT revision FROM config LIMIT 1").fetchone()
        after.close()
        bdir = os.path.join(MIG, "backups")
        backups = sorted(os.listdir(bdir)) if os.path.isdir(bdir) else []
        out("  迁移后 schema_meta=%s request=%d 新表=%s" % (v_after, n_after,
            [n for n in ("diagnostic_probe", "control_operation", "session_prep") if n in idx]))
        out("  备份文件=%s" % backups)
        out("  config 列含 roles_json=%s revision=%s" % ("roles_json" in cfg_cols, cfg_rev[0] if cfg_rev else None))
        st2, t2 = show("GET", "/v2/logs?tail=20&event=db.migrate", headers=H, base=base3)
        out("  迁移日志=%s" % t2[:600])
        # 期望值取本版 SCHEMA_VERSION（2.0.9 起是 4），不再写死 3——
        # 这条验的是「迁移追平当前版本 + 备份 + 数据未丢」，不是「永远是 3」。
        sys.path.insert(0, SRC)
        from src import store as _store
        want_schema = str(_store.SCHEMA_VERSION)
        okm = (v_after == want_schema and n_after == n_before and len(backups) == 1
               and "diagnostic_probe" in idx and "control_operation" in idx
               and "session_prep" in idx and "roles_json" in cfg_cols)
        out("CHECK 自动备份+schema%s+roles_json+数据未丢 -> %s"
            % (want_schema, "PASS" if okm else "FAIL"))
        proc3.kill()
    return 0

if __name__ == "__main__":
    rc = main()
    open(os.path.join(TMP, "v207_accept.log"), "w", encoding="utf-8").write("\n".join(LOG))
    print("\nEXIT=%d" % rc)
    raise SystemExit(rc)
