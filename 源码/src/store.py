# -*- coding: utf-8 -*-
# 管什么：SQLite 连接（WAL、外键、busy_timeout）、表结构与增量迁移（迁移前自动备份）、config 单行读写、dsh_instance、creation_intent。
# 不管什么：不做握手状态机、不投递、不判断上游错误、不做 HTTP。
"""持久层基座：连接、建表、迁移、配置与实例、创建意图。"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid

from . import errors, logx, paths, roles as rolesx

# 2.0.7：只新增表/索引，不改既有列语义。schema 修订号从 1 升到 2。
# 2.1.17：新增 session_usage（会话用量观测摘要），schema 4 → 5。迁移只建表，不动既有列。
# 2.1.22：新增 pending_notify（派活方待收结果），schema 5 → 6。只建新表与索引，不改既有列。
SCHEMA_VERSION = 6
DEFAULT_IDLE_TIMEOUT_MS = 10 * 60 * 1000  # 规格 §1：默认空闲 10 分钟
BACKUP_KEEP = 5

DDL = """
CREATE TABLE IF NOT EXISTS schema_meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dsh_instance (
  instance_id            TEXT PRIMARY KEY,
  profile_key            TEXT NOT NULL UNIQUE,
  last_verified_endpoint TEXT,
  created_at             INTEGER NOT NULL,
  updated_at             INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS config (
  id                     INTEGER PRIMARY KEY CHECK (id = 1),
  revision               INTEGER NOT NULL,
  default_instance_id    TEXT,
  default_workspace_id   TEXT,
  default_session_id     TEXT,
  default_idle_timeout_ms INTEGER NOT NULL,
  updated_at             INTEGER NOT NULL,
  roles_json             TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS handshake (
  lease_id                TEXT PRIMARY KEY,
  generation              INTEGER NOT NULL,
  wb_session_id           TEXT NOT NULL,
  instance_id             TEXT NOT NULL,
  dsh_session_id          TEXT NOT NULL,
  workspace_id            TEXT,
  workspace_path_snapshot TEXT,
  short_name              TEXT,
  created_at              INTEGER NOT NULL,
  last_activity_at        INTEGER NOT NULL,
  idle_timeout_ms         INTEGER NOT NULL,
  idle_since              INTEGER,
  expires_at              INTEGER NOT NULL,
  state                   TEXT NOT NULL,
  released_at             INTEGER,
  release_reason          TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_handshake_active
  ON handshake (instance_id, dsh_session_id) WHERE state = 'active';
CREATE UNIQUE INDEX IF NOT EXISTS ux_handshake_generation
  ON handshake (instance_id, dsh_session_id, generation);
CREATE INDEX IF NOT EXISTS ix_handshake_wb ON handshake (wb_session_id, state);
CREATE INDEX IF NOT EXISTS ix_handshake_expires ON handshake (state, expires_at);

CREATE TABLE IF NOT EXISTS route (
  wb_session_id        TEXT PRIMARY KEY,
  last_lease_id        TEXT,
  pending_new_intent_id TEXT,
  revision             INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS creation_intent (
  intent_id            TEXT PRIMARY KEY,
  wb_session_id        TEXT NOT NULL,
  instance_id          TEXT NOT NULL,
  workspace_id         TEXT NOT NULL,
  state                TEXT NOT NULL,
  created_session_id   TEXT,
  upstream_error       TEXT,
  created_at           INTEGER NOT NULL,
  updated_at           INTEGER NOT NULL,
  operation_id         TEXT,
  role                 TEXT,
  selection_json       TEXT,
  config_revision      INTEGER,
  reserved_session_id  TEXT,
  payload_hash         TEXT,
  result_json          TEXT
);
CREATE INDEX IF NOT EXISTS ix_intent_wb ON creation_intent (wb_session_id, state);

-- 建会话准备门禁：上游已受理但尚未完成选型/首发时，其它写入方一律 409
CREATE TABLE IF NOT EXISTS session_prep (
  instance_id     TEXT NOT NULL,
  dsh_session_id  TEXT NOT NULL,
  operation_id    TEXT,
  wb_session_id   TEXT NOT NULL,
  state           TEXT NOT NULL,
  lease_id        TEXT,
  generation      INTEGER,
  created_at      INTEGER NOT NULL,
  updated_at      INTEGER NOT NULL,
  PRIMARY KEY (instance_id, dsh_session_id)
);

CREATE TABLE IF NOT EXISTS request (
  request_id            TEXT PRIMARY KEY,
  wb_session_id         TEXT NOT NULL,
  client_message_id     TEXT NOT NULL,
  payload_hash          TEXT NOT NULL,
  lease_id              TEXT,
  generation            INTEGER,
  instance_id           TEXT NOT NULL,
  dsh_session_id        TEXT NOT NULL,
  workspace_id          TEXT,
  dsh_prompt_request_id TEXT,
  rpc_envelope_id       TEXT,
  send_state            TEXT NOT NULL,
  send_started_at       INTEGER,
  accepted_at           INTEGER,
  upstream_error        TEXT,
  created_at            INTEGER NOT NULL,
  updated_at            INTEGER NOT NULL,
  outcome               TEXT NOT NULL DEFAULT 'pending',
  failed_at             INTEGER,
  failure_code          TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_request_client
  ON request (wb_session_id, client_message_id);
CREATE UNIQUE INDEX IF NOT EXISTS ux_request_prompt
  ON request (instance_id, dsh_prompt_request_id)
  WHERE dsh_prompt_request_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_request_state ON request (send_state);
CREATE INDEX IF NOT EXISTS ix_request_wb ON request (wb_session_id, created_at, request_id);

-- 2.1.22 恢复链：一条请求一条待通知记录（request_id 唯一），归属派活身份。
-- 终态复用 request.outcome，不复制第二套状态；acked_at 只允许 NULL → 时间戳。
CREATE TABLE IF NOT EXISTS pending_notify (
  request_id        TEXT PRIMARY KEY REFERENCES request(request_id),
  wb_session_id     TEXT NOT NULL,
  created_at        INTEGER NOT NULL,
  acked_at          INTEGER,
  last_observe_at   INTEGER,
  observe_attempts  INTEGER NOT NULL DEFAULT 0,
  observe_before_seq INTEGER,
  observe_scan_done INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_pending_notify_owner
  ON pending_notify (wb_session_id, acked_at, request_id);
CREATE INDEX IF NOT EXISTS ix_pending_notify_observe
  ON pending_notify (wb_session_id, last_observe_at, created_at, request_id);

CREATE TABLE IF NOT EXISTS request_evidence (
  request_id       TEXT PRIMARY KEY,
  admission_seq    INTEGER,
  turn             INTEGER,
  turn_start_seq   INTEGER,
  turn_end_seq     INTEGER,
  reason_json      TEXT,
  association      TEXT,
  observed_at      INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS inbox_message (
  message_id             TEXT PRIMARY KEY,
  sender_key             TEXT NOT NULL,
  client_message_id      TEXT NOT NULL,
  source_instance_id     TEXT,
  source_dsh_session_id  TEXT,
  recipient_wb_session_id TEXT,
  lease_id               TEXT,
  related_request_id     TEXT,
  text                   TEXT NOT NULL,
  payload_hash           TEXT NOT NULL,
  state                  TEXT NOT NULL,
  claim_token            TEXT,
  claim_owner            TEXT,
  claim_expires_at       INTEGER,
  acked_at               INTEGER,
  created_at             INTEGER NOT NULL,
  msg_type               TEXT NOT NULL DEFAULT 'user'
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_inbox_sender
  ON inbox_message (sender_key, client_message_id);
CREATE INDEX IF NOT EXISTS ix_inbox_state ON inbox_message (state, created_at);
CREATE INDEX IF NOT EXISTS ix_inbox_recipient
  ON inbox_message (recipient_wb_session_id, state, created_at, message_id);

CREATE TABLE IF NOT EXISTS diagnostic_probe (
  probe_id   TEXT PRIMARY KEY,
  boot_id    TEXT,
  created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS control_operation (
  operation_id TEXT PRIMARY KEY,
  wb_session_id TEXT NOT NULL,
  kind          TEXT NOT NULL,
  payload_hash  TEXT NOT NULL,
  target        TEXT,
  generation    INTEGER,
  boot_id       TEXT,
  state         TEXT NOT NULL,
  result        TEXT,
  created_at    INTEGER NOT NULL,
  updated_at    INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_control_op
  ON control_operation (wb_session_id, operation_id);
CREATE UNIQUE INDEX IF NOT EXISTS ux_control_lifecycle_active
  ON control_operation (boot_id)
  WHERE kind = 'lifecycle' AND state = 'accepted';

CREATE TABLE IF NOT EXISTS request_failure_notice (
  request_id         TEXT PRIMARY KEY,
  wb_session_id      TEXT NOT NULL,
  error_code         TEXT NOT NULL,
  failed_at          INTEGER NOT NULL,
  message            TEXT NOT NULL,
  notice_message_id  TEXT,
  created_at         INTEGER NOT NULL
);

-- 2.1.17 会话用量观测摘要（评估 §5-C）：只存计数与边界，不复制消息正文，不推算 token。
CREATE TABLE IF NOT EXISTS session_usage (
  instance_id            TEXT NOT NULL,
  dsh_session_id         TEXT NOT NULL,
  observed_through_seq   INTEGER,
  observed_event_count   INTEGER NOT NULL DEFAULT 0,
  observed_payload_bytes INTEGER NOT NULL DEFAULT 0,
  observed_turn_count    INTEGER NOT NULL DEFAULT 0,
  first_event_at         INTEGER,
  last_event_at          INTEGER,
  last_observed_at       INTEGER NOT NULL,
  coverage               TEXT NOT NULL,
  measurement_version    INTEGER NOT NULL DEFAULT 1,
  warning_stage          INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (instance_id, dsh_session_id)
);
"""

# 依赖「迁移后新增列」的索引：不能在基线 DDL 里建（旧库执行 DDL 时列还不存在），
# 统一在 init_db 末尾、迁移完成之后补建（幂等，新库与迁移库一致）。
POST_DDL_INDEXES = [
    "CREATE INDEX IF NOT EXISTS request_outcome_idx "
    "ON request (wb_session_id, outcome, updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS ix_inbox_recipient_state "
    "ON inbox_message (recipient_wb_session_id, state, created_at DESC)",
]

# 1 → 2：只新增表与索引（幂等），既有列与语义一律不动。
MIGRATIONS = {
    2: """
CREATE INDEX IF NOT EXISTS ix_inbox_recipient
  ON inbox_message (recipient_wb_session_id, state, created_at, message_id);
CREATE INDEX IF NOT EXISTS ix_request_wb
  ON request (wb_session_id, created_at, request_id);
CREATE TABLE IF NOT EXISTS diagnostic_probe (
  probe_id   TEXT PRIMARY KEY,
  boot_id    TEXT,
  created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS control_operation (
  operation_id TEXT PRIMARY KEY,
  wb_session_id TEXT NOT NULL,
  kind          TEXT NOT NULL,
  payload_hash  TEXT NOT NULL,
  target        TEXT,
  generation    INTEGER,
  boot_id       TEXT,
  state         TEXT NOT NULL,
  result        TEXT,
  created_at    INTEGER NOT NULL,
  updated_at    INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_control_op
  ON control_operation (wb_session_id, operation_id);
CREATE UNIQUE INDEX IF NOT EXISTS ux_control_lifecycle_active
  ON control_operation (boot_id)
  WHERE kind = 'lifecycle' AND state = 'accepted';
""",
    # 2 → 3：会话角色配置（只加列/加表）
    3: """
ALTER TABLE config ADD COLUMN roles_json TEXT NOT NULL DEFAULT '{}';
ALTER TABLE creation_intent ADD COLUMN operation_id TEXT;
ALTER TABLE creation_intent ADD COLUMN role TEXT;
ALTER TABLE creation_intent ADD COLUMN selection_json TEXT;
ALTER TABLE creation_intent ADD COLUMN config_revision INTEGER;
ALTER TABLE creation_intent ADD COLUMN reserved_session_id TEXT;
ALTER TABLE creation_intent ADD COLUMN payload_hash TEXT;
ALTER TABLE creation_intent ADD COLUMN result_json TEXT;
CREATE TABLE IF NOT EXISTS session_prep (
  instance_id     TEXT NOT NULL,
  dsh_session_id  TEXT NOT NULL,
  operation_id    TEXT,
  wb_session_id   TEXT NOT NULL,
  state           TEXT NOT NULL,
  lease_id        TEXT,
  generation      INTEGER,
  created_at      INTEGER NOT NULL,
  updated_at      INTEGER NOT NULL,
  PRIMARY KEY (instance_id, dsh_session_id)
);
""",
    # 3 → 4（2.0.9）：只增列、增表、增索引，不重写既有列语义。
    # 加列语句由 _migrate_4() 按「列不存在才加」执行（可重入，避免部分迁移过的库报 duplicate column）。
    4: """
CREATE TABLE IF NOT EXISTS request_failure_notice (
  request_id         TEXT PRIMARY KEY,
  wb_session_id      TEXT NOT NULL,
  error_code         TEXT NOT NULL,
  failed_at          INTEGER NOT NULL,
  message            TEXT NOT NULL,
  notice_message_id  TEXT,
  created_at         INTEGER NOT NULL
);
""",
    # 4 → 5（2.1.17）：会话用量观测摘要。只建新表，幂等；不碰既有表列，无回填需要。
    5: """
CREATE TABLE IF NOT EXISTS session_usage (
  instance_id            TEXT NOT NULL,
  dsh_session_id         TEXT NOT NULL,
  observed_through_seq   INTEGER,
  observed_event_count   INTEGER NOT NULL DEFAULT 0,
  observed_payload_bytes INTEGER NOT NULL DEFAULT 0,
  observed_turn_count    INTEGER NOT NULL DEFAULT 0,
  first_event_at         INTEGER,
  last_event_at          INTEGER,
  last_observed_at       INTEGER NOT NULL,
  coverage               TEXT NOT NULL,
  measurement_version    INTEGER NOT NULL DEFAULT 1,
  warning_stage          INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (instance_id, dsh_session_id)
);
""",
    # 5 → 6（2.1.22）：恢复链待通知表。既有终态不批量弹出；旧 pending 纳入追踪。
    6: """
CREATE TABLE IF NOT EXISTS pending_notify (
  request_id        TEXT PRIMARY KEY REFERENCES request(request_id),
  wb_session_id     TEXT NOT NULL,
  created_at        INTEGER NOT NULL,
  acked_at          INTEGER,
  last_observe_at   INTEGER,
  observe_attempts  INTEGER NOT NULL DEFAULT 0,
  observe_before_seq INTEGER,
  observe_scan_done INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_pending_notify_owner
  ON pending_notify (wb_session_id, acked_at, request_id);
CREATE INDEX IF NOT EXISTS ix_pending_notify_observe
  ON pending_notify (wb_session_id, last_observe_at, created_at, request_id);
INSERT OR IGNORE INTO pending_notify(request_id, wb_session_id, created_at)
SELECT request_id, wb_session_id, created_at
FROM request
WHERE outcome = 'pending';
""",
}

# 3 → 4 需要新增的列：(表, 列, 定义)。已存在就跳过，所以重复执行安全。
ADD_COLUMNS_4 = [
    ("request", "outcome", "TEXT NOT NULL DEFAULT 'pending'"),
    ("request", "failed_at", "INTEGER"),
    ("request", "failure_code", "TEXT"),
    ("inbox_message", "msg_type", "TEXT NOT NULL DEFAULT 'user'"),
]


def _table_columns(conn: sqlite3.Connection, table: str) -> set:
    try:
        rows = conn.execute("PRAGMA table_info(%s)" % table).fetchall()
    except sqlite3.Error:
        return set()
    out = set()
    for row in rows:
        try:
            out.add(row[1])
        except (IndexError, TypeError):
            out.add(row["name"])
    return out


def _add_missing_columns(conn: sqlite3.Connection) -> None:
    """按需加列：列已存在就跳过（迁移可重入，兼容部分迁移过的库）。"""
    for table, column, ddl in ADD_COLUMNS_4:
        if column in _table_columns(conn, table):
            continue
        conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, column, ddl))

# 3 → 4 的历史回填（在迁移事务里紧跟建列执行）。用 SQL 表达，避免 Python 回调进不了事务。
BACKFILL_4 = [
    # 已失败/未知的一律 failed
    "UPDATE request SET outcome='failed' WHERE send_state IN ('failed','unknown')",
    # 证据里 reason.kind=completed 的 accepted 才是 completed
    ("UPDATE request SET outcome='completed' WHERE send_state='accepted' AND request_id IN ("
     " SELECT request_id FROM request_evidence WHERE reason_json LIKE '%\"kind\": \"completed\"%'"
     "    OR reason_json LIKE '%\"kind\":\"completed\"%')"),
    "UPDATE request SET outcome='pending' WHERE outcome IS NULL OR outcome NOT IN "
    "('pending','completed','failed')",
    # 失败记录补齐 failed_at / failure_code（能补就补，补不到留 NULL）
    "UPDATE request SET failed_at=updated_at WHERE outcome='failed' AND failed_at IS NULL",
    "UPDATE request SET failure_code=upstream_error WHERE outcome='failed' "
    "AND failure_code IS NULL AND upstream_error IS NOT NULL AND length(upstream_error)<=64",
]


def now_ms() -> int:
    return int(time.time() * 1000)


def new_id(prefix: str) -> str:
    return "%s-%s" % (prefix, uuid.uuid4().hex[:18])


def payload_hash(text: str) -> str:
    import hashlib
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def connect(path: str | None = None) -> sqlite3.Connection:
    """打开一个连接（每线程一个，WAL）。数据库文件不可写时抛 STORE_UNAVAILABLE。"""
    db = path or paths.db_path()
    try:
        os.makedirs(os.path.dirname(db), exist_ok=True)
        conn = sqlite3.connect(db, timeout=8, isolation_level=None,
                               check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=8000")
        conn.execute("PRAGMA synchronous=NORMAL")
    except sqlite3.Error as e:
        raise errors.AppError(503, errors.STORE_UNAVAILABLE,
                              "本地数据库不可用：%s" % e, {"path": db})
    return conn


# ---------- 迁移备份 ----------

def backups_dir(db_path: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(db_path)), "backups")


def backup_db(conn: sqlite3.Connection, db_path: str, from_ver: int, to_ver: int) -> str:
    """迁移前备份：命名 watchdog-schema-<from>-to-<to>-<UTC毫秒>-<后缀>.db，
    先写 .tmp 并 integrity_check，通过后原子改名；保留最近 BACKUP_KEEP 份。
    任何一步失败都抛 503，阻止迁移与启动（规格 Q12）。"""
    bdir = backups_dir(db_path)
    try:
        os.makedirs(bdir, exist_ok=True)
    except OSError as e:
        raise errors.AppError(503, errors.STORE_UNAVAILABLE,
                              "迁移备份目录不可写，已阻止启动：%s" % e,
                              {"dir": bdir})
    stamp = now_ms()
    final = os.path.join(bdir, "watchdog-schema-%d-to-%d-%d-%s.db"
                         % (from_ver, to_ver, stamp, uuid.uuid4().hex[:6]))
    tmp = final + ".tmp"
    try:
        dst = sqlite3.connect(tmp)
        try:
            conn.backup(dst)
            row = dst.execute("PRAGMA integrity_check").fetchone()
            ok = bool(row) and str(row[0]).lower() == "ok"
        finally:
            dst.close()
        if not ok:
            raise RuntimeError("备份文件 integrity_check 未通过")
        os.replace(tmp, final)
    except Exception as e:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise errors.AppError(503, errors.STORE_UNAVAILABLE,
                              "迁移前备份失败，已阻止启动：%s" % e,
                              {"dir": bdir, "target": final})
    _prune_backups(bdir)
    logx.log("db.backup", "迁移前已备份数据库", path=final, fromVersion=from_ver,
             toVersion=to_ver)
    return final


def _prune_backups(bdir: str) -> None:
    try:
        names = [n for n in os.listdir(bdir)
                 if n.startswith("watchdog-schema-") and n.endswith(".db")]
    except OSError:
        return
    items = []
    for n in names:
        p = os.path.join(bdir, n)
        try:
            if os.path.islink(p) or not os.path.isfile(p):
                continue
            items.append((os.path.getmtime(p), p))
        except OSError:
            continue
    items.sort(reverse=True)
    for _, p in items[BACKUP_KEEP:]:
        try:
            os.remove(p)
        except OSError:
            pass


def schema_version(conn: sqlite3.Connection) -> int | None:
    row = conn.execute("SELECT value FROM schema_meta WHERE key='version'").fetchone()
    if row is None:
        return None
    try:
        return int(row["value"])
    except (TypeError, ValueError):
        return None


def _run_script(conn: sqlite3.Connection, sql: str) -> None:
    """executescript 会隐式提交，事务里必须逐条执行。"""
    for stmt in sql.split(";"):
        stmt = stmt.strip()
        if stmt:
            conn.execute(stmt)


def init_db(conn: sqlite3.Connection, db_path: str | None = None) -> None:
    """建表 + 增量迁移。迁移前必须备份成功，否则拒绝启动。

    2.1.22：先读旧版本并在任何 DDL/结构变更前备份（备份保留原始旧库结构）；
    新建库没有 schema_meta，直接建表并写当前版本。
    """
    try:
        have = schema_version(conn)
    except sqlite3.Error:
        have = None
    if have is not None and have > SCHEMA_VERSION:
        raise errors.AppError(503, errors.STORE_UNAVAILABLE,
                              "数据库版本比程序新：%s > %s" % (have, SCHEMA_VERSION))
    if have is not None and have < SCHEMA_VERSION:
        path = db_path or paths.db_path()
        backup_db(conn, path, have, SCHEMA_VERSION)
    conn.executescript(DDL)
    # 2.1.22 返工：未发布期间 schema 6 夹具可能缺少长历史推进列；按需补齐，幂等。
    existing_pn_cols = _table_columns(conn, "pending_notify")
    for col, ddl in (("observe_before_seq", "INTEGER"),
                     ("observe_scan_done", "INTEGER NOT NULL DEFAULT 0")):
        if col not in existing_pn_cols:
            conn.execute("ALTER TABLE pending_notify ADD COLUMN %s %s" % (col, ddl))
    if have is None:
        conn.execute("INSERT INTO schema_meta(key,value) VALUES('version',?)",
                     (str(SCHEMA_VERSION),))
    elif have < SCHEMA_VERSION:
        try:
            with _Tx(conn, threading.RLock(), threading.local()):
                for ver in range(have + 1, SCHEMA_VERSION + 1):
                    if ver == 4:
                        # 先补列（可重入），再建表建索引，再回填——全在同一个事务里
                        _add_missing_columns(conn)
                    sql = MIGRATIONS.get(ver)
                    if sql:
                        _run_script(conn, sql)
                    if ver == 4:
                        for stmt in BACKFILL_4:
                            conn.execute(stmt)
                conn.execute("UPDATE schema_meta SET value=? WHERE key='version'",
                             (str(SCHEMA_VERSION),))
        except sqlite3.Error as e:
            raise errors.AppError(503, errors.STORE_UNAVAILABLE,
                                  "数据库迁移失败（已保留备份，进程退出不开放 HTTP）：%s" % e,
                                  {"fromVersion": have, "toVersion": SCHEMA_VERSION})
        # 迁移后自证：结构真的到位、版本号真的写了
        if schema_version(conn) != SCHEMA_VERSION:
            raise errors.AppError(503, errors.STORE_UNAVAILABLE,
                                  "数据库迁移后版本号未写入，已阻止启动",
                                  {"expected": SCHEMA_VERSION})
        logx.log("db.migrate", "数据库已迁移", fromVersion=have,
                 toVersion=SCHEMA_VERSION)
    # 迁移（或首次建库）完成后，补建依赖新列的索引；幂等
    for stmt in POST_DDL_INDEXES:
        try:
            conn.execute(stmt)
        except sqlite3.Error as e:
            raise errors.AppError(503, errors.STORE_UNAVAILABLE,
                                  "索引创建失败，已阻止启动：%s" % e,
                                  {"index": stmt.split("EXISTS")[-1].split("ON")[0].strip()})

    row = conn.execute("SELECT id FROM config WHERE id=1").fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO config(id,revision,default_instance_id,default_workspace_id,"
            "default_session_id,default_idle_timeout_ms,updated_at) VALUES(1,1,NULL,NULL,NULL,?,?)",
            (DEFAULT_IDLE_TIMEOUT_MS, now_ms()))


class _LockedCursor:
    """游标代理：execute 之后 fetch/迭代也持有连接锁，避免跨线程交错。"""

    def __init__(self, cursor, lock):
        self._cursor = cursor
        self._lock = lock

    def fetchone(self):
        with self._lock:
            return self._cursor.fetchone()

    def fetchall(self):
        with self._lock:
            return self._cursor.fetchall()

    def fetchmany(self, size=None):
        with self._lock:
            if size is None:
                return self._cursor.fetchmany()
            return self._cursor.fetchmany(size)

    def __iter__(self):
        return self

    def __next__(self):
        with self._lock:
            return next(self._cursor)

    def close(self):
        with self._lock:
            return self._cursor.close()

    def __getattr__(self, name):
        return getattr(self._cursor, name)


class _LockedConnection:
    """同一 sqlite 连接的线程安全代理（2.1.22 B3）。

    所有 execute/commit/rollback/executescript 以及游标 fetch 都使用同一把 RLock。
    _Tx 在整个显式事务期间持有这把锁，因此其他线程无法在事务中间执行语句或 commit。
    """

    def __init__(self, conn: sqlite3.Connection, lock: threading.RLock):
        self._conn = conn
        self._lock = lock

    def execute(self, sql, parameters=()):
        with self._lock:
            cur = self._conn.execute(sql, parameters)
            return _LockedCursor(cur, self._lock)

    def executemany(self, sql, seq_of_parameters):
        with self._lock:
            cur = self._conn.executemany(sql, seq_of_parameters)
            return _LockedCursor(cur, self._lock)

    def executescript(self, sql_script):
        with self._lock:
            return self._conn.executescript(sql_script)

    def commit(self):
        with self._lock:
            return self._conn.commit()

    def rollback(self):
        with self._lock:
            return self._conn.rollback()

    def close(self):
        with self._lock:
            return self._conn.close()

    def backup(self, target, *args, **kwargs):
        with self._lock:
            return self._conn.backup(target, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._conn, name)


class _Tx:
    """显式事务：与连接代理共用同一把可重入锁，支持同线程嵌套。"""

    def __init__(self, conn: sqlite3.Connection, lock: threading.RLock, state: threading.local):
        self.conn = conn
        self._lock = lock
        self._state = state

    def __enter__(self):
        self._lock.acquire()
        depth = getattr(self._state, "depth", 0)
        try:
            if depth == 0:
                self.conn.execute("BEGIN IMMEDIATE")
            self._state.depth = depth + 1
        except Exception:
            if depth == 0:
                self._lock.release()
            raise
        return self.conn

    def __exit__(self, et, ev, tb):
        try:
            depth = getattr(self._state, "depth", 1) - 1
            self._state.depth = depth
            if depth == 0:
                self.conn.execute("COMMIT" if et is None else "ROLLBACK")
        finally:
            self._lock.release()
        return False


class Store:
    """一次请求一个 Store；所有表操作都在这里，事务用 store.tx()。"""

    def __init__(self, conn: sqlite3.Connection | None = None, path: str | None = None):
        self.path = path or paths.db_path()
        self._raw_conn = conn or connect(self.path)
        self._own = conn is None
        self._lock = threading.RLock()
        self._tx_state = threading.local()
        init_db(self._raw_conn, self.path)
        self.conn = _LockedConnection(self._raw_conn, self._lock)

    def close(self) -> None:
        if self._own:
            try:
                self.conn.close()
            except sqlite3.Error:
                pass

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def tx(self):
        return _Tx(self._raw_conn, self._lock, self._tx_state)

    # ---------- config ----------

    def config(self) -> dict:
        row = self.conn.execute("SELECT * FROM config WHERE id=1").fetchone()
        idle = row["default_idle_timeout_ms"] or DEFAULT_IDLE_TIMEOUT_MS
        try:
            roles = json.loads(row["roles_json"] or "{}")
        except (ValueError, TypeError, KeyError):
            roles = {}
        if not isinstance(roles, dict):
            roles = {}
        return {"revision": row["revision"],
                "defaultInstanceId": row["default_instance_id"],
                "defaultWorkspaceId": row["default_workspace_id"],
                "defaultSessionId": row["default_session_id"],
                "idleTimeoutMinutes": int(round(idle / 60000)),
                "idleTimeoutMs": idle,
                "roles": roles}

    def config_update(self, expected_revision: int, changes: dict) -> dict:
        """乐观锁更新：revision 不匹配抛 CONFIG_CONFLICT。"""
        cols = {"defaultInstanceId": "default_instance_id",
                "defaultWorkspaceId": "default_workspace_id",
                "defaultSessionId": "default_session_id"}
        sets, args = [], []
        for key, col in cols.items():
            if key in changes:
                sets.append("%s=?" % col)
                args.append(changes[key])
        if "roles" in changes:
            sets.append("roles_json=?")
            args.append(json.dumps(changes["roles"] or {}, ensure_ascii=False, sort_keys=True))
        if "idleTimeoutMinutes" in changes:
            mins = int(changes["idleTimeoutMinutes"])
            if mins <= 0 or mins > 1440:
                raise errors.invalid("idleTimeoutMinutes 必须在 1..1440")
            sets.append("default_idle_timeout_ms=?")
            args.append(mins * 60000)
        if not sets:
            raise errors.invalid("没有可更新的字段")
        with self.tx() as c:
            row = c.execute("SELECT revision FROM config WHERE id=1").fetchone()
            if row is None:
                raise errors.AppError(503, errors.STORE_UNAVAILABLE, "config 行缺失")
            if int(row["revision"]) != int(expected_revision):
                raise errors.AppError(409, errors.CONFIG_CONFLICT,
                                      "配置已被其它请求修改",
                                      {"currentRevision": int(row["revision"])})
            sets.append("revision=revision+1")
            sets.append("updated_at=?")
            args.append(now_ms())
            c.execute("UPDATE config SET %s WHERE id=1" % ", ".join(sets), args)
        return self.config()

    # ---------- dsh_instance ----------

    def instance_upsert(self, profile_key: str, endpoint: str | None,
                        instance_id: str | None = None) -> dict:
        iid = instance_id or new_id("inst")
        ts = now_ms()
        with self.tx() as c:
            row = c.execute("SELECT * FROM dsh_instance WHERE profile_key=?",
                            (profile_key,)).fetchone()
            if row is None:
                c.execute("INSERT INTO dsh_instance(instance_id,profile_key,"
                          "last_verified_endpoint,created_at,updated_at) VALUES(?,?,?,?,?)",
                          (iid, profile_key, endpoint, ts, ts))
            else:
                iid = row["instance_id"]
                c.execute("UPDATE dsh_instance SET last_verified_endpoint=?,updated_at=? "
                          "WHERE instance_id=?", (endpoint, ts, iid))
        return self.instance_get(iid)

    def instance_get(self, instance_id: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM dsh_instance WHERE instance_id=?",
                                (instance_id,)).fetchone()
        return dict(row) if row else None

    def instance_first(self) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM dsh_instance ORDER BY updated_at DESC LIMIT 1").fetchone()
        return dict(row) if row else None

    def instance_all(self) -> list:
        rows = self.conn.execute(
            "SELECT * FROM dsh_instance ORDER BY updated_at DESC").fetchall()
        return [dict(r) for r in rows]

    # ---------- creation_intent ----------

    def intent_create(self, wb_session_id: str, instance_id: str, workspace_id: str,
                      operation_id: str | None = None, role: str | None = None,
                      selection: dict | None = None, config_revision: int | None = None,
                      reserved_session_id: str | None = None,
                      payload_hash: str | None = None) -> dict:
        iid = new_id("intent")
        ts = now_ms()
        self.conn.execute(
            "INSERT INTO creation_intent(intent_id,wb_session_id,instance_id,workspace_id,"
            "state,created_session_id,upstream_error,created_at,updated_at,"
            "operation_id,role,selection_json,config_revision,reserved_session_id,"
            "payload_hash) VALUES(?,?,?,?,'pending',NULL,NULL,?,?,?,?,?,?,?,?)",
            (iid, wb_session_id, instance_id, workspace_id, ts, ts, operation_id, role,
             json.dumps(selection, ensure_ascii=False, sort_keys=True) if selection else None,
             config_revision, reserved_session_id, payload_hash))
        return self.intent_get(iid)

    def intent_by_operation(self, wb_session_id: str, operation_id: str) -> dict | None:
        """同一 WB 会话里的 operationId 幂等键（2.0.8 建会话）。"""
        if not operation_id:
            return None
        row = self.conn.execute(
            "SELECT * FROM creation_intent WHERE wb_session_id=? AND operation_id=? "
            "ORDER BY created_at DESC LIMIT 1", (wb_session_id, operation_id)).fetchone()
        return dict(row) if row else None

    def intent_set_result(self, intent_id: str, result: dict) -> dict:
        self.conn.execute(
            "UPDATE creation_intent SET result_json=?,updated_at=? WHERE intent_id=?",
            (json.dumps(result, ensure_ascii=False, sort_keys=True), now_ms(), intent_id))
        return self.intent_get(intent_id) or {}

    def intent_begin_frozen(self, wb_session_id: str, instance_id: str, workspace_id: str,
                            operation_id: str, payload_hash: str,
                            role: str | None = None,
                            selection: dict | None = None) -> tuple:
        """一个事务里读 config（revision + roles）冻结快照，然后落创建意图。

        返回 (intent_row, created, frozen)；created=False 表示同 operationId 已有意图，
        由调用方比对 payload_hash（异载荷 409 IDEMPOTENCY_CONFLICT）。
        frozen = {"revision": int, "roles": {…}}，是这次决策用的角色快照。
        """
        with self.tx():
            row = self.conn.execute("SELECT revision, roles_json FROM config WHERE id=1").fetchone()
            revision = int(row["revision"]) if row else 1
            try:
                roles = json.loads((row["roles_json"] if row else "") or "{}")
            except (ValueError, TypeError):
                roles = {}
            if not isinstance(roles, dict):
                roles = {}
            existing = self.intent_by_operation(wb_session_id, operation_id)
            if existing:
                return existing, False, {"revision": revision, "roles": roles}
            # 角色 → 选型的解析发生在冻结事务内：之后任何 PATCH 都不影响这次建会话
            chosen = selection
            if role:
                chosen = rolesx.selection_of(roles, role)
                if not chosen:
                    raise errors.conflict(errors.ROLE_UNCONFIGURED,
                                          "角色 %s 还没有配置供应商与模型" % role,
                                          role=role, roles=list(rolesx.ROLE_KEYS),
                                          nextAction="configure_role")
            intent = self.intent_create(wb_session_id, instance_id, workspace_id,
                                        operation_id=operation_id, role=role,
                                        selection=chosen, config_revision=revision,
                                        payload_hash=payload_hash)
            return intent, True, {"revision": revision, "roles": roles,
                                  "selection": chosen}

    def intent_get(self, intent_id: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM creation_intent WHERE intent_id=?",
                                (intent_id,)).fetchone()
        return dict(row) if row else None

    def intent_update(self, intent_id: str, state: str, created_session_id: str | None = None,
                      upstream_error: str | None = None) -> dict:
        self.conn.execute(
            "UPDATE creation_intent SET state=?,created_session_id=COALESCE(?,created_session_id),"
            "upstream_error=?,updated_at=? WHERE intent_id=?",
            (state, created_session_id, upstream_error, now_ms(), intent_id))
        return self.intent_get(intent_id) or {}

    # ---------- session_prep（建会话准备门禁） ----------

    def prep_begin(self, instance_id: str, dsh_session_id: str, wb_session_id: str,
                   state: str, operation_id: str | None = None) -> dict:
        ts = now_ms()
        self.conn.execute(
            "INSERT INTO session_prep(instance_id,dsh_session_id,operation_id,wb_session_id,"
            "state,lease_id,generation,created_at,updated_at) "
            "VALUES(?,?,?,?,?,NULL,NULL,?,?) "
            "ON CONFLICT(instance_id,dsh_session_id) DO UPDATE SET "
            "operation_id=excluded.operation_id, wb_session_id=excluded.wb_session_id, "
            "state=excluded.state, updated_at=excluded.updated_at",
            (instance_id, dsh_session_id, operation_id, wb_session_id, state, ts, ts))
        return self.prep_get(instance_id, dsh_session_id) or {}

    def prep_get(self, instance_id: str, dsh_session_id: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM session_prep WHERE instance_id=? AND dsh_session_id=?",
            (instance_id, dsh_session_id)).fetchone()
        return dict(row) if row else None

    def prep_set_state(self, instance_id: str, dsh_session_id: str, state: str,
                       lease_id: str | None = None, generation: int | None = None) -> dict:
        self.conn.execute(
            "UPDATE session_prep SET state=?,lease_id=COALESCE(?,lease_id),"
            "generation=COALESCE(?,generation),updated_at=? "
            "WHERE instance_id=? AND dsh_session_id=?",
            (state, lease_id, generation, now_ms(), instance_id, dsh_session_id))
        return self.prep_get(instance_id, dsh_session_id) or {}

    def prep_delete(self, instance_id: str, dsh_session_id: str) -> None:
        self.conn.execute(
            "DELETE FROM session_prep WHERE instance_id=? AND dsh_session_id=?",
            (instance_id, dsh_session_id))

    def prep_all(self) -> list:
        rows = self.conn.execute("SELECT * FROM session_prep ORDER BY created_at").fetchall()
        return [dict(r) for r in rows]

    # ---------- session_usage（2.1.17 会话用量观测摘要） ----------

    def usage_get(self, instance_id: str, dsh_session_id: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM session_usage WHERE instance_id=? AND dsh_session_id=?",
            (instance_id, dsh_session_id)).fetchone()
        return dict(row) if row else None

    def usage_all(self) -> list:
        rows = self.conn.execute(
            "SELECT * FROM session_usage ORDER BY last_observed_at DESC").fetchall()
        return [dict(r) for r in rows]

    def usage_upsert(self, instance_id: str, dsh_session_id: str, fields: dict) -> dict:
        """写入/更新用量摘要行。只按评估 §5-C 的最小字段集更新，正文永不入表。"""
        ts = now_ms()
        self.conn.execute(
            "INSERT INTO session_usage(instance_id,dsh_session_id,observed_through_seq,"
            "observed_event_count,observed_payload_bytes,observed_turn_count,"
            "first_event_at,last_event_at,last_observed_at,coverage,"
            "measurement_version,warning_stage) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(instance_id,dsh_session_id) DO UPDATE SET "
            "observed_through_seq=excluded.observed_through_seq,"
            "observed_event_count=excluded.observed_event_count,"
            "observed_payload_bytes=excluded.observed_payload_bytes,"
            "observed_turn_count=excluded.observed_turn_count,"
            "first_event_at=COALESCE(session_usage.first_event_at,excluded.first_event_at),"
            "last_event_at=excluded.last_event_at,"
            "last_observed_at=excluded.last_observed_at,"
            "coverage=excluded.coverage,"
            "measurement_version=excluded.measurement_version,"
            "warning_stage=excluded.warning_stage",
            (instance_id, dsh_session_id,
             fields.get("observed_through_seq"),
             int(fields.get("observed_event_count") or 0),
             int(fields.get("observed_payload_bytes") or 0),
             int(fields.get("observed_turn_count") or 0),
             fields.get("first_event_at"), fields.get("last_event_at"),
             int(fields.get("last_observed_at") or ts),
             str(fields.get("coverage") or "partial"),
             int(fields.get("measurement_version") or 1),
             int(fields.get("warning_stage") or 0)))
        return self.usage_get(instance_id, dsh_session_id) or {}

    def usage_set_warning_stage(self, instance_id: str, dsh_session_id: str,
                                stage: int) -> dict | None:
        """只推进 warning_stage（每阶段只提醒一次的持久化标记）。"""
        self.conn.execute(
            "UPDATE session_usage SET warning_stage=?,last_observed_at=? "
            "WHERE instance_id=? AND dsh_session_id=?",
            (int(stage), now_ms(), instance_id, dsh_session_id))
        return self.usage_get(instance_id, dsh_session_id)
