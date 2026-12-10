# -*- coding: utf-8 -*-
# 管什么：M2 持久层自测 —— 七张表、config 乐观锁、握手代次/续租/释放/过期、request 状态机与幂等、evidence、inbox claim/ack。
# 不管什么：不连 DSH、不起 HTTP。

import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TMP = os.path.join(os.path.dirname(ROOT), "临时")
sys.path.insert(0, ROOT)

from src import errors, inbox, leases, requests, store as st  # noqa: E402

DB = os.path.join(TMP, "m2_test.db")
PASS = []
FAIL = []


def check(name, fn):
    try:
        fn()
        PASS.append(name)
        print("PASS  %s" % name)
    except AssertionError as e:
        FAIL.append((name, str(e)))
        print("FAIL  %s -> %s" % (name, e))
    except Exception as e:  # noqa: BLE001
        FAIL.append((name, "%s: %s" % (type(e).__name__, e)))
        print("ERROR %s -> %s: %s" % (name, type(e).__name__, e))


def expect_error(code, fn, http=None):
    try:
        fn()
    except errors.AppError as e:
        assert e.code == code, "期望 %s 实际 %s" % (code, e.code)
        if http is not None:
            assert e.http == http, "期望 http %s 实际 %s" % (http, e.http)
        return
    raise AssertionError("没有抛错，期望 %s" % code)


