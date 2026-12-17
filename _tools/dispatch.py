# -*- coding: utf-8 -*-
"""派活闭环（2.1.22 阶段 C）：发任务 → 跟踪终态 → 身份分区记账 → 显式确认。

用法：
    python dispatch.py <task.json> <标签> --wait [--port 7790] [--session wb-live]
    python dispatch.py --check  [--port 7790] [--session wb-live]
    python dispatch.py --resume [--port 7790] [--session wb-live]
    python dispatch.py --ack <requestId> [--port 7790] [--session wb-live]

退出码：
    --wait   : 0 completed；1 failed/发送失败；2 参数/记录问题；3 轮次耗尽仍 unknown
    --check  : 2 异常或无法核实 > 1 有终态待确认 > 3 仅跟踪中 > 0 全清
    --resume : 0 已合并/已终态；3 仍有跟踪中；2 异常或待核实
    --ack    : 0 确认成功；1 接口失败；2 参数错误

约定：
    - 台账与结果文件按本脚本所在目录定位（随安装包走），不写死开发机路径。
    - 记录保留 port / wb / instanceId / 目标会话 / 幂等键；先按身份+幂等键归并，
      拿到 requestId 后按请求去重。旧账缺归属先用服务端可证明归属的方式核实，
      核实不了列「待核实」，绝不盲发。
    - 任何命令都不会自动 ACK；只有显式 --ack <requestId> 才确认。
"""
import contextlib
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
# 隔离测试可以把台账/结果换到独立目录（DSH_DISPATCH_HOME）。正式运行不设这个变量，
# 台账仍在本脚本同级的 _tools\ 下随包走。
BASE = os.path.abspath(os.environ.get("DSH_DISPATCH_HOME") or BASE)
LEDGER = os.path.join(BASE, "ledger.jsonl")
VIEW = os.path.join(BASE, "派活台账.md")
RESULTS = os.path.join(BASE, ".results")
LOCK = os.path.join(BASE, ".ledger.lock")

TERMINAL = ("completed", "failed", "cancelled", "aborted", "error")


def _env_int(name: str, default: int) -> int:
    """测试用的覆盖开关：只影响 --wait 的轮次与单轮秒数，默认值不变。"""
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


MAX_ROUNDS = _env_int("DSH_DISPATCH_MAX_ROUNDS", 24)
ROUND_SEC = _env_int("DSH_DISPATCH_ROUND_SEC", 300)
FLAGS_WITH_VALUE = ("--port", "--session", "--ack", "--close", "--reason", "--instance")


def writable_problem(home: str | None = None) -> str:
    """2.1.23 V3 前置：检查台账目录是否可写；不可写返回**可读原因**，可写返回空串。

    为什么要在发送前查：派活是「登记 → 发送 → 跟踪」，登记写不进去就会出现
    「上游已经收到、本地却没有账」的半条状态，事后无法对账（这正是 V3 要防的）。
    所以**先验证可写，再决定要不要发**；不可写就退出 2、零投递、不留半条账。
    """
    target = home or BASE
    try:
        os.makedirs(target, exist_ok=True)
    except OSError as exc:
        return ("台账目录无法创建：%s（%s）。"
                "请用环境变量 DSH_DISPATCH_HOME 指定一个可写目录后重试。"
                % (target, exc.strerror or exc))
    probe = os.path.join(target, ".write-probe-%d" % os.getpid())
    try:
        with open(probe, "w", encoding="utf-8") as fh:
            fh.write("ok")
        os.remove(probe)
    except OSError as exc:
        return ("台账目录不可写：%s（%s）。"
                "请用环境变量 DSH_DISPATCH_HOME 指定一个可写目录后重试。"
                % (target, exc.strerror or exc))
    # 结果子目录也要能建（--wait 落结果文件要用）
    results = os.path.join(target, ".results")
    try:
        os.makedirs(results, exist_ok=True)
        probe2 = os.path.join(results, ".write-probe-%d" % os.getpid())
        with open(probe2, "w", encoding="utf-8") as fh:
            fh.write("ok")
        os.remove(probe2)
    except OSError as exc:
        return ("结果目录不可写：%s（%s）。"
                "请用环境变量 DSH_DISPATCH_HOME 指定一个可写目录后重试。"
                % (results, exc.strerror or exc))
    return ""

_PROC_LOCK = threading.RLock()
_TLS = threading.local()


class ApiError(Exception):
    def __init__(self, status, payload):
        self.status = status
        self.payload = payload if isinstance(payload, dict) else {}
        err = self.payload.get("error") if isinstance(self.payload, dict) else None
        err = err if isinstance(err, dict) else {}
        self.code = err.get("code") or ""
        self.message = err.get("message") or ""
        super().__init__("HTTP %s %s %s" % (status, self.code, self.message))


def _now():
    return time.strftime("%m-%d %H:%M:%S")


def _err_text(exc):
    if isinstance(exc, ApiError):
        return "HTTP %s %s %s" % (exc.status, exc.code, exc.message)
    return "%s: %s" % (type(exc).__name__, exc)


# ---------------------------------------------------------------- 锁与文件

@contextlib.contextmanager
def _locked():
    """进程内 RLock + 跨进程文件锁；同一线程重入不会重复抢文件锁。

    读旧结果、判断终态、写独立临时文件、替换目标文件全部在这一个互斥区里完成，
    并发落盘不会互相截断。
    """
    with _PROC_LOCK:
        depth = int(getattr(_TLS, "lock_depth", 0) or 0)
        if depth:
            _TLS.lock_depth = depth + 1
            try:
                yield
            finally:
                _TLS.lock_depth = depth
            return
        os.makedirs(BASE, exist_ok=True)
        fh = open(LOCK, "a+b")
        locked = False
        try:
            try:
                fh.seek(0, os.SEEK_END)
                if fh.tell() == 0:
                    fh.write(b"0")
                    fh.flush()
                fh.seek(0)
                import msvcrt
                msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                locked = True
            except Exception:  # noqa: BLE001 非 Windows 或锁不可用时保留进程内串行
                locked = False
            _TLS.lock_depth = 1
            try:
                yield
            finally:
                _TLS.lock_depth = 0
        finally:
            if locked:
                try:
                    import msvcrt
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                except Exception:  # noqa: BLE001
                    pass
            try:
                fh.close()
            except Exception:  # noqa: BLE001
                pass


