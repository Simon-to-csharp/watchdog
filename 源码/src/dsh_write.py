# -*- coding: utf-8 -*-
# 管什么：写侧语义 —— session/prompt 投递封装、同一 DSH 会话串行化（D1 保守策略）。
# 不管什么：不重试、不判断完成、不选会话、不落库（落库在 store 层）。
"""DSH 写侧：投递 + 单会话串行门。"""

from __future__ import annotations

import threading
import time

from . import errors, logx


class SessionGate:
    """同一 DSH 会话同一时刻只允许 1 个 in-flight 请求；不同会话互不影响（D6）。

    D1 保守策略：同一会话的 prompt 串行，等调用方拿到前一个 turn/end 再发下一个。
    这里只提供互斥和占用查询，不替调用方判断完成。
    """

    def __init__(self) -> None:
        self._mu = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}
        self._holder: dict[str, dict] = {}

    def _lock_for(self, session_id: str) -> threading.Lock:
        with self._mu:
            lock = self._locks.get(session_id)
            if lock is None:
                lock = threading.Lock()
                self._locks[session_id] = lock
            return lock

    def try_acquire(self, session_id: str, owner: str, wait_ms: int = 0) -> bool:
        lock = self._lock_for(session_id)
        got = lock.acquire(timeout=max(0, wait_ms) / 1000.0) if wait_ms else lock.acquire(False)
        if got:
            with self._mu:
                self._holder[session_id] = {"owner": owner, "since": int(time.time() * 1000)}
        return got

    def release(self, session_id: str) -> None:
        lock = self._lock_for(session_id)
        with self._mu:
            self._holder.pop(session_id, None)
        try:
            lock.release()
        except RuntimeError:
            pass

    def holder(self, session_id: str) -> dict | None:
        with self._mu:
            return dict(self._holder[session_id]) if session_id in self._holder else None

    def busy_error(self, session_id: str) -> errors.AppError:
        h = self.holder(session_id) or {}
        return errors.conflict(errors.SESSION_BUSY, "该 DSH 会话已有投递在执行",
                               occupiedBy={"wbSessionId": h.get("owner") or "",
                                           "shortName": h.get("owner") or ""},
                               remainingMs=None, expiresAt=None)


GATE = SessionGate()


def send(gw, session_id: str, text: str, request_id: str | None = None,
         owner: str = "", wait_ms: int = 0, envelope_rpc_id: str | None = None) -> dict:
    """串行门内投递。返回 requestId / 外层 rpcId / accepted。"""
    if not GATE.try_acquire(session_id, owner or "local", wait_ms=wait_ms):
        raise GATE.busy_error(session_id)
    try:
        t0 = time.time()
        res = gw.session_prompt(session_id, text, request_id=request_id,
                                envelope_rpc_id=envelope_rpc_id)
        res["elapsedMs"] = int((time.time() - t0) * 1000)
        logx.log("dsh.prompt", "已投递", sid=session_id, req=res.get("requestId"),
                 accepted=res.get("accepted"), ms=res["elapsedMs"])
        return res
    finally:
        GATE.release(session_id)