def main():
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        p = DB + suffix
        if os.path.exists(p):
            os.remove(p)
    s = st.Store(path=DB)

    def t_tables():
        names = {r["name"] for r in s.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        want = {"schema_meta", "dsh_instance", "config", "handshake", "route",
                "creation_intent", "request", "request_evidence", "inbox_message"}
        missing = want - names
        assert not missing, "缺表 %s" % missing
        idx = {r["name"] for r in s.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'u%'")}
        assert "ux_handshake_active" in idx and "ux_request_client" in idx \
            and "ux_inbox_sender" in idx, "唯一索引缺失 %s" % idx

    def t_config():
        cfg = s.config()
        assert cfg["revision"] == 1, cfg
        assert cfg["idleTimeoutMinutes"] == 10, cfg
        after = s.config_update(1, {"idleTimeoutMinutes": 15, "defaultWorkspaceId": "ws-1"})
        assert after["revision"] == 2 and after["idleTimeoutMinutes"] == 15, after
        assert after["defaultWorkspaceId"] == "ws-1"
        expect_error(errors.CONFIG_CONFLICT, lambda: s.config_update(1, {"idleTimeoutMinutes": 5}), 409)
        expect_error("INVALID_REQUEST", lambda: s.config_update(2, {"idleTimeoutMinutes": 0}), 400)

    def t_instance():
        a = s.instance_upsert("desktop:10119", "http://127.0.0.1:10119")
        b = s.instance_upsert("desktop:10119", "http://127.0.0.1:10119")
        assert a["instance_id"] == b["instance_id"], "profile_key 未复用"
        assert s.instance_get(a["instance_id"])["profile_key"] == "desktop:10119"

    def t_lease_create():
        lease = leases.create_or_renew(s, "wb-A", INST, "session-x1", "ws-1", "/ws", "x1", 15 * 60000)
        assert lease["generation"] == 1 and lease["state"] == "active"
        assert lease["expires_at"] - lease["created_at"] == 15 * 60000
        again = leases.create_or_renew(s, "wb-A", INST, "session-x1", "ws-1", "/ws", "x1", 15 * 60000)
        assert again["lease_id"] == lease["lease_id"], "重复握手不该新建"
        assert again["generation"] == 1
        pub = leases.public(again)
        assert pub["remainingMs"] > 0 and pub["idleTimeoutMinutes"] == 15

    def t_touch():
        lease = leases.active_for(s, INST, "session-x1")
        first = lease["expires_at"]
        time.sleep(0.01)
        t = leases.touch(s, lease["lease_id"])
        assert t["expires_at"] > first, "续租没推后"
        assert t["idle_since"] is None

    def t_idle_change():
        lease = leases.active_for(s, INST, "session-x1")
        expect_error(errors.STALE_GENERATION,
                     lambda: leases.set_idle_timeout(s, lease["lease_id"], 99, 5), 409)
        got = leases.set_idle_timeout(s, lease["lease_id"], lease["generation"], 7)
        assert got["idle_timeout_ms"] == 7 * 60000

    def t_request_idem():
        lease = leases.active_for(s, INST, "session-x1")
        r1, created = requests.begin(s, "wb-A", "cm-1", "hello", INST, "session-x1", "ws-1",
                                     lease["lease_id"], lease["generation"])
        assert created and r1["send_state"] == "pending"
        r2, created2 = requests.begin(s, "wb-A", "cm-1", "hello", INST, "session-x1", "ws-1")
        assert (not created2) and r2["request_id"] == r1["request_id"]
        expect_error(errors.IDEMPOTENCY_CONFLICT,
                     lambda: requests.begin(s, "wb-A", "cm-1", "changed", INST, "session-x1", "ws-1"), 409)

    def t_request_state():
        r = requests.find_by_client(s, "wb-A", "cm-1")
        requests.mark_dispatching(s, r["request_id"], "pr-1", "env-1")
        assert requests.get(s, r["request_id"])["send_state"] == "dispatching"
        requests.mark_accepted(s, r["request_id"])
        got = requests.get(s, r["request_id"])
        assert got["send_state"] == "accepted" and got["accepted_at"]
        expect_error("INVALID_REQUEST", lambda: requests.mark_failed(s, r["request_id"], "x"), 409)
        assert requests.find_by_client(s, "wb-A", "cm-1")["dsh_prompt_request_id"] == "pr-1"

    def t_recover():
        r, _ = requests.begin(s, "wb-A", "cm-2", "second", INST, "session-x1", "ws-1")
        requests.mark_dispatching(s, r["request_id"], "pr-2", "env-2")
        n = requests.recover_on_startup(s)
        assert n >= 1, "重启恢复数量为 0"
        assert requests.get(s, r["request_id"])["send_state"] == "unknown"
        assert "restart" in (requests.get(s, r["request_id"])["upstream_error"] or "")

    def t_inflight():
        rows = requests.inflight_for(s, INST, "session-x1")
        states = {x["send_state"] for x in rows}
        assert states <= {"pending", "dispatching", "accepted"}, states

    def t_evidence():
        r = requests.find_by_client(s, "wb-A", "cm-1")
        requests.evidence_upsert(s, r["request_id"], 8, 1, 4, 19, {"kind": "completed"}, "matched")
        requests.evidence_upsert(s, r["request_id"], 8, 1, 4, 21, {"kind": "aborted", "reason": {"kind": "user"}}, "matched")
        ev = requests.evidence_get(s, r["request_id"])
        assert ev["turnEndSeq"] == 21 and ev["reason"]["kind"] == "aborted", ev
        cnt = s.conn.execute("SELECT COUNT(*) c FROM request_evidence").fetchone()["c"]
        assert cnt == 1, "evidence 不是单行覆盖：%s" % cnt
        pub = requests.public(requests.get(s, r["request_id"]), ev)
        assert pub["evidence"]["association"] == "matched"

    def t_inbox():
        m1, c1 = inbox.post(s, "wb-B", "im-1", "收到", INST, "session-x1", "wb-A", None, None)
        assert c1 and m1["state"] == "available"
        m2, c2 = inbox.post(s, "wb-B", "im-1", "收到", INST, "session-x1", "wb-A", None, None)
        assert (not c2) and m2["message_id"] == m1["message_id"]
        expect_error(errors.IDEMPOTENCY_CONFLICT,
                     lambda: inbox.post(s, "wb-B", "im-1", "不同", INST, "session-x1", "wb-A"), 409)
        got = inbox.claim(s, "wb-A", limit=5)
        assert len(got) == 1 and got[0]["state"] == "claimed" and got[0]["claim_token"], got
        token = got[0]["claim_token"]
        expect_error(errors.CLAIM_EXPIRED,
                     lambda: inbox.ack(s, m1["message_id"], "wrong-token"), 409)
        acked = inbox.ack(s, m1["message_id"], token)
        assert acked["state"] == "acked" and acked["acked_at"]
        assert inbox.ack(s, m1["message_id"], token)["state"] == "acked", "重复 ack 应幂等"

    def t_inbox_reclaim():
        m, _ = inbox.post(s, "wb-C", "im-2", "可回收", INST, "session-x1", "wb-A")
        first = inbox.claim(s, "wb-A", limit=5, ttl_ms=1)  # 立即过期
        assert any(x["message_id"] == m["message_id"] for x in first), first
        time.sleep(0.01)
        second = inbox.claim(s, "wb-A", limit=5, ttl_ms=60000)
        hit = [x for x in second if x["message_id"] == m["message_id"]]
        assert hit and hit[0]["claim_token"] != first[0]["claim_token"], "过期凭据没被回收"

    def t_inbox_unassigned_switch():
        inbox.post(s, "wb-D", "im-3", "广播", INST, "session-x1", None)
        no_bc = inbox.claim(s, "wb-Z", limit=5, include_unassigned=False)
        assert all(x["recipient_wb_session_id"] == "wb-Z" for x in no_bc), no_bc

    def t_release():
        lease = leases.active_for(s, INST, "session-x1")
        expect_error(errors.STALE_GENERATION,
                     lambda: leases.release(s, lease["lease_id"], lease["generation"] + 1), 409)

    def t_release_ok():
        lease = leases.active_for(s, INST, "session-x1")
        out = leases.release(s, lease["lease_id"], lease["generation"], leases.REASON_MANUAL)
        assert out["state"] == "released" and out["release_reason"] == "manual"
        assert leases.route_get(s, "wb-A")["lastLeaseId"] is None, "route 未清理"
        new = leases.create_or_renew(s, "wb-A", INST, "session-x1", "ws-1")
        assert new["generation"] == lease["generation"] + 1, "代次未递增：%s" % new["generation"]
        assert new["lease_id"] != lease["lease_id"]

    def t_expire():
        lease = leases.active_for(s, INST, "session-x1")
        got = leases.expire_due(s, lease["expires_at"] + 1)
        assert lease["lease_id"] in got, got
        now = leases.get(s, lease["lease_id"])
        assert now["state"] == "expired" and now["release_reason"] == "idle_timeout"

    def t_session_gone():
        lease = leases.create_or_renew(s, "wb-E", INST, "session-gone-1", "ws-1")
        out = leases.mark_session_gone(s, INST, "session-gone-1")
        assert lease["lease_id"] in out
        assert leases.get(s, lease["lease_id"])["release_reason"] == "session_gone"

    def t_resolve():
        s.config_update(s.config()["revision"], {"defaultWorkspaceId": "ws-1",
                                                 "defaultInstanceId": INST,
                                                 "defaultSessionId": None})
        r = leases.resolve(s, "wb-F")
        assert r["kind"] == "create" and r["workspaceId"] == "ws-1", r
        lease = leases.create_or_renew(s, "wb-F", INST, "session-f1", "ws-1")
        r2 = leases.resolve(s, "wb-F")
        assert r2["kind"] == "lease" and r2["lease"]["lease_id"] == lease["lease_id"], r2
        r3 = leases.resolve(s, "wb-F", {"leaseId": lease["lease_id"]})
        assert r3["source"] == "explicit_lease"
        r4 = leases.resolve(s, "wb-F", {"dshSessionId": "session-x1"})
        assert r4["kind"] == "adopt", r4
        expect_error(errors.LEASE_NOT_FOUND,
                     lambda: leases.resolve(s, "wb-F", {"leaseId": "lease-nope"}), 404)

    for name, fn in [("七张表与唯一索引", t_tables), ("config 乐观锁", t_config),
                     ("instance 复用", t_instance), ("握手生成/重复握手", t_lease_create),
                     ("续租", t_touch), ("idle 改期与代次校验", t_idle_change),
                     ("request 幂等", t_request_idem), ("request 状态机", t_request_state),
                     ("重启恢复 dispatching→unknown", t_recover), ("in-flight 查询", t_inflight),
                     ("evidence 覆盖写", t_evidence), ("inbox 幂等/领取/确认", t_inbox),
                     ("claim 过期回收", t_inbox_reclaim), ("includeUnassigned 开关", t_inbox_unassigned_switch),
                     ("release 代次拦截", t_release), ("release 与代次递增", t_release_ok),
                     ("过期回收", t_expire), ("session_gone 释放", t_session_gone),
                     ("路由解析优先级", t_resolve)]:
        check(name, fn)

    from src import paths  # noqa: F401
    s.close()
    print("\n合计 %d 项：PASS %d / FAIL %d" % (len(PASS) + len(FAIL), len(PASS), len(FAIL)))
    if FAIL:
        for n, e in FAIL:
            print("  - %s: %s" % (n, e))
        return 1
    return 0


if __name__ == "__main__":
    INST = "inst-test-1"
    sys.exit(main())