def _append(rec: dict) -> None:
    line = json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n"
    with _locked():
        with open(LEDGER, "a", encoding="utf-8", newline="\n") as f:
            f.write(line)
            f.flush()
            os.fsync(f.fileno())


def _load() -> list:
    with _locked():
        if not os.path.isfile(LEDGER):
            return []
        out = []
        with open(LEDGER, encoding="utf-8") as f:
            for ln in f:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    item = json.loads(ln)
                except ValueError:
                    continue
                if isinstance(item, dict):
                    out.append(item)
        return out


def _atomic_write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.%d.%d.%s.tmp" % (path, os.getpid(), threading.get_ident(),
                               os.urandom(4).hex())
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _write_result(rid: str, payload: dict) -> None:
    """结果文件原子写；已有终态不被迟到 unknown/非终态覆盖。

    读旧、判断、写临时、替换全过程在同一互斥区，两个进程同时补同一 request 不会写出半截文件。
    """
    if not rid:
        return
    os.makedirs(RESULTS, exist_ok=True)
    path = os.path.join(RESULTS, rid + ".json")
    with _locked():
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    old = json.load(fh)
                if isinstance(old, dict) and old.get("outcome") in TERMINAL:
                    return
            except Exception:  # noqa: BLE001 损坏文件允许被新结果替换
                pass
        _atomic_write(path, json.dumps(payload, ensure_ascii=False))


# ---------------------------------------------------------------- 台账归并

def _wb_of(r: dict) -> str:
    return str(r.get("wb") or r.get("wbSessionId") or "").strip()


def _port_of(r: dict):
    try:
        return int(r.get("port")) if r.get("port") is not None else None
    except (TypeError, ValueError):
        return None


def _session_of(r: dict) -> str:
    return str(r.get("session") or r.get("dshSessionId") or "")


def _idem_of(r: dict) -> str:
    return str(r.get("idemKey") or r.get("clientMessageId") or "")


def _new_entry(r: dict, wb_override: str = "") -> dict:
    wb = wb_override or _wb_of(r)
    return {"wb": wb, "port": _port_of(r), "session": _session_of(r),
            "instanceId": r.get("instanceId") or "", "idemKey": _idem_of(r),
            "requestId": r.get("requestId") or "", "label": r.get("label") or "",
            "state": r.get("state") or "", "at": r.get("at") or "",
            "closeKind": r.get("closeKind"), "unknownStopped": r.get("unknownStopped"),
            "prevState": r.get("prevState"),
            "_unknownOwner": not bool(wb)}


def _merge_into(ent: dict, r: dict, stale: bool = False) -> None:
    """把一条记录并进 entry。

    stale=True 表示这是「被并入别人的无归属旧行」（C-RW1）：它只能补空缺，
    不许覆盖已归属那行的标签/时间/状态——否则视图里会显示旧行的标签。
    """
    wb = _wb_of(r)
    if wb:
        ent["wb"] = wb
        ent["_unknownOwner"] = False
    port = _port_of(r)
    if port is not None and (not stale or ent.get("port") is None):
        ent["port"] = port
    sess = _session_of(r)
    if sess and (not stale or not ent.get("session")):
        ent["session"] = sess
    inst = r.get("instanceId") or ""
    if inst and (not stale or not ent.get("instanceId")):
        ent["instanceId"] = inst
    idem = _idem_of(r)
    if idem and (not stale or not ent.get("idemKey")):
        ent["idemKey"] = idem
    rid = r.get("requestId") or ""
    if rid and (not stale or not ent.get("requestId")):
        ent["requestId"] = rid
    label = r.get("label") or ""
    if label and (not stale or not ent.get("label")):
        ent["label"] = label
    at = r.get("at") or ""
    if at and (not stale or not ent.get("at")):
        ent["at"] = at
    new_state = r.get("state") or ""
    if new_state and (not stale or not ent.get("state")):
        cur = ent.get("state") or ""
        if cur in TERMINAL and new_state not in TERMINAL:
            return
        ent["state"] = new_state
    # 2.1.23 OBS-1：结案记录要带上结案属性，否则视图与统计拿不到「结果未知」分类
    for key in ("closeKind", "unknownStopped", "prevState", "reason"):
        if r.get(key) is not None and (not stale or ent.get(key) is None):
            ent[key] = r[key]


def _adopted_owner_map(records: list) -> tuple:
    """从「已有明确身份」的记录里建立 rid / 幂等键 → 身份 的映射。

    C-RW1 修法的前半：旧账补过归属之后，ledger 里同时存在无归属旧行和已归属新行；
    后者是服务端证明过的归属，直接拿它当权威，旧行就该并到同一条 entry 里。
    只有唯一身份时才采纳；同一 rid/幂等键出现两个不同身份说明账被人手工改过，
    不猜，留给 _resolve_unowned 列待核实。
    """
    by_rid = {}
    by_idem = {}
    for r in records:
        wb = _wb_of(r)
        if not wb:
            continue
        rid = r.get("requestId") or ""
        if rid:
            by_rid.setdefault(rid, set()).add(wb)
        idem = _idem_of(r)
        if idem:
            by_idem.setdefault(idem, set()).add(wb)
    rid_map = {k: next(iter(v)) for k, v in by_rid.items() if len(v) == 1}
    idem_map = {k: next(iter(v)) for k, v in by_idem.items() if len(v) == 1}
    return rid_map, idem_map


