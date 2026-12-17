# -*- coding: utf-8 -*-
"""D9 修复版：把「复制旧库 → 起隔离实例迁移 → 停实例 → 校验」全部放到**独立子进程**里做。

为什么要独立进程：主测试进程长期持有 DSH_WATCHDOG_DATA 并开过多个 sqlite 连接，
在进程内 checkpoint/校验会读到陈旧的页状态（本轮 D9 反复 FAIL 的真凶）。
子进程做完就把结果以 JSON 打到 stdout，主进程只解析，不碰库。
"""
import argparse
import hashlib
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request


def snapshot(path):
    """生成一致快照后读关键指标（用 backup API，避开 WAL 未合并的问题）。"""
    snap = path + ".probe.db"
    if os.path.exists(snap):
        os.remove(snap)
    src = sqlite3.connect(path, timeout=8)
    try:
        dst = sqlite3.connect(snap)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    out = {}
    conn = sqlite3.connect("file:%s?mode=ro" % snap.replace("\\", "/"), uri=True)
    try:
        conn.row_factory = sqlite3.Row
        r = conn.execute("SELECT value FROM schema_meta WHERE key='version'").fetchone()
        out["schema"] = r["value"] if r else None
        names = [x[0] for x in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        out["hasNewTable"] = "usage_observe_progress" in names
        if out["hasNewTable"]:
            out["columns"] = [x[1] for x in conn.execute(
                "PRAGMA table_info(usage_observe_progress)").fetchall()]
            out["pk"] = [x[1] for x in conn.execute(
                "PRAGMA table_info(usage_observe_progress)").fetchall() if x[5]]
            out["indexes"] = [x[1] for x in conn.execute(
                "PRAGMA index_list(usage_observe_progress)").fetchall()]
        for t in ("config", "request", "request_evidence", "pending_notify",
                  "session_usage", "inbox_message"):
            try:
                out[t] = conn.execute("SELECT COUNT(*) c FROM %s" % t).fetchone()["c"]
            except Exception:  # noqa: BLE001
                out[t] = None
        try:
            out["pendingAcked"] = conn.execute(
                "SELECT COUNT(*) c FROM pending_notify WHERE acked_at IS NOT NULL"
            ).fetchone()["c"]
            out["pendingUnacked"] = conn.execute(
                "SELECT COUNT(*) c FROM pending_notify WHERE acked_at IS NULL"
            ).fetchone()["c"]
        except Exception:  # noqa: BLE001
            pass
        try:
            rows = conn.execute(
                "SELECT request_id, outcome, send_state, client_message_id "
                "FROM request ORDER BY request_id").fetchall()
            blob = "\n".join("%s|%s|%s|%s" % (r[0], r[1], r[2], r[3]) for r in rows)
            out["requestHash"] = hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]
        except Exception:  # noqa: BLE001
            out["requestHash"] = None
        try:
            cfg = conn.execute(
                "SELECT revision, roles_json, default_workspace_id "
                "FROM config WHERE id=1").fetchone()
            out["configHash"] = hashlib.sha256(
                json.dumps(dict(cfg), sort_keys=True,
                           ensure_ascii=False).encode("utf-8")).hexdigest()[:16]
        except Exception:  # noqa: BLE001
            out["configHash"] = None
        try:
            rows = conn.execute(
                "SELECT instance_id, dsh_session_id, observed_event_count, "
                "observed_payload_bytes, coverage, warning_stage FROM session_usage "
                "ORDER BY instance_id, dsh_session_id").fetchall()
            out["usageHash"] = hashlib.sha256(
                json.dumps([list(r) for r in rows], sort_keys=True).encode("utf-8")
            ).hexdigest()[:16]
        except Exception:  # noqa: BLE001
            out["usageHash"] = None
    finally:
        conn.close()
        try:
            os.remove(snap)
        except OSError:
            pass
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--old", required=True)
    ap.add_argument("--work", required=True)
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--app", required=True)
    args = ap.parse_args()

    # 端口必须空闲：否则 wait_up 会读到**上一个残留实例**的 /status（它跑在别的库上），
    # 造成「status=7 但磁盘=6」的假象。本轮 D9 反复 FAIL 的根因就是这个残留实例。
    probe_sock = socket.socket()
    probe_sock.settimeout(0.4)
    busy = probe_sock.connect_ex(("127.0.0.1", args.port)) == 0
    probe_sock.close()
    if busy:
        print("RESULT_JSON:" + json.dumps(
            {"error": "port_busy", "port": args.port}, ensure_ascii=False))
        return 3

    if os.path.isdir(args.work):
        shutil.rmtree(args.work, ignore_errors=True)
    os.makedirs(args.work, exist_ok=True)
    db = os.path.join(args.work, "watchdog.db")
    s = sqlite3.connect("file:%s?mode=ro" % args.old.replace("\\", "/"), uri=True)
    try:
        d = sqlite3.connect(db)
        try:
            s.backup(d)
        finally:
            d.close()
    finally:
        s.close()

    result = {"before": snapshot(db)}
    with open(os.path.join(args.work, "runtime.json"), "w", encoding="utf-8") as fh:
        json.dump({"port": args.port, "apiVersion": "2", "protocolVersion": "2"}, fh)
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("DSH_WATCHDOG_DATA", None)
    p = subprocess.Popen([sys.executable, args.app, "--port", str(args.port),
                          "--data-dir", args.work, "--no-tray"],
                         env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    status = {}
    for _ in range(250):
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/status" % args.port,
                                        timeout=2) as r:
                status = (json.loads(r.read().decode()).get("data") or {})
                break
        except Exception:
            time.sleep(0.4)
    result["status"] = {"version": status.get("version"),
                        "schema": (status.get("db") or {}).get("schema"),
                        "path": (status.get("db") or {}).get("path")}
    try:
        p.terminate()
        p.wait(timeout=20)
    except Exception:
        p.kill()
    time.sleep(1.0)
    result["after"] = snapshot(db)
    bdir = os.path.join(args.work, "backups")
    bks = sorted(f for f in (os.listdir(bdir) if os.path.isdir(bdir) else [])
                 if f.startswith("watchdog-schema-6-to-7-"))
    result["backups"] = bks
    integrity = None
    if bks:
        c = sqlite3.connect("file:%s?mode=ro"
                            % os.path.join(bdir, bks[-1]).replace("\\", "/"), uri=True)
        try:
            integrity = str(c.execute("PRAGMA integrity_check").fetchone()[0]).lower()
        finally:
            c.close()
    result["backupIntegrity"] = integrity
    print("RESULT_JSON:" + json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
