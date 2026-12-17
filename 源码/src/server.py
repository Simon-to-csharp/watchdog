# -*- coding: utf-8 -*-
# 管什么：HTTP 服务器与请求分发（回环/Host/Origin 校验、路由模板、http.access 日志、runtime.json、端口挑选、bootId）。
# 不管什么：不做业务逻辑（handlers/service 负责）、不写日志内容决策、不做 UI。
"""v2 API 服务器。"""

from __future__ import annotations

import io
import json
import os
import socket
import sys
import threading
import time
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import boot, errors, handlers, logx, owner as owner_key, paths, requests as reqs, routes, store as st

SERVER_NAME = "DSHWatchdog"
API_VERSION = "2"
PROTOCOL_VERSION = "2"
# 7789 属于 1.0 中转端口，2.0 一律不占用（m01874 硬约束）。
PORT_CANDIDATES = list(range(7790, 7800))
SWEEP_INTERVAL_SEC = 30
MAX_BODY_BYTES = 1024 * 1024
APP_VERSION_FALLBACK = "0.0.0"


def _version_from_file():
    """源码/打包运行取 VERSION.txt（V2.0.7 -> 2.0.7）；取不到回 APP_VERSION_FALLBACK。"""
    try:
        p = os.path.join(paths.exe_dir(), "VERSION.txt")
        with io.open(p, "r", encoding="utf-8") as f:
            v = f.read().strip()
        v = v.lstrip("Vv").strip()
        return v or APP_VERSION_FALLBACK
    except Exception:
        return APP_VERSION_FALLBACK
LOOPBACK = {"127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost", "[::1]"}

STARTED = {"bootId": "", "startedAt": 0, "port": 0, "version": "", "pid": 0}


def _port_free(port: int) -> bool:
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        probe.close()


def _read_runtime() -> dict:
    try:
        with open(paths.runtime_json_path(), "r", encoding="utf-8") as fh:
            return json.load(fh) or {}
    except (OSError, ValueError):
        return {}


def write_runtime(port: int, db_path: str, boot_id: str = "", version: str = "") -> None:
    payload = {"apiVersion": API_VERSION, "protocolVersion": PROTOCOL_VERSION,
               "port": int(port), "pid": os.getpid(), "startedAt": st.now_ms(),
               "db": db_path, "bootId": boot_id or STARTED.get("bootId", ""),
               "version": version or STARTED.get("version", "")}
    target = paths.runtime_json_path()
    os.makedirs(os.path.dirname(target), exist_ok=True)
    tmp = target + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False)
    os.replace(tmp, target)


def pick_port(preferred: int | None = None) -> int:
    if preferred:
        if not _port_free(int(preferred)):
            raise errors.AppError(409, errors.CONFIG_CONFLICT,
                                  "指定端口已被占用", {"port": int(preferred)})
        return int(preferred)
    runtime = _read_runtime()
    old = runtime.get("port")
    if isinstance(old, int) and old != 7789 and _port_free(old):
        return old
    for port in PORT_CANDIDATES:
        if _port_free(port):
            return port
    raise errors.AppError(409, errors.CONFIG_CONFLICT, "没有可用端口",
                          {"candidates": PORT_CANDIDATES})