def _merged_entries() -> list:
    """身份分区归并：先按 (身份, 幂等键) 关联；有 requestId 后按 (身份, requestId) 去重。

    两遍走（C-RW1 修复）：
      第一遍只处理有身份的记录，得出 rid/幂等键 → 身份 的权威映射；
      第二遍处理全部记录，无归属旧行先按 rid、再按幂等键并入已归属的那条 entry。
    这样补过账之后旧行不会另起一条：视图不再同一 requestId 两行，--check 也不再
    每次重复「归属已核实」。映射里没有的（真·从未核实过的旧账）仍单独成条，
    由 --check/--resume 拿服务端证据核实，绝不按猜测合并、绝不盲发。
    """
    records = _load()
    rid_owner, idem_owner = _adopted_owner_map(records)
    entries = []
    by_req = {}
    by_idem = {}

    def _owner_for(r: dict) -> str:
        wb = _wb_of(r)
        if wb:
            return wb
        rid = r.get("requestId") or ""
        if rid and rid in rid_owner:
            return rid_owner[rid]
        idem = _idem_of(r)
        if idem and idem in idem_owner:
            return idem_owner[idem]
        return ""

    for r in records:
        wb = _owner_for(r)
        rid = r.get("requestId") or ""
        idem = _idem_of(r)
        port = _port_of(r)
        sess = _session_of(r)
        # 幂等键是主关联键；没有幂等键的记录才退回 (端口, 目标会话) 组合
        idem_key = (wb, idem) if idem else (wb, "", port, sess)
        if rid:
            req_key = (wb, rid)
            ent = by_req.get(req_key)
            if ent is None:
                cand = by_idem.get(idem_key)
                if cand is not None and not cand.get("requestId"):
                    ent = cand
                    ent["requestId"] = rid
                    by_req[req_key] = ent
            if ent is None:
                ent = _new_entry(r, wb_override=wb)
                entries.append(ent)
                by_req[req_key] = ent
            by_idem.setdefault(idem_key, ent)
        else:
            ent = by_idem.get(idem_key)
            if ent is None:
                ent = _new_entry(r, wb_override=wb)
                entries.append(ent)
                by_idem[idem_key] = ent
        # 无归属旧行（wb 原值为空）并入已归属 entry 时按「只补空缺」合并，
        # 不许覆盖权威行的标签/时间/状态，否则视图显示的是旧行的信息（C-RW1 副作用）。
        stale = (not _wb_of(r)) and bool(wb)
        _merge_into(ent, r, stale=stale)
        # 旧行被并入已归属 entry 时，它的「无归属」不该把已归属状态改回去
        if wb and ent.get("wb") == wb:
            ent["_unknownOwner"] = False
    return entries


def _mine_entries(entries, session) -> list:
    """本身份的记录，按 requestId 去重。

    一次运行里可能同时存在「旧账缺归属」和「已归属」两条指向同一 requestId 的记录
    （旧账刚被核实、新账本来就在）；不去重会把同一条请求算两次待确认。
    没有 requestId 的记录按幂等键去重，避免同一 intent 重复计数。
    """
    seen_rid, seen_idem, mine = set(), set(), []
    for e in entries:
        if e.get("wb") != session:
            continue
        rid = e.get("requestId") or ""
        if rid:
            if rid in seen_rid:
                continue
            seen_rid.add(rid)
            mine.append(e)
            continue
        idem = e.get("idemKey") or ""
        if idem:
            if idem in seen_idem:
                continue
            seen_idem.add(idem)
        mine.append(e)
    return mine


def _view() -> str:
    lines = ["# 派活台账（视图；真源 ledger.jsonl）\n",
             "| 时间 | 标签 | WB身份 | 实例 | 端口 | 目标会话 | 幂等键 | 请求ID | 状态 |",
             "|---|---|---|---|---|---|---|---|---|"]
    def cell(v):
        return str(v if v is not None else "").replace("|", "\\|")
    for r in _merged_entries():
        lines.append("| %s | %s | %s | %s | %s | %s | %s | `%s` | %s |" % (
            cell(r.get("at")), cell(r.get("label")),
            cell(r.get("wb") or "(缺归属)"), cell(r.get("instanceId")),
            cell(r.get("port")), cell(r.get("session")),
            cell(r.get("idemKey")), cell(r.get("requestId") or r.get("idemKey")),
            cell(r.get("state") or "?")))
    text = "\n".join(lines) + "\n"
    with _locked():
        _atomic_write(VIEW, text)
    return text


# ---------------------------------------------------------------- HTTP

def _http(port, session, path, payload=None, timeout=60):
    url = "http://127.0.0.1:%d%s" % (port, path)
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if payload is not None else "GET")
    req.add_header("X-Wb-Session-Id", session)
    if data is not None:
        req.add_header("content-type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8") or "{}"
            return json.loads(raw)
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            body = json.loads(raw or "{}")
        except ValueError:
            body = {"error": {"message": raw[:300]}}
        raise ApiError(e.code, body)


def _get_pending_all(port, session, observe=True, timeout=40):
    """分页取完当前身份的全部未确认终态；同时返回 inflight/unacked 计数。"""
    items = []
    cursor = None
    last = {}
    for _ in range(100):
        q = "limit=100&observe=%d" % (1 if observe else 0)
        if cursor:
            q += "&cursor=" + urllib.parse.quote(cursor, safe="")
        d = _http(port, session, "/v2/notifications/pending?" + q, timeout=timeout)
        if not d.get("ok"):
            raise ApiError(200, d)
        data = d.get("data") or {}
        last = data
        items.extend(x for x in (data.get("items") or []) if isinstance(x, dict))
        cursor = data.get("nextCursor")
        if data.get("hasMore") and cursor:
            continue
        return {"items": items,
                "inflightCount": int(data.get("inflightCount") or 0),
                "unackedCount": int(data.get("unackedCount") or 0),
                "allClear": bool(data.get("allClear")),
                "last": last}
    raise RuntimeError("通知分页超过 100 页")


def _find_by_idem(port, session, entry):
    """按原身份 + 幂等键在服务端请求历史里找唯一关联（历史接口本身按调用方过滤）。"""
    idem = entry.get("idemKey") or ""
    if not idem:
        return []
    params = [("limit", "100")]
    if entry.get("instanceId"):
        params.append(("instanceId", entry["instanceId"]))
    if entry.get("session"):
        params.append(("dshSessionId", entry["session"]))
    found = {}
    cursor = None
    for _ in range(100):
        q = list(params)
        if cursor:
            q.append(("cursor", cursor))
        path = "/v2/requests?" + urllib.parse.urlencode(q)
        d = _http(port, session, path, timeout=20)
        if not d.get("ok"):
            raise ApiError(200, d)
        data = d.get("data") or {}
        for item in data.get("items") or []:
            if item.get("clientMessageId") == idem and item.get("requestId"):
                found[item["requestId"]] = item
        cursor = data.get("nextCursor")
        if not cursor or len(found) > 1:
            break
    return list(found.values())


