# -*- coding: utf-8 -*-
# 管什么：结构化白名单日志（一天一文件、首行 log.header、级别、字段白名单）、14 天清理、按游标读日志。
# 不管什么：不决定日志内容是否该记（调用方负责）、不做 HTTP、不写数据库。
"""日志：JSON 行 + 字段白名单 + 按本地日历分文件 + 游标读取。

硬规则（规格 Q6）：
- 只写白名单字段；正文、标题、token、Cookie、Authorization、原始 path+query、
  异常自由文本一律不进日志（由白名单天然拦掉）。
- 每个完成的 HTTP 调用一行 http.access，4xx=WARN、5xx=ERROR、其余 INFO。
"""

from __future__ import annotations

import base64
import json
import os
import re
import threading
import time
from datetime import date, datetime, timedelta, timezone

from . import errors, paths

KEEP_DAYS = 14
MAX_ITEMS = 500
MAX_BYTES = 256 * 1024
_LEVELS = ("INFO", "WARN", "ERROR")
_RANK = {"INFO": 0, "WARN": 1, "ERROR": 2}
_FILE_RE = re.compile(r"^watchdog-(\d{4}-\d{2}-\d{2})\.log$")

# 字段白名单：不在这里的键一律丢弃。
ALLOWED = frozenset((
    "version", "bootId", "requestId", "method", "route", "status", "errorCode",
    "durationMs", "sent", "schemaVersion", "day", "createdAt", "pid", "port",
    "dbPath", "dataDir", "logDir", "upstreamMethod", "upstreamMs",
    "upstreamErrorKind", "target", "operationId", "action", "checkName",
    "checkStatus", "runId", "instanceId", "dshSessionId", "leaseId",
    "generation", "seq", "path", "fromVersion", "toVersion", "state", "code",
    "skippedLegacy", "count", "host", "transport", "reason", "endpoint",
    "candidateCount", "triedCount", "outcome", "title", "backupPath",
))

_CTX = {"version": "0.0.0", "bootId": "", "schemaVersion": 0, "pid": 0}
_LOCK = threading.RLock()
_last_cleanup_day = None


def configure(version=None, boot_id=None, schema_version=None, pid=None) -> None:
    """启动时设置一次；之后每条记录都带这些值。"""
    with _LOCK:
        if version is not None:
            _CTX["version"] = str(version)
        if boot_id is not None:
            _CTX["bootId"] = str(boot_id)
        if schema_version is not None:
            _CTX["schemaVersion"] = int(schema_version)
        if pid is not None:
            _CTX["pid"] = int(pid)


def context() -> dict:
    with _LOCK:
        return dict(_CTX)


def _now_iso() -> str:
    now = datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (now.microsecond // 1000)


def today_local() -> str:
    return date.today().isoformat()


def log_path(day=None) -> str:
    return os.path.join(paths.logs_dir(), "watchdog-%s.log" % (day or today_local()))


def _clean_field(key, value):
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return round(value, 3)
    if value is None:
        return None
    text = str(value)
    text = text.replace("\r", " ").replace("\n", " ").strip()
    if len(text) > 200:
        text = text[:200]
    return text


def _record(event, level, fields):
    rec = {"at": _now_iso(), "level": level, "event": str(event),
           "version": _CTX["version"], "bootId": _CTX["bootId"]}
    for key, value in fields.items():
        if key not in ALLOWED or value is None:
            continue
        rec[key] = _clean_field(key, value)
    return rec


def _write_line(path, rec) -> bool:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        new_file = not os.path.exists(path) or os.path.getsize(path) == 0
        with open(path, "a", encoding="utf-8", newline="\n") as fh:
            if new_file:
                header = _record("log.header", "INFO",
                                 {"schemaVersion": _CTX["schemaVersion"],
                                  "day": os.path.basename(path)[9:19],
                                  "createdAt": int(time.time() * 1000),
                                  "pid": _CTX["pid"]})
                fh.write(json.dumps(header, ensure_ascii=False) + "\n")
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return True
    except OSError:
        return False  # 写失败降级，绝不拖死调用


def log(event, message="", level="INFO", **fields) -> None:
    """写一行结构化日志；message 只在白名单里没有对应键时被忽略（规格禁止自由文本）。"""
    lvl = str(level).upper()
    if lvl not in _RANK:
        lvl = "INFO"
    rec = _record(event, lvl, fields)
    path = log_path()
    global _last_cleanup_day
    with _LOCK:
        _write_line(path, rec)
        day = today_local()
        if _last_cleanup_day != day:
            _last_cleanup_day = day
            cleanup()


def access(request_id, method, route, status, duration_ms,
           error_code=None, sent=True) -> None:
    """每个完成的 HTTP 调用一行；4xx=WARN，5xx=ERROR。"""
    try:
        code = int(status)
    except (TypeError, ValueError):
        code = 500
    level = "INFO"
    if code >= 500:
        level = "ERROR"
    elif code >= 400:
        level = "WARN"
    log("http.access", level=level, requestId=request_id, method=str(method).upper(),
        route=route or "UNKNOWN_ROUTE", status=code, errorCode=error_code,
        durationMs=int(duration_ms), sent=bool(sent))


def cleanup(days=KEEP_DAYS) -> int:
    """删掉早于「今天 - (days-1)」的日志文件；只删严格命名且在日志目录的普通文件。"""
    folder = paths.logs_dir()
    cutoff = date.today() - timedelta(days=days - 1)
    removed = 0
    try:
        names = os.listdir(folder)
    except OSError:
        return 0
    for name in names:
        m = _FILE_RE.match(name)
        if not m:
            continue
        try:
            day = date.fromisoformat(m.group(1))
        except ValueError:
            continue
        if day >= cutoff:
            continue
        full = os.path.join(folder, name)
        try:
            if os.path.islink(full) or not os.path.isfile(full):
                continue
            os.remove(full)
            removed += 1
        except OSError:
            continue
    if removed:
        log("log.rotate", "已清理过期日志文件", count=removed)
    return removed


# ---------- 读取 ----------

def _day_files():
    """[(day, path)] 新的在前。"""
    folder = paths.logs_dir()
    out = []
    try:
        names = os.listdir(folder)
    except OSError:
        return out
    for name in names:
        m = _FILE_RE.match(name)
        if not m:
            continue
        full = os.path.join(folder, name)
        try:
            if os.path.islink(full) or not os.path.isfile(full):
                continue
        except OSError:
            continue
        out.append((m.group(1), full))
    out.sort(reverse=True)
    return out


def _fingerprint(event, level, since):
    raw = "%s|%s|%s" % (event or "", level or "", since or "")
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii")[:24]


def _encode_cursor(day, offset, event, level, since):
    payload = {"d": day, "o": int(offset), "f": _fingerprint(event, level, since)}
    return base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":")).encode("utf-8")).decode("ascii")