class _Handler(BaseHTTPRequestHandler):
    server_version = "%s/%s" % (SERVER_NAME, API_VERSION)
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 静默：日志由 http.access 负责
        return

    # ---------- 基础工具 ----------

    def _client_ok(self) -> bool:
        addr = self.client_address[0] if self.client_address else ""
        return addr in LOOPBACK

    def _origin_ok(self) -> bool:
        host = (self.headers.get("Host") or "").strip()
        if host:
            hostname = host.rsplit(":", 1)[0] if ":" in host and not host.endswith("]") else host
            if hostname.strip("[]") not in {h.strip("[]") for h in LOOPBACK}:
                return False
        origin = (self.headers.get("Origin") or "").strip()
        if origin and origin != "null":
            parsed = urlparse(origin)
            if (parsed.hostname or "") not in {h.strip("[]") for h in LOOPBACK}:
                return False
        return True

    def _send_json(self, status: int, payload: dict) -> bool:
        try:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Watchdog-Protocol", PROTOCOL_VERSION)
            self.end_headers()
            self.wfile.write(body)
            return True
        except (BrokenPipeError, ConnectionResetError, OSError):
            return False

    def _send_json_raw(self, status: int, payload: dict) -> bool:
        """给 /openapi.json 用：不带信封。"""
        return self._send_json(status, payload)

    def _body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > MAX_BODY_BYTES:
            raise errors.AppError(413, "PAYLOAD_TOO_LARGE", "请求体过大",
                                  {"limitBytes": MAX_BODY_BYTES})
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype and ctype != "application/json":
            raise errors.invalid("变更接口只接受 application/json", field="Content-Type")
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise errors.invalid("请求体不是合法 JSON")
        if not isinstance(data, dict):
            raise errors.invalid("请求体必须是 JSON 对象")
        return data

    def _wb_session(self):
        value = (self.headers.get("X-Wb-Session-Id") or "").strip()
        return value or None

    def _update_expected(self) -> str:
        """2.1.24：只给更新下载/安装两路用的清单一致性头（原始串，解析在 handler）。"""
        return (self.headers.get("X-Update-Expected") or "").strip()

    # ---------- 参数白名单（2.0.9：禁止静默忽略未知参数） ----------

    @staticmethod
    def _unknown_keys(given, allowed) -> list:
        return sorted(k for k in given if k not in allowed)

    # ---------- 分发 ----------

    def _handle(self, method: str) -> None:
        started = time.time()
        request_id = st.new_id("rd")
        route = "UNKNOWN_ROUTE"
        status = 500
        error_code = None
        payload = None
        duration = 0
        ctx = None

        if not self._client_ok():
            status = 403
            payload = errors.AppError(403, errors.ACCESS_DENIED, "只接受本机回环访问").to_body(request_id)
            duration = int((time.time() - started) * 1000)
            logx.access(request_id, method, route, status, duration, "ACCESS_DENIED", True)
            self._send_json(status, payload)
            return
        if not self._origin_ok():
            status = 403
            payload = errors.AppError(403, errors.ACCESS_DENIED, "Host/Origin 不是本机回环").to_body(request_id)
            duration = int((time.time() - started) * 1000)
            logx.access(request_id, method, route, status, duration, "ACCESS_DENIED", True)
            self._send_json(status, payload)
            return

        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)

        try:
            if path in handlers.LEGACY_PATHS:
                route = "legacy"
                # 2.0.10 / §2.3 + §2.4：details 同时给 replacement（无映射则 null）与 docs
                raise errors.AppError(410, errors.LEGACY_ENDPOINT_RETIRED,
                                      "接口已退役，请改用 /v2 接口",
                                      {"path": path,
                                       "replacement": handlers.REPLACEMENTS.get(path),
                                       "docs": routes.CONTRACT_URL})
            spec, params, allowed_methods = routes.match_any_method(path, method)
            if spec is None:
                raise errors.AppError(404, errors.ROUTE_NOT_FOUND,
                                      "没有这个接口：%s" % path,
                                      {"method": method, "path": path,
                                       "nextAction": "see_openapi"})
            if spec["m"] != method:
                route = spec["t"]
                raise errors.AppError(405, errors.METHOD_NOT_ALLOWED,
                                      "%s 只支持 %s" % (path, "/".join(allowed_methods)),
                                      {"method": method, "path": path,
                                       "allowedMethods": allowed_methods})
            handler = handlers.resolve(spec["h"])
            if handler is None:                    # 声明了但没接线
                raise errors.AppError(503, errors.CONTRACT_UNAVAILABLE,
                                      "接口已在路由表声明但处理器缺失",
                                      {"route": spec["t"], "handler": spec["h"]})
            route = spec["t"]
            ctx = {"store": self.server.store,
                   "request_id": request_id,
                   "wb_session_id": self._wb_session(),
                   "owner_header": (self.headers.get("X-Watchdog-Owner") or "").strip(),
                   # 2.1.24：只在请求上下文里提取这个头，业务侧自行决定用不用；
                   # 其余路由完全看不到它（不需要它，也不该被它影响）。
                   "update_expected": self._update_expected(),
                   "port": self.server.port,
                   "db_path": self.server.db_path,
                   "version": self.server.version,
                   "boot_id": boot.boot_id(),
                   "spec": spec,
                   "server": self.server}
            auth = (spec.get("auth") or "none").lower()
            if auth in ("session", "owner") and not ctx["wb_session_id"]:
                raise errors.AppError(401, errors.CLIENT_AUTH_REQUIRED,
                                      "缺少调用方身份：请求头 X-Wb-Session-Id")
            if auth == "owner":
                owner_key.require(ctx["owner_header"])
            extra_q = self._unknown_keys(query.keys(), routes.query_names(spec))
            if extra_q:
                raise errors.AppError(400, errors.UNKNOWN_PARAMETER,
                                      "未知查询参数：%s" % ", ".join(extra_q),
                                      {"field": extra_q[0], "unknown": extra_q,
                                       "allowed": sorted(routes.query_names(spec))})
            body = self._body()
            if body:
                extra_b = self._unknown_keys(body.keys(), routes.body_names(spec))
                if extra_b:
                    raise errors.AppError(400, errors.UNKNOWN_PARAMETER,
                                          "未知请求字段：%s" % ", ".join(extra_b),
                                          {"field": extra_b[0], "unknown": extra_b,
                                           "allowed": sorted(routes.body_names(spec))})
            result = handler(ctx, params, query, body)
            if isinstance(result, tuple):
                status, data = result[0], result[1]
                raw = len(result) > 2 and result[2]
            else:
                status, data, raw = 200, result, False
            if raw:
                payload = data
            else:
                # 2.0.10 / §2.1：顶层 traceId 是 HTTP 调用追踪值，与顶层 requestId 同值；
                # requestId 保留为兼容别名。data.requestId 仍是投递资源 ID（req-...），三者语义不同。
                payload = {"ok": True, "data": data, "requestId": request_id,
                           "traceId": request_id}
        except errors.AppError as e:
            status = e.http
            error_code = e.code
            payload = e.to_body(request_id)
        except Exception as e:  # noqa: BLE001 兜底，绝不泄露自由文本
            status = 500
            error_code = "INTERNAL_ERROR"
            payload = errors.AppError(500, "INTERNAL_ERROR", "内部错误，已记录日志").to_body(request_id)
            logx.log("http.error", level="ERROR", requestId=request_id, method=method,
                     route=route, code="INTERNAL_ERROR",
                     reason=_stack_where(e))

        duration = int((time.time() - started) * 1000)
        sent = self._send_json(status, payload)
        logx.access(request_id, method, route, status, duration, error_code, sent)
        # 生命周期控制：回执已送出，才通知主循环退出/重启
        hook = ctx.get("_after") if isinstance(ctx, dict) else None
        if callable(hook):
            try:
                hook()
            except Exception:  # noqa: BLE001
                logx.log("lifecycle.hook.error", level="ERROR", requestId=request_id)

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_PATCH(self):
        self._handle("PATCH")

    def do_DELETE(self):
        self._handle("DELETE")

    def do_PUT(self):
        self._handle("PUT")

    def do_HEAD(self):
        self._handle("HEAD")

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Allow", "GET, POST, PATCH, DELETE, OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()