def _reconcile(port, session, entry):
    """缺 requestId 的旧账：按原身份+幂等键核对。返回 (requestId|None, item|None, why)。"""
    if not entry.get("idemKey"):
        return None, None, "缺幂等键，无法核对"
    hits = _find_by_idem(port, session, entry)
    if len(hits) == 1:
        return hits[0]["requestId"], hits[0], "ok"
    if not hits:
        return None, None, "服务端未找到同身份同幂等键的请求"
    return None, None, "匹配到多个 requestId（%s），需人工核实" % ", ".join(
        sorted(h["requestId"] for h in hits[:5]))


def _persist_owner(session, port, entry, item, rid) -> None:
    """把「服务端证明属于本身份」的旧账补上归属（只补账，不改终态）。"""
    _append({"at": _now(), "state": item.get("outcome") or entry.get("state") or "unknown",
             "wb": session, "port": port,
             "instanceId": item.get("instanceId") or entry.get("instanceId") or "",
             "session": item.get("dshSessionId") or entry.get("session") or "",
             "idemKey": entry.get("idemKey") or item.get("clientMessageId") or "",
             "requestId": rid, "label": entry.get("label") or "",
             "reconciled": True})
    entry["requestId"] = rid
    entry["wb"] = session
    entry["_unknownOwner"] = False
    if item.get("instanceId"):
        entry["instanceId"] = item.get("instanceId")
    if item.get("dshSessionId"):
        entry["session"] = item.get("dshSessionId")


def _persist_reconcile(session, port, entry, item):
    rid = item.get("requestId")
    _append({"at": _now(), "state": entry.get("state") or "sent",
             "wb": session, "port": port,
             "instanceId": item.get("instanceId") or entry.get("instanceId") or "",
             "session": item.get("dshSessionId") or entry.get("session") or "",
             "idemKey": entry.get("idemKey") or item.get("clientMessageId") or "",
             "requestId": rid, "label": entry.get("label") or "",
             "reconciled": True})
    entry["requestId"] = rid
    entry["wb"] = session
    entry["_unknownOwner"] = False
    if item.get("instanceId"):
        entry["instanceId"] = item.get("instanceId")
    if item.get("dshSessionId"):
        entry["session"] = item.get("dshSessionId")


def _request_snapshot(port, session, rid):
    d = _http(port, session, "/v2/requests/%s" % urllib.parse.quote(rid, safe=""), timeout=20)
    if not d.get("ok"):
        raise ApiError(200, d)
    data = d.get("data") or {}
    return data, (data.get("request") or {})


def _resolve_unowned(port, session, entries):
    """旧账缺归属：先用服务端可证明归属的方式核实，核实不了就列待核实。

    - 有 requestId：GET /v2/requests/{id} 按调用方取行。
        200 → 服务端证明属于本身份，补账；
        404 → 服务端明确证明「本人看不到这条」，记为 foreign（异主或已不存在），
              不计入异常、不发送、不 ACK；
        其它错误 → 无法核实，列待核实。
    - 只有幂等键：按本身份查历史，唯一命中才算核实（多个命中不许猜）。
    无论哪条，都只补账、不发送、不 ACK。
    返回 (claimed, foreign, problems)。
    """
    claimed, foreign, problems = [], [], []
    for e in entries:
        if e.get("wb"):
            continue
        rid = e.get("requestId") or ""
        try:
            if rid:
                _data, req = _request_snapshot(port, session, rid)
                _persist_owner(session, port, e, req, rid)
                claimed.append(e)
                continue
            if e.get("idemKey"):
                found_rid, item, why = _reconcile(port, session, e)
                if found_rid:
                    _persist_reconcile(session, port, e, item)
                    claimed.append(e)
                else:
                    problems.append((e, why))
                continue
            problems.append((e, "缺 requestId 与幂等键，无法核对"))
        except ApiError as exc:
            if exc.status == 404:
                foreign.append(e)
            else:
                problems.append((e, "核对失败：%s" % _err_text(exc)))
        except Exception as exc:  # noqa: BLE001
            problems.append((e, "核对失败：%s" % _err_text(exc)))
    return claimed, foreign, problems


# ---------------------------------------------------------------- 命令

