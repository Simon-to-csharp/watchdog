# -*- coding: utf-8 -*-
# 管什么：2.0.7 自检（db/port/dsh/credential/ui/relayLoopback）的编排、8 秒预算、并发互斥与结果缓存。
# 不管什么：不改业务状态、不领真实收件箱、不发真实 prompt、不写日志正文；收件箱只在 __selftest__ 命名空间内动。
"""POST /v2/selftest 的实现（规格 §Q8）。"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import uuid

from . import auth as authx, boot, errors, logx, paths, portprobe, service, store as st

CHECKS = ("db", "port", "dsh", "credential", "ui", "relayLoopback")
REQUIRED = ("db", "port", "ui", "relayLoopback")
BUDGET_MS = 8000
NS_PREFIX = "__selftest__:"
PROBE_TTL_MS = 3600000
LEVELS = ("INFO", "WARN", "ERROR")

_lock = threading.Lock()
_ui_sampler = None
_last = None


def set_ui_sampler(fn):
    """界面在线时由 app 注册：返回 {expected, observed, missingKeys}。"""
    global _ui_sampler
    _ui_sampler = fn


def last_result():
    return dict(_last) if _last else None


# ---------- HTTP 与 SQL 小工具 ----------

def _load(raw: bytes):
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None


def _http(port: int, method: str, path: str, body=None, headers=None, timeout: float = 2.0):
    """回环真 HTTP：返回 (status, payload, headers)。"""
    url = "http://127.0.0.1:%d%s" % (int(port), path)
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Host", "127.0.0.1:%d" % int(port))
    if data is not None:
        req.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=max(0.5, float(timeout))) as resp:
            return resp.status, _load(resp.read()), dict(resp.headers)
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read()
        except Exception:  # noqa: BLE001
            raw = b""
        return exc.code, _load(raw), dict(exc.headers)


def _sql(store, sql: str, args=()):
    """独立连接：HTTP 线程不能复用主线程的 sqlite 连接。"""
    conn = sqlite3.connect(store.path, timeout=2.0)
    try:
        conn.execute("PRAGMA busy_timeout=1500")
        cur = conn.execute(sql, args)
        rows = cur.fetchall()
        conn.commit()
        return rows
    finally:
        conn.close()


# ---------- 单项检查 ----------

def _check_db(store, ctx, budget):
    path = store.path or ctx.get("db_path")
    if not path or not os.path.exists(path):
        return "fail", "DIAGNOSTIC_UNAVAILABLE", {"reason": "db-missing"}
    nonce = "probe-" + uuid.uuid4().hex
    write_conn = sqlite3.connect(path, timeout=2.0)
    try:
        write_conn.execute("PRAGMA busy_timeout=1500")
        write_conn.execute("INSERT INTO diagnostic_probe(probe_id, boot_id, created_at)"
                           " VALUES(?,?,?)", (nonce, boot.boot_id(), st.now_ms()))
        write_conn.commit()
        read_conn = sqlite3.connect(path, timeout=2.0)
        try:
            read_conn.execute("PRAGMA busy_timeout=1500")
            row = read_conn.execute("SELECT probe_id FROM diagnostic_probe WHERE probe_id=?",
                                    (nonce,)).fetchone()
        finally:
            read_conn.close()
        removed = write_conn.execute("DELETE FROM diagnostic_probe WHERE probe_id=?",
                                     (nonce,)).rowcount
        stale = write_conn.execute("DELETE FROM diagnostic_probe WHERE created_at < ?",
                                   (st.now_ms() - PROBE_TTL_MS,)).rowcount
        write_conn.commit()
        leftover = write_conn.execute("SELECT COUNT(*) FROM diagnostic_probe WHERE probe_id=?",
                                      (nonce,)).fetchone()[0]
    finally:
        write_conn.close()
    ok = bool(row) and removed == 1 and leftover == 0
    detail = {"schemaVersion": st.SCHEMA_VERSION, "writeReadDeleted": ok, "purgedStale": stale}
    return ("pass" if ok else "fail"), (None if ok else "DIAGNOSTIC_UNAVAILABLE"), detail


def _check_port(store, ctx, budget):
    port = int(ctx.get("port") or 0)
    runtime_port = None
    try:
        with open(paths.runtime_json_path(), "r", encoding="utf-8") as fh:
            runtime_port = json.load(fh).get("port")
    except (OSError, ValueError):
        runtime_port = None
    status, payload, headers = _http(port, "GET", "/status", timeout=min(2.0, budget))
    data = (payload or {}).get("data") or {}
    boot_ok = data.get("bootId") == boot.boot_id()
    proto = headers.get("X-Watchdog-Protocol")
    ok = status == 200 and bool((payload or {}).get("ok")) and boot_ok and proto == "2"
    detail = {"port": port, "runtimePort": runtime_port, "status": status,
              "protocol": proto, "bootIdMatches": boot_ok}
    return ("pass" if ok else "fail"), (None if ok else "DIAGNOSTIC_UNAVAILABLE"), detail


def _check_dsh(store, ctx, budget):
    try:
        snap = portprobe.snapshot()
    except Exception:  # noqa: BLE001 端口枚举失败不影响结论，只少一条线索
        snap = {"ports": [], "reason": "unavailable", "pids": []}
    info = service.dsh_status(store)
    state = info.get("state")
    detail = {"state": state, "candidatePorts": snap.get("ports", [])[:5],
              "candidateCount": len(snap.get("ports", [])), "discovery": snap.get("reason")}
    err = info.get("error") or {}
    if state == "connected":
        return "pass", None, detail
    if state in ("unconfigured", "auth_required"):
        return "skipped", err.get("code") or state.upper(), detail
    return "fail", "DIAGNOSTIC_UNAVAILABLE", detail


def _check_credential(store, ctx, budget):
    if not authx.cookie():
        return "skipped", "CREDENTIAL_MISSING", {"present": False, "verified": False}
    try:
        gw = service.gateway(store)
        sessions = gw.session_list()
    except errors.AppError as exc:
        if exc.code in (errors.DSH_UNCONFIGURED, errors.DSH_AUTH_REQUIRED):
            return "skipped", exc.code, {"present": True, "verified": False}
        return "fail", exc.code, {"present": True, "verified": False}
    return "pass", None, {"present": True, "verified": True, "sessionCount": len(sessions)}


def _check_ui(store, ctx, budget):
    sampler = _ui_sampler
    if sampler is None:
        return "skipped", "DIAGNOSTIC_UNAVAILABLE", {"reason": "ui-not-attached"}
    try:
        sample = sampler() or {}
    except Exception as exc:  # noqa: BLE001
        return "fail", "DIAGNOSTIC_UNAVAILABLE", {"reason": type(exc).__name__}
    missing = [str(k) for k in (sample.get("missingKeys") or [])]
    expected = int(sample.get("expected") or 0)
    observed = int(sample.get("observed") or 0)
    ok = expected > 0 and not missing
    detail = {"expected": expected, "observed": observed, "missingKeys": missing}
    return ("pass" if ok else "fail"), (None if ok else "DIAGNOSTIC_UNAVAILABLE"), detail


def _check_relay(store, ctx, budget):
    port = int(ctx.get("port") or 0)
    ns = NS_PREFIX + str(ctx.get("request_id") or uuid.uuid4().hex[:8])
    cid = "st-" + uuid.uuid4().hex[:10]
    timeout = min(2.0, budget)
    status, payload, _ = _http(port, "POST", "/v2/inbox/messages",
                               {"clientMessageId": cid, "text": "selftest " + cid,
                                "recipientWbSessionId": ns, "senderKey": "selftest"},
                               timeout=timeout)
    if status != 201 or not (payload or {}).get("ok"):
        return "fail", "DIAGNOSTIC_UNAVAILABLE", {"stage": "post", "status": status}
    message_id = (payload.get("data") or {}).get("messageId")
    status, payload, _ = _http(port, "POST", "/v2/inbox/claim",
                               {"limit": 10, "includeUnassigned": False},
                               headers={"X-Wb-Session-Id": ns}, timeout=timeout)
    token = None
    for item in ((payload or {}).get("data") or {}).get("items") or []:
        if item.get("messageId") == message_id:
            token = item.get("claimToken")
            break
    if status != 200 or not token:
        _sql(store, "DELETE FROM inbox_message WHERE recipient_wb_session_id=?", (ns,))
        return "fail", "DIAGNOSTIC_UNAVAILABLE", {"stage": "claim", "status": status}
    # 2.1.7 / M-001：ack 路由是 auth=session，必须带调用方头。
    # 外层 POST /v2/selftest 的请求头不会继承到这次本机新发的 HTTP 请求，
    # 所以这里必须显式传同一个临时 namespace；不能靠"放宽 ack 鉴权"来绕。
    status, payload, _ = _http(port, "POST", "/v2/inbox/ack",
                               {"messageId": message_id, "claimToken": token},
                               headers={"X-Wb-Session-Id": ns}, timeout=timeout)
    state_rows = _sql(store, "SELECT state FROM inbox_message WHERE message_id=?", (message_id,))
    state = state_rows[0][0] if state_rows else None
    purged = _sql(store, "DELETE FROM inbox_message WHERE recipient_wb_session_id=?", (ns,))
    ok = status == 200 and state == "acked"
    detail = {"namespace": ns, "acked": state == "acked", "purged": len(purged),
              "stage": "ack", "status": status}
    return ("pass" if ok else "fail"), (None if ok else "DIAGNOSTIC_UNAVAILABLE"), detail


_RUNNERS = {"db": _check_db, "port": _check_port, "dsh": _check_dsh,
            "credential": _check_credential, "ui": _check_ui,
            "relayLoopback": _check_relay}


# ---------- 编排 ----------

def _select(names):
    if names is None:
        return list(CHECKS)
    if isinstance(names, str):
        names = [names]
    if not isinstance(names, list) or not names:
        raise errors.invalid("checks 必须是数组")
    out = []
    for raw in names:
        if not isinstance(raw, str) or raw not in _RUNNERS:
            raise errors.invalid("未知自检项", checks=[str(raw)], allowed=list(CHECKS))
        if raw not in out:
            out.append(raw)
    return out


def _overall(results):
    failed = [r for r in results if r["status"] == "fail"]
    if any(r["name"] in REQUIRED for r in failed):
        return "fail"
    if failed or any(r["status"] == "skipped" for r in results):
        return "degraded"
    return "pass"


def run(store, ctx, names=None):
    """跑一次自检；并发请求一律 409 SELFTEST_BUSY。"""
    global _last
    selected = _select(names)
    if not _lock.acquire(blocking=False):
        raise errors.AppError(409, "SELFTEST_BUSY", "自检正在运行，请稍后再试")
    try:
        run_id = "st-" + uuid.uuid4().hex[:12]
        started = st.now_ms()
        deadline = time.monotonic() + BUDGET_MS / 1000.0
        results = []
        for name in selected:
            begin = time.monotonic()
            if begin >= deadline:
                results.append({"name": name, "status": "skipped", "durationMs": 0,
                                "code": "BUDGET_EXCEEDED", "observedAt": st.now_ms(),
                                "detail": {"reason": "budget"}})
                continue
            try:
                status, code, detail = _RUNNERS[name](store, ctx, deadline - begin)
            except errors.AppError as exc:
                status, code, detail = "fail", exc.code, {"code": exc.code}
            except Exception as exc:  # noqa: BLE001 单项炸掉不能拖垮整体
                status, code = "fail", "DIAGNOSTIC_UNAVAILABLE"
                detail = {"reason": type(exc).__name__}
            results.append({"name": name, "status": status,
                            "durationMs": int((time.monotonic() - begin) * 1000),
                            "code": code, "observedAt": st.now_ms(), "detail": detail})
        overall = _overall(results)
        out = {"runId": run_id, "bootId": boot.boot_id(), "startedAt": started,
               "finishedAt": st.now_ms(), "status": overall, "checks": results}
        _last = {"runId": run_id, "at": out["finishedAt"], "status": overall}
        logx.log("selftest.run", runId=run_id, checkStatus=overall, count=len(results))
        return out
    finally:
        _lock.release()


def levels():
    return list(LEVELS)