def _stack_where(exc: Exception) -> str:
    """异常栈只保留本程序模块名与行号（不写异常自由文本）。"""
    out = []
    for frame in traceback.extract_tb(exc.__traceback__)[-6:]:
        filename = os.path.basename(frame.filename or "")
        if not filename.endswith(".py"):
            continue
        out.append("%s:%s" % (filename, frame.lineno))
    head = "%s:%s" % (type(exc).__name__, "/".join(out[-3:]) if out else "?")
    return head


class ApiServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, addr, store_obj, port, db_path, version="0.0.0"):
        super().__init__(addr, _Handler)
        self.store = store_obj
        self.port = port
        self.db_path = db_path
        self.version = version or STARTED.get("version") or "0.0.0"
        self._stop_event = threading.Event()
        self._exit = {"requested": False, "restart": False}

    # ---------- 生命周期 ----------

    def exit_requested(self) -> bool:
        return bool(self._exit["requested"])

    def exit_restart(self) -> bool:
        return bool(self._exit["restart"])

    def request_exit(self, restart: bool = False) -> None:
        self._exit["restart"] = bool(restart)
        self._exit["requested"] = True
        self._stop_event.set()

    def serve_forever(self, *args, **kwargs):
        try:
            super().serve_forever(*args, **kwargs)
        except KeyboardInterrupt:
            pass