def do_check(port, session) -> int:
    entries = _merged_entries()
    print("检查身份：wb=%s port=%d" % (session, port))

    claimed, foreign, unowned = _resolve_unowned(port, session, entries)
    for e in claimed:
        print("[归属已核实] request=%s idem=%s label=%s"
              % (e.get("requestId") or "-", e.get("idemKey") or "-", e.get("label") or "-"))
    problem = 0
    for e in foreign:
        print("[非本人/已不存在] request=%s idem=%s label=%s（服务端 404，不计入异常）"
              % (e.get("requestId") or "-", e.get("idemKey") or "-", e.get("label") or "-"))
    for e, why in unowned:
        print("[待核实] %s idem=%s request=%s state=%s label=%s"
              % (why, e.get("idemKey") or "-", e.get("requestId") or "-",
                 e.get("state") or "-", e.get("label") or "-"))
        problem += 1
    if unowned:
        print("  提示：旧账已归档？换过派活身份的话，可把 _tools\\ledger.jsonl 归档后重试。")

    mine = _mine_entries(entries, session)
    pending_ack = tracking = 0

    try:
        pend = _get_pending_all(port, session, observe=True)
    except Exception as exc:  # noqa: BLE001
        print("[异常] 查询通知清单失败：%s" % _err_text(exc))
        pend = None
        problem += 1
    notif = {}
    coverage = ""
    if pend:
        for item in pend["items"]:
            if item.get("requestId"):
                notif[item["requestId"]] = item
        coverage = str((pend.get("last") or {}).get("observationCoverage") or "")
    # 服务端明确说「这批在途项没核实成」（coverage=unavailable）时不能只报跟踪中：
    # 那等于用「没查到」冒充「还在跑」。按契约 2 = 异常或无法核实，优先于 1/3。
    if pend is not None and coverage == "unavailable" and pend["inflightCount"] > 0:
        print("[无法核实] 服务端在途 %d 项本次观测覆盖度=unavailable（上游不可达或全部观测失败）"
              % pend["inflightCount"])
        problem += 1

    seen = set()
    unknown_stopped = 0   # 2.1.23 DISP-6：已结案但「结果未知」的历史数，只显示不阻塞
    for e in mine:
        rid = e.get("requestId") or ""
        state = e.get("state") or ""
        # 2.1.23 DISP-6：已本地结案（closed）不再算异常；历史「结果未知」单独计数展示。
        if state == "closed":
            if e.get("closeKind") == "unknown_stopped" or e.get("unknownStopped"):
                unknown_stopped += 1
            continue
        if not rid:
            if state == "rejected":
                print("[异常] 发送被拒绝且无 requestId：label=%s idem=%s"
                      % (e.get("label"), e.get("idemKey")))
                problem += 1
                continue
            try:
                rid, item, why = _reconcile(port, session, e)
            except Exception as exc:  # noqa: BLE001
                print("[异常] 核对缺 ID 记录失败：idem=%s %s"
                      % (e.get("idemKey"), _err_text(exc)))
                problem += 1
                continue
            if not rid:
                print("[待核实] %s idem=%s label=%s"
                      % (why, e.get("idemKey"), e.get("label")))
                problem += 1
                continue
            _persist_reconcile(session, port, e, item)
        seen.add(rid)
        try:
            _data, req = _request_snapshot(port, session, rid)
            oc = req.get("outcome") or "pending"
        except Exception as exc:  # noqa: BLE001
            print("[异常] 查询请求 %s 失败：%s" % (rid, _err_text(exc)))
            problem += 1
            continue
        if oc in TERMINAL:
            if rid in notif:
                print("[已完成未通知] %-24s outcome=%s label=%s"
                      % (rid, oc, e.get("label")))
                pending_ack += 1
            elif pend is not None:
                print("[已确认/无待通知] %-22s outcome=%s label=%s"
                      % (rid, oc, e.get("label")))
            else:
                print("[异常] %s 回执无法核实（通知清单不可用）" % rid)
                problem += 1
        elif oc == "pending":
            if rid in notif:
                print("[已完成未通知] %-24s outcome=%s label=%s"
                      % (rid, notif[rid].get("outcome"), e.get("label")))
                pending_ack += 1
            else:
                print("[跟踪中] %-28s label=%s" % (rid, e.get("label")))
                tracking += 1
        else:
            print("[异常] %s outcome=%s" % (rid, oc))
            problem += 1

    for rid, item in notif.items():
        if rid not in seen:
            print("[已完成未通知] %-24s outcome=%s（服务端待收，本地账未记）"
                  % (rid, item.get("outcome")))
            pending_ack += 1
    if pend is not None:
        tracking = max(tracking, pend["inflightCount"])

    print("---\n待确认 %d，跟踪中 %d，异常/待核实 %d%s"
          % (pending_ack, tracking, problem,
             ("，历史结果未知（已结案）%d" % unknown_stopped) if unknown_stopped else ""))
    _view()
    if problem:
        return 2
    if pending_ack:
        return 1
    if tracking:
        return 3
    return 0


def _find_entry_for_item(mine, item):
    rid = item.get("requestId")
    for e in mine:
        if e.get("requestId") == rid:
            return e
    idem = item.get("clientMessageId") or ""
    if not idem:
        return None
    cands = [e for e in mine if e.get("idemKey") == idem]
    if not cands:
        return None
    for e in cands:
        if (not item.get("instanceId") or not e.get("instanceId")
                or e.get("instanceId") == item.get("instanceId")) and \
                (not item.get("dshSessionId") or not e.get("session")
                 or e.get("session") == item.get("dshSessionId")):
            return e
    return cands[0]


def _result_from_item(item):
    return {"requestId": item.get("requestId"), "outcome": item.get("outcome"),
            "failedCode": item.get("failureCode"),
            "upstreamError": item.get("upstreamError"),
            "instanceId": item.get("instanceId"),
            "dshSessionId": item.get("dshSessionId"),
            "clientMessageId": item.get("clientMessageId"),
            "source": "notifications"}