def _decode_cursor(cursor, event, level, since):
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8")
        payload = json.loads(raw)
        day = str(payload["d"])
        offset = int(payload["o"])
        fp = str(payload["f"])
    except Exception:
        raise errors.invalid("日志游标无效", field="cursor")
    if fp != _fingerprint(event, level, since):
        raise errors.invalid("日志游标与当前过滤条件不匹配", field="cursor")
    return day, offset


def _lines_with_offsets(path):
    """[(start_offset, line_bytes)] 文件顺序。"""
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        return []
    out = []
    pos = 0
    for chunk in data.split(b"\n"):
        if chunk:
            out.append((pos, chunk))
        pos += len(chunk) + 1
    return out


def read(tail=100, event=None, level=None, since=None, cursor=None) -> dict:
    """最新优先；先过滤再取 tail；每响应 <=500 条且 <=256KiB，按整记录截断。"""
    if event is not None and not str(event).strip():
        raise errors.invalid("event 不能为空", field="event")
    min_rank = None
    if level is not None:
        lvl = str(level).upper()
        if lvl not in _RANK:
            raise errors.invalid("level 只能是 INFO/WARN/ERROR", field="level")
        min_rank = _RANK[lvl]
    since_key = None
    if since is not None:
        if isinstance(since, (int, float)):
            dt = datetime.fromtimestamp(float(since) / 1000.0, timezone.utc)
            since_key = dt.strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (dt.microsecond // 1000)
        else:
            since_key = str(since)

    try:
        tail_n = int(tail)
    except (TypeError, ValueError):
        raise errors.invalid("tail 必须是整数", field="tail")
    if tail_n < 1 or tail_n > MAX_ITEMS:
        raise errors.invalid("tail 必须在 1..500", field="tail")

    days = _day_files()
    if cursor:
        start_day, start_off = _decode_cursor(cursor, event, level, since)
        idx = next((i for i, (d, _p) in enumerate(days) if d == start_day), None)
        if idx is None:
            raise errors.AppError(410, "LOG_CURSOR_EXPIRED",
                                  "游标指向的日志文件已被清理",
                                  {"day": start_day})
        days = days[idx:]
    else:
        start_day, start_off = None, None

    items, used, skipped_legacy = [], 0, 0
    next_cursor = None
    truncated = False
    read_files = 0
    for day, path in days:
        lines = _lines_with_offsets(path)
        if start_day is not None and day == start_day:
            limit = start_off
        else:
            limit = None
        read_files += 1
        stop_file = False
        for start, raw in reversed(lines):
            if limit is not None and start >= limit:
                continue
            try:
                rec = json.loads(raw.decode("utf-8"))
                if not isinstance(rec, dict):
                    raise ValueError("not dict")
            except Exception:
                skipped_legacy += 1
                continue
            if rec.get("event") == "log.header":
                continue
            if event is not None and rec.get("event") != str(event):
                continue
            if min_rank is not None and _RANK.get(str(rec.get("level", "INFO")).upper(), 0) < min_rank:
                continue
            if since_key is not None and str(rec.get("at", "")) < since_key:
                continue
            size = len(raw) + 1
            if len(items) >= tail_n or used + size > MAX_BYTES:
                truncated = True
                next_cursor = _encode_cursor(day, start, event, level, since)
                stop_file = True
                break
            items.append(_item(rec))
            used += size
        if stop_file:
            break

    cov = {"days": [d for d, _p in days], "filesRead": read_files,
           "skippedLegacy": skipped_legacy}
    return {"items": items, "nextCursor": next_cursor, "truncated": truncated,
            "coverage": cov}


_ITEM_KEYS = ("at", "level", "event", "version", "bootId", "requestId", "method",
              "route", "status", "errorCode", "durationMs")


def _item(rec: dict) -> dict:
    out = {}
    for key in _ITEM_KEYS:
        if key in rec:
            out[key] = rec[key]
    return out