def _sweeper(store_obj, stop_event):
    while not stop_event.wait(SWEEP_INTERVAL_SEC):
        try:
            from . import leases
            leases.expire_due(store_obj)
        except Exception:  # noqa: BLE001
            logx.log("sweep.error", level="WARN", reason="expire_due")


def start(port=None, db_path=None, version="0.0.0"):
    paths.ensure_data_dirs()
    db = db_path or paths.db_path()
    from . import boot as bootx
    boot = bootx.current()
    boot_id = boot["bootId"]
    STARTED.update({"bootId": boot_id, "startedAt": boot["startedAt"],
                    "port": 0, "version": version, "pid": os.getpid()})
    # 先配日志上下文，迁移日志才能带上 version/bootId
    logx.configure(version=version, boot_id=boot_id,
                   schema_version=st.SCHEMA_VERSION, pid=os.getpid())
    conn = st.connect(db)
    st.init_db(conn, db)
    store_obj = st.Store(conn, db)
    reqs.recover_on_startup(store_obj)
    from . import owner as ownerx
    ownerx.ensure(paths.data_dir())
    logx.log("process.start", "进程启动", version=version, port=port,
             dataDir=paths.data_dir(), logDir=paths.logs_dir(), dbPath=db)
    chosen = pick_port(port)
    # 2.0.9 / 规格 §3.6：启动日志里的 port 必须是实际监听端口（不是请求的端口）
    logx.log("app.start", "看门狗已启动", version=version, port=chosen,
             bindHost="127.0.0.1", dataDir=paths.data_dir(), pid=os.getpid())
    # 2.0.10 / §2.4：启动完成后单独写一条「契约入口在哪」，供排错时一眼看到
    logx.log("app.start", "API contract: GET /openapi.json",
             docsUrl=routes.CONTRACT_URL, port=chosen)
    srv = ApiServer(("127.0.0.1", chosen), store_obj, chosen, db, version)
    STARTED["port"] = chosen
    srv._stop_event = threading.Event()
    write_runtime(chosen, db, boot_id=boot_id, version=version)
    threading.Thread(target=_sweeper, args=(store_obj, srv._stop_event),
                     name="sweeper", daemon=True).start()
    # 生命周期：收到 shutdown/restart 请求后，先让回执出网，再优雅收尾
    def _exit_watch():
        srv._stop_event.wait()
        logx.log("process.exit.requested", restart=bool(srv.exit_restart()))
        try:
            srv.shutdown()
        except Exception:  # noqa: BLE001
            pass

    threading.Thread(target=_exit_watch, name="exit-watch", daemon=True).start()
    logx.log("api.listen", "接口已开始监听", port=chosen, dataDir=paths.data_dir())
    return srv


def print_banner(srv) -> None:
    sys.stderr.write("DSH 看门狗 v%s API: http://127.0.0.1:%d/v2/state\n"
                     % (STARTED.get("version") or "", srv.port))


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(prog="DSH看门狗")
    parser.add_argument("--port", "-p", type=int, default=None)
    parser.add_argument("--db", default=None)
    args = parser.parse_args(argv)
    srv = start(args.port, args.db, version=_version_from_file())
    print_banner(srv)
    srv.serve_forever()
    if srv.exit_requested():
        if srv.exit_restart():
            restart = boot.restart_self()
            logx.log("process.restart", ok=bool(restart))
        sys.stderr.write("DSH 看门狗已退出（%s）\n"
                         % ("restart" if srv.exit_restart() else "shutdown"))
    return 0


if __name__ == "__main__":
    main()