def do_resume(port, session) -> int:
    entries = _merged_entries()
    print("续查身份：wb=%s port=%d" % (session, port))

    claimed, foreign, unowned = _resolve_unowned(port, session, entries)
    for e in claimed:
        print("[归属已核实] request=%s idem=%s label=%s"
              % (e.get("requestId") or "-", e.get("idemKey") or "-", e.get("label") or "-"))
    problem = tracking = resolved = 0
    for e in foreign:
        print("[非本人/已不存在] request=%s idem=%s label=%s（服务端 404，不计入异常）"
              % (e.get("requestId") or "-", e.get("idemKey") or "-", e.get("label") or "-"))
    for e, why in unowned:
        print("[待核实] %s idem=%s request=%s state=%s label=%s"
              % (why, e.get("idemKey") or "-", e.get("requestId") or "-",
                 e.get("state") or "-", e.get("label") or "-"))
        problem += 1
    if unowned:
        print("  提示：旧账已归档？换过派活身份的话，可把 _tools\\ledger.jsonl 归档后重试。")

    mine = _mine_entries(entries, session)

    try:
        pend = _get_pending_all(port, session, observe=True)
    except Exception as exc:  # noqa: BLE001
        print("[异常] 查询服务端待收记录失败：%s" % _err_text(exc))
        pend = None
        problem += 1
    notif = {}
    coverage = ""
    if pend:
        for item in pend["items"]:
            if item.get("requestId"):
                notif[item["requestId"]] = item
        coverage = str((pend.get("last") or {}).get("observationCoverage") or "")
    # 2.1.23 DISP-12：`--resume` 与 `--check` 对「无法核实」必须同口径。
    # 服务端明确说这批在途项没核实成（coverage=unavailable）时不能只报跟踪中，
    # 那等于把「没查到」当成「还在跑」。这一档优先于在途 3（DISP-11：2 > 3 > 0）。
    if pend is not None and coverage == "unavailable" and pend["inflightCount"] > 0:
        print("[无法核实] 服务端在途 %d 项本次观测覆盖度=unavailable"
              "（上游不可达或全部观测失败），不冒充仍在跟踪"
              % pend["inflightCount"])
        problem += 1
    elif pend is not None and coverage == "partial" and pend["inflightCount"] > 0:
        # 2.1.23 DISP-13：正常 partial（有进度）仍算跟踪中=3，但要把原因说清楚，
        # 不能只给一个「跟踪中」让人以为一切正常。
        print("[进度未齐] 覆盖度=partial（本批未观测完或证据缺页），"
              "在途 %d 项仍按跟踪中处理" % pend["inflightCount"])
    for rid, item in notif.items():
        ent = _find_entry_for_item(mine, item)
        state = item.get("outcome") or "completed"
        _write_result(rid, _result_from_item(item))
        label = ent.get("label") if ent else ""
        if ent is not None:
            ent["requestId"] = rid
            if ent.get("state") not in TERMINAL:
                _append({"at": _now(), "state": state, "wb": session, "port": port,
                         "instanceId": item.get("instanceId") or ent.get("instanceId") or "",
                         "session": item.get("dshSessionId") or ent.get("session") or "",
                         "idemKey": item.get("clientMessageId") or ent.get("idemKey") or "",
                         "requestId": rid, "label": label, "source": "notifications"})
                ent["state"] = state
                resolved += 1
            elif item.get("instanceId") and not ent.get("instanceId"):
                ent["instanceId"] = item.get("instanceId")
        else:
            _append({"at": _now(), "state": state, "wb": session, "port": port,
                     "instanceId": item.get("instanceId") or "",
                     "session": item.get("dshSessionId") or "",
                     "idemKey": item.get("clientMessageId") or "",
                     "requestId": rid, "label": "", "source": "notifications"})
            resolved += 1
        print("[结果已补] %-24s outcome=%s" % (rid, state))

    for e in mine:
        if e.get("state") in TERMINAL:
            continue
        if e.get("state") == "rejected":
            print("[跳过] 已被服务端拒绝，无 requestId：label=%s idem=%s"
                  % (e.get("label"), e.get("idemKey")))
            problem += 1
            continue
        rid = e.get("requestId") or ""
        if not rid:
            try:
                rid, item, why = _reconcile(port, session, e)
            except Exception as exc:  # noqa: BLE001
                print("[异常] 核对缺 ID 记录失败：idem=%s %s"
                      % (e.get("idemKey"), _err_text(exc)))
                problem += 1
                continue
            if not rid:
                print("[待核实] %s idem=%s label=%s"
                      % (why, e.get("idemKey"), e.get("label")))
                problem += 1
                continue
            _persist_reconcile(session, port, e, item)
        try:
            _data, req = _request_snapshot(port, session, rid)
            oc = req.get("outcome") or "pending"
        except Exception as exc:  # noqa: BLE001
            print("[异常] 查询请求 %s 失败：%s" % (rid, _err_text(exc)))
            problem += 1
            continue
        if oc in TERMINAL:
            payload = {"requestId": rid, "outcome": oc,
                       "failedCode": req.get("failureCode"),
                       "upstreamError": req.get("upstreamError"),
                       "evidence": req.get("evidence"),
                       "source": "request-detail"}
            _write_result(rid, payload)
            _append({"at": _now(), "state": oc, "wb": session, "port": port,
                     "instanceId": req.get("instanceId") or e.get("instanceId") or "",
                     "session": req.get("dshSessionId") or e.get("session") or "",
                     "idemKey": e.get("idemKey") or req.get("clientMessageId") or "",
                     "requestId": rid, "label": e.get("label") or "",
                     "source": "request-detail"})
            e["state"] = oc
            resolved += 1
            print("[结果已补] %-24s outcome=%s label=%s"
                  % (rid, oc, e.get("label")))
        elif oc == "pending":
            print("[跟踪中] %-28s label=%s" % (rid, e.get("label")))
            tracking += 1
        else:
            print("[异常] %s outcome=%s" % (rid, oc))
            problem += 1

    if pend is not None:
        tracking = max(tracking, pend["inflightCount"])
    print("---\n已补结果/终态 %d，跟踪中 %d，异常/待核实 %d"
          % (resolved, tracking, problem))
    _view()
    if problem:
        return 2
    if tracking:
        return 3
    return 0


def do_close(port, session, attempt_id, reason, instance="") -> int:
    """2.1.23 OBS-1 / DISP-1~10：本地结案。

    只作用于**本地台账**：不发上游、不 ACK、不标成功、不自动重发。
    精确定位 = WB 身份 + 实例(可选) + 端口 + 尝试标识（幂等键）全匹配；任一不符不结案。
    追加一条 `closed` 记录，不删旧账；重复结案幂等（已结案则不再追加）。
    """
    aid = (attempt_id or "").strip()
    why = (reason or "").strip()
    inst = (instance or "").strip()
    if not aid:
        print("参数错误：--close 需要 <尝试标识>（幂等键，也就是派活时的 clientMessageId）")
        return 2
    if not why:
        print("参数错误：--close 需要 --reason <原因>（结案要可审计，不能空口结案）")
        return 2

    entries = _merged_entries()
    # 精确定位：身份 + 端口 + 尝试标识（+ 实例，若指定）
    cands = []
    for e in entries:
        if e.get("wb") != session:
            continue
        if (e.get("idemKey") or "") != aid:
            continue
        if e.get("port") is not None and int(e["port"]) != int(port):
            continue
        if inst and (e.get("instanceId") or "") and (e.get("instanceId") or "") != inst:
            continue
        cands.append(e)

    if not cands:
        print("[拒绝结案] 身份=%s 端口=%d%s 找不到尝试标识=%s 的本地记录"
              % (session, port, (" 实例=%s" % inst) if inst else "", aid))
        print("  提示：结案只对本身份本端口的本地账生效；跨身份/跨端口不会误结案。")
        return 2
    if len(cands) > 1:
        print("[拒绝结案] 尝试标识=%s 命中 %d 条本地记录，无法唯一定位（需补 --instance 精确匹配）"
              % (aid, len(cands)))
        for e in cands[:5]:
            print("    instance=%s requestId=%s state=%s"
                  % (e.get("instanceId") or "-", e.get("requestId") or "-", e.get("state") or "-"))
        return 2

    ent = cands[0]
    prev_state = ent.get("state") or ""
    rid = ent.get("requestId") or ""
    # 已经结案过 → 幂等，不再追加（DISP-8）
    if prev_state == "closed":
        print("[幂等] 尝试标识=%s 早已结案，不重复写入" % aid)
        print("  原状态：%s  结案时间：%s"
              % (ent.get("prevState") or "-", ent.get("at") or "-"))
        return 0

    # 已有 requestId：结案只做标注，恢复与 ACK 仍走正常路径（DISP-4 第一路）
    unknown_marked = False
    if not rid:
        # 无 requestId：先按幂等键核对服务端；查不到 ≠ 未送达（DISP-4 第二路）
        try:
            found_rid, item, why2 = _reconcile(port, session, ent)
        except Exception as exc:  # noqa: BLE001
            print("[异常] 结案前核对服务端失败：%s" % _err_text(exc))
            print("  本次不结案（无法确认是否已送达）")
            return 2
        if found_rid:
            _persist_reconcile(session, port, ent, item)
            rid = found_rid
            print("[核对命中] 服务端已有该幂等键的请求：requestId=%s（结案只作标注）" % rid)
        else:
            # 查不到：记「结果未知、停止本地追查」到独立计数
            unknown_marked = True
            print("[结果未知] 服务端查不到该幂等键（%s）——**查不到不代表未送达**，"
                  "按「停止本地追查」记录" % (why2 or "").strip())

    _append({"at": _now(), "state": "closed", "wb": session, "port": port,
             "instanceId": ent.get("instanceId") or inst, "session": ent.get("session") or "",
             "idemKey": aid, "requestId": rid, "label": ent.get("label") or "",
             "prevState": prev_state, "reason": why,
             "closeKind": ("has_request_id" if rid else "unknown_stopped"),
             "unknownStopped": bool(unknown_marked)})
    print("已结案：尝试标识=%s 原状态=%s → closed" % (aid, prev_state or "-"))
    print("  原因：%s" % why)
    print("  requestId：%s" % (rid or "（无，已记「结果未知、停止本地追查」）"))
    if rid:
        print("  该请求仍走正常恢复与 ACK：`--check` 会列它，读到结果后再 `--ack`。")
    else:
        print("  注意：不标成功、不自动重发；若日后服务端出现同幂等键请求，仍会按服务端恢复显示。")
    _view()
    return 0


def do_ack(port, session, request_id) -> int:
    rid = (request_id or "").strip()
    if not rid:
        print("参数错误：--ack 需要 <requestId>")
        return 2
    try:
        d = _http(port, session, "/v2/notifications/%s/ack"
                  % urllib.parse.quote(rid, safe=""), payload={}, timeout=30)
    except Exception as exc:  # noqa: BLE001
        print("确认失败：%s requestId=%s" % (_err_text(exc), rid))
        return 1
    if not d.get("ok"):
        print("确认失败：%s" % json.dumps(d.get("error"), ensure_ascii=False)[:300])
        return 1
    data = d.get("data") or {}
    print("已确认：requestId=%s outcome=%s ackedAt=%s alreadyAcked=%s"
          % (data.get("requestId") or rid, data.get("outcome"),
             data.get("ackedAt"), data.get("alreadyAcked")))
    return 0


# ---------------------------------------------------------------- 参数与发送

def _opt(name, default):
    if name in sys.argv:
        i = sys.argv.index(name)
        if i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return default


def _positional():
    out, i = [], 1
    while i < len(sys.argv):
        a = sys.argv[i]
        if a in FLAGS_WITH_VALUE:
            i += 2
            continue
        if a.startswith("--"):
            i += 1
            continue
        out.append(a)
        i += 1
    return out


def _usage():
    print("用法:")
    print("  python dispatch.py <task.json> <标签> --wait [--port 7790] [--session wb-live]")
    print("  python dispatch.py --check  [--port 7790] [--session wb-live]")
    print("  python dispatch.py --resume [--port 7790] [--session wb-live]")
    print("  python dispatch.py --ack <requestId> [--port 7790] [--session wb-live]")
    print("  python dispatch.py --close <尝试标识> --reason <原因> [--instance <实例>]"
          " [--port 7790] [--session wb-live]")
    print("退出码:")
    print("  --wait   : 0 完成 / 1 失败 / 2 参数或记录问题 / 3 轮次耗尽仍 unknown")
    print("  --check  : 2 异常或无法核实 > 1 有终态待确认 > 3 仅跟踪中 > 0 全清")
    print("  --resume : 2 异常或无法核实 > 3 仍有在途 > 0 无异常无在途（补回结果后）")
    print("  --ack    : 0 成功 / 1 接口失败 / 2 参数错误")
    print("  --close  : 0 结案成功（或早已结案，幂等）/ 2 定位失败或无法确认")
    print("说明:")
    print("  · 台账与结果文件在本脚本同级的 _tools\\ 目录。")
    print("  · 默认目录不可写时，派活在**发送前**退出 2（不会留下半条账、不会发出请求）；")
    print("    此时用环境变量 DSH_DISPATCH_HOME 指一个可写目录即可，例如：")
    print("      set DSH_DISPATCH_HOME=D:\\某个可写目录")
    print("  · 任何命令都不会自动 ACK；只有显式 --ack <requestId> 才确认。")
    print("  · --close 只改本地台账（不发上游、不 ACK、不标成功、不自动重发）。")


def _send_meta_from_response(d):
    data = d.get("data") or {}
    u = data.get("sessionUsage") or {}
    if u:
        print("会话用量: stage=%s coverage=%s events=%s bytes=%s lastObservedAt=%s"
              % (u.get("warningStage"), u.get("coverage"), u.get("observedEventCount"),
                 u.get("observedPayloadBytes"), u.get("lastObservedAt")))
    for hint in data.get("hints") or []:
        print("提示: %s" % hint)


def _send_and_wait(port, session) -> int:
    pos = _positional()
    if len(pos) < 2:
        _usage()
        return 2
    if "--wait" not in sys.argv:
        print("参数错误：缺少 --wait。派活必须跟踪到终态，不允许只发不等。")
        return 2
    tf, label = pos[0], pos[1]
    try:
        with open(tf, encoding="utf-8") as fh:
            payload = json.load(fh)
    except Exception as exc:  # noqa: BLE001
        print("读任务失败:", type(exc).__name__, exc)
        return 2
    if not isinstance(payload, dict):
        print("读任务失败：任务 JSON 必须是对象")
        return 2

    idem = payload.get("clientMessageId") or ("auto-%d" % int(time.time() * 1000))
    sid = payload.get("dshSessionId") or ""
    inst = payload.get("instanceId") or ""

    # 0) 2.1.23 V3 前置：台账目录必须可写。写不进去就**在发送前**退出 2，
    #    绝不出现「上游已收、本地没账」的半条状态（零投递）。
    why_unwritable = writable_problem()
    if why_unwritable:
        print("拒绝派活（未发送）：" + why_unwritable)
        print("本次没有发出任何请求，也没有写入任何台账记录。")
        return 2

    # 1) 先登记意图（带派活身份、实例、端口、目标会话、幂等键）
    _append({"at": _now(), "state": "intent", "wb": session, "port": port,
             "instanceId": inst, "session": sid, "idemKey": idem, "label": label})
    _view()

    # 2) 发送
    try:
        d = _http(port, session, "/v2/send", payload, timeout=60)
    except Exception as exc:  # noqa: BLE001
        _append({"at": _now(), "state": "unsent", "wb": session, "port": port,
                 "instanceId": inst, "session": sid, "idemKey": idem, "label": label,
                 "reason": type(exc).__name__})
        _view()
        print("发送异常:", _err_text(exc))
        print("已记 unsent（待核实，不要盲重发）：", idem)
        return 1

    if not d.get("ok"):
        _append({"at": _now(), "state": "rejected", "wb": session, "port": port,
                 "instanceId": inst, "session": sid, "idemKey": idem, "label": label,
                 "reason": json.dumps(d.get("error"), ensure_ascii=False)[:300]})
        _view()
        print("发送失败:", json.dumps(d.get("error"), ensure_ascii=False)[:300])
        return 1

    data = d.get("data") or {}
    req = data.get("request") or {}
    rid = req.get("requestId") or ""
    inst_actual = req.get("instanceId") or inst
    sid_actual = req.get("dshSessionId") or sid
    _append({"at": _now(), "state": "sent", "wb": session, "port": port,
             "instanceId": inst_actual, "session": sid_actual, "idemKey": idem,
             "requestId": rid, "label": label})
    _view()
    print("已派:", label)
    print("requestId:", rid)
    _send_meta_from_response(d)

    # 3) 跟踪：状态分开记；unknown 不当终态；不自动 ACK
    for i in range(MAX_ROUNDS):
        try:
            d = _http(port, session,
                      "/v2/requests/%s/wait?timeoutSec=%d" % (rid, ROUND_SEC),
                      timeout=ROUND_SEC + 15)
            dd = d.get("data") or {}
            rr = dd.get("request") or {}
            oc = rr.get("outcome")
        except Exception as exc:  # noqa: BLE001
            print("等待异常（第 %d 轮）: %s" % (i + 1, _err_text(exc)))
            _append({"at": _now(), "state": "wait_error", "wb": session, "port": port,
                     "instanceId": inst_actual, "session": sid_actual, "idemKey": idem,
                     "requestId": rid, "label": label, "round": i + 1,
                     "reason": type(exc).__name__})
            time.sleep(5)
            continue
        if oc in TERMINAL:
            _write_result(rid, {"requestId": rid, "outcome": oc,
                                "failedCode": rr.get("failureCode"),
                                "upstreamError": rr.get("upstreamError"),
                                "evidence": dd.get("evidence"),
                                "coverage": dd.get("coverage"),
                                "timedOut": dd.get("timedOut")})
            _append({"at": _now(), "state": oc, "wb": session, "port": port,
                     "instanceId": inst_actual, "session": sid_actual, "idemKey": idem,
                     "requestId": rid, "label": label})
            _view()
            print("终态:", oc)
            print("结果文件已落盘；读结果或失败详情后显式执行 --ack %s" % rid)
            return 0 if oc == "completed" else 1

    _write_result(rid, {"requestId": rid, "outcome": "unknown", "rounds": MAX_ROUNDS})
    _append({"at": _now(), "state": "unknown", "wb": session, "port": port,
             "instanceId": inst_actual, "session": sid_actual, "idemKey": idem,
             "requestId": rid, "label": label})
    _view()
    print("终态: unknown（%d 轮未拿到，用 --resume 或 --check 续查）" % MAX_ROUNDS)
    return 3


def main() -> int:
    if "--help" in sys.argv or "-h" in sys.argv:
        _usage()
        return 0

    raw_port = _opt("--port", os.environ.get("DSH_PORT", "7790"))
    try:
        port = int(raw_port)
    except (TypeError, ValueError):
        print("参数错误：--port 必须是整数")
        return 2
    session = (_opt("--session", os.environ.get("DSH_SESSION", "wb-live")) or "").strip()
    if not session:
        print("参数错误：--session 不能为空")
        return 2

    if "--close" in sys.argv:
        return do_close(port, session, _opt("--close", ""), _opt("--reason", ""),
                        _opt("--instance", ""))
    if "--ack" in sys.argv:
        return do_ack(port, session, _opt("--ack", ""))
    if "--check" in sys.argv:
        return do_check(port, session)
    if "--resume" in sys.argv:
        return do_resume(port, session)
    return _send_and_wait(port, session)


if __name__ == "__main__":
    sys.exit(main())
