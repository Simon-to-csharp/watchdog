# -*- coding: utf-8 -*-
# 管什么：/v2/connection 只接受合法 DSH 地址（A–G 验收，V2.0.6 连接入参校验）。
# 不管什么：不打包、不改版本号、不碰正在运行的实例；只在本进程内起一个临时 API 服务。
"""V2.0.6 连接入参校验验收：A–G 逐条真跑，打印实际请求与响应。

用法（工作目录 = 看门狗2.0\\源码）：
    PYTHONIOENCODING=utf-8 python tests/conn_validation.py

不依赖 UI、不弹窗：用 src.server.start(port=7831) 起临时实例，测完 server_close。
注意：server.start() 只 bind 不 serve，必须自己起 serve_forever 线程，否则请求会卡在 listen backlog（首次踩过）。
端口写死 7831：pick_port(None) 会按 PORT_CANDIDATES 从 7789 起挑，7789 是 1.0 中转端口，不能抢。
数据目录 = ..\\临时\\connval_data（只塞一份现网有效 auth.json 用于 F/G1；另有一份空目录）。
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = os.path.join(os.path.dirname(ROOT), "临时")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "libs"))

DATA = os.path.join(TMP, "connval_data")
if os.path.isdir(DATA):
    shutil.rmtree(DATA, ignore_errors=True)
os.makedirs(DATA, exist_ok=True)
os.environ["DSH_WATCHDOG_DATA"] = DATA

from src import errors, server, store as st  # noqa: E402
from src.dsh_gateway import DshGateway, classify_net_error, parse_access_url  # noqa: E402

PASS, FAIL = [], []
BODY_SEEN = []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  PASS " if cond else "  FAIL ") + name + (("  " + str(extra)) if extra else ""))


def find_auth_json():
    """现网有效 cookie：优先 %LOCALAPPDATA%\\DSHWatchdog\\auth.json。"""
    cands = []
    la = os.environ.get("LOCALAPPDATA")
    if la:
        cands.append(os.path.join(la, "DSHWatchdog", "auth.json"))
    cands.append(os.path.join(ROOT, "..", "运行", "auth.json"))
    for p in cands:
        if os.path.isfile(p):
            return p
    return None


def call(method, path, body=None, timeout=90):
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(BASE + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read()
    text = raw.decode("utf-8", "replace")
    BODY_SEEN.append(text)
    try:
        payload = json.loads(text)
    except ValueError:
        payload = {"raw": text}
    return status, payload, text


def err_of(p):
    """错误信封 {"ok":false,"error":{...}} 里的 error。"""
    e = p.get("error") if isinstance(p, dict) else None
    return e if isinstance(e, dict) else {}


def data_of(p):
    """成功信封 {"ok":true,"data":...} 里的 data。"""
    d = p.get("data") if isinstance(p, dict) else None
    return d if isinstance(d, dict) else {}


def conn_body(url):
    return {"browserAccessUrl": url}


def bad_case(tag, url, expect_note=""):
    """非法地址：必须 400 INVALID_REQUEST，且不回显查询串/异常原文。"""
    st_, p, text = call("POST", "/v2/connection", conn_body(url))
    e = err_of(p)
    code = (e.get("code") or "")
    msg = (e.get("message") or "")
    check("%s %r → 400 INVALID_REQUEST" % (tag, url),
          st_ == 400 and code == errors.INVALID_REQUEST,
          "实际 %s %s | %s" % (st_, code, msg))
    leaked = [w for w in ("URLError", "Errno", "Traceback", "getaddrinfo", "urlopen", "SECRET", "ValueError", "Exception")
              if w in msg]
    check("%s 响应 message 不含异常原文" % tag, not leaked, "命中 %r" % (leaked,))
    q = url.split("?", 1)[1] if "?" in url else ""
    if q:
        check("%s 响应不回显查询串" % tag, q not in msg and q not in text, "")
    return msg


class MockHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):      # 静音
        pass

    def do_GET(self):
        if self.path.startswith("/deny"):
            self.send_response(401)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"dsh web authentication required")
            return
        payload = "v1.eyJhdXRob3JpdHkiOiJodHRwOi8vMTI3LjAuMC4xIiwiaXNzdWVkQXQiOjF9.sig"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Set-Cookie", "dsh-auth-mock=%s; Path=/; HttpOnly" % payload)
        self.end_headers()
        self.wfile.write(b"ok")


BASE = ""


def main() -> int:
    global BASE
    db = os.path.join(DATA, "watchdog.db")
    srv = server.start(port=7831, db_path=db)
    threading.Thread(target=srv.serve_forever, name="http", daemon=True).start()
    BASE = "http://127.0.0.1:%d" % srv.port
    print("临时实例：%s  数据目录 %s" % (BASE, DATA))
    try:
        p = find_auth_json()
        if p:
            shutil.copyfile(p, os.path.join(DATA, "auth.json"))
            print("已拷入现网 auth.json：%s" % p)
        else:
            print("!! 没找到现网 auth.json，F/G1 会退化为「无凭据」口径")

        st0, p_st0, _ = call("GET", "/status")
        status0 = data_of(p_st0)
        print("失败前 /status：hasCredential=%r dsh.state=%r" %
              (status0.get("hasCredential"), (status0.get("dsh") or {}).get("state")))
        check("前置：/status 可用", st0 == 200)

        print("\n== A–D 非法地址：一律 400 INVALID_REQUEST ==")
        bad_case("A", "not-a-url")
        bad_case("B", "ftp://127.0.0.1:10119")
        bad_case("C", "http://127.0.0.1:abc")
        bad_case("D", "   ")
        bad_case("D2", "")
        bad_case("D3", "http://")
        bad_case("D4", "http://127.0.0.1:70000/")
        bad_case("D5", "http://a b/")
        bad_case("D6", "http://127.0.0.1:10119/?token=SE CRET")
        bad_case("D7", "127.0.0.1:0")

        print("\n== E 合法地址但网络不通：503 DSH_OFFLINE + 固定话术 ==")
        st1, p1, t1 = call("POST", "/v2/connection", conn_body("http://127.0.0.1:9/?token=SECRET"))
        e1 = err_of(p1)
        m1 = e1.get("message") or ""
        det1 = e1.get("details") or {}
        check("E 端口 9 → 503 DSH_OFFLINE", st1 == 503 and e1.get("code") == errors.DSH_OFFLINE,
              "实际 %s %s | %s" % (st1, e1.get("code"), m1))
        check("E details.network = refused", det1.get("network") == "refused", json.dumps(det1, ensure_ascii=False))
        leak1 = [w for w in ("URLError", "Errno", "getaddrinfo", "urlopen", "SECRET", "11001", "WinError") if w in m1 or w in t1]
        check("E message/响应体不含异常原文与 SECRET", not leak1, "命中 %r" % (leak1,))
        check("E message 是中文固定话术", ("连不上 DSH" in m1) and m1.count("：") <= 2, m1)

        st2, p2, t2 = call("POST", "/v2/connection", conn_body("http://no-such-host-v206.invalid:9/?token=SECRET"))
        e2 = err_of(p2)
        check("E2 不存在主机 → 503 DSH_OFFLINE", st2 == 503 and e2.get("code") == errors.DSH_OFFLINE,
              "实际 %s %s | %s" % (st2, e2.get("code"), e2.get("message")))
        check("E2 details.network = dns", (e2.get("details") or {}).get("network") == "dns",
              json.dumps(e2.get("details") or {}, ensure_ascii=False))
        check("E2 不泄露 SECRET/异常原文", not [w for w in ("URLError", "Errno", "SECRET") if w in t2])

        print("\n== E3 异常分类单元（classify_net_error） ==")
        cases = [("gaierror", socket.gaierror(11001, "x"), "dns"),
                 ("ConnectionRefusedError", ConnectionRefusedError(10061, "x"), "refused"),
                 ("socket.timeout", socket.timeout("timed out"), "timeout"),
                 ("OSError 其他", OSError(22, "weird"), "other")]
        for name, exc, want in cases:
            got = classify_net_error(exc)
            check("E3 %s → %s" % (name, want), got == want, "实际 %s" % got)
        urlerr = urllib.error.URLError(ConnectionRefusedError(10061, "x"))
        check("E3 URLError(ConnectionRefused) → refused", classify_net_error(urlerr) == "refused",
              "实际 %s" % classify_net_error(urlerr))

        print("\n== F 失败之后凭据与状态不变 ==")
        st3, p_st1, _ = call("GET", "/status")
        status1 = data_of(p_st1)
        check("F hasCredential 不变", st3 == 200 and status1.get("hasCredential") == status0.get("hasCredential"),
              "%r → %r" % (status0.get("hasCredential"), status1.get("hasCredential")))
        check("F dsh.state 不变",
              (status1.get("dsh") or {}).get("state") == (status0.get("dsh") or {}).get("state"),
              "%r → %r" % ((status0.get("dsh") or {}).get("state"), (status1.get("dsh") or {}).get("state")))
        auth_file = os.path.join(DATA, "auth.json")
        check("F auth.json 仍在且 cookie 未被清空",
              os.path.isfile(auth_file) and bool((json.load(open(auth_file, encoding="utf-8")) or {}).get("cookie")),
              auth_file)

        print("\n== G1 真 DSH 回归（现网 cookie + 2.0.6 代码） ==")
        st4, p4, _ = call("GET", "/v2/sessions" + (("?instanceId=" + str(status1.get("instanceId"))) if status1.get("instanceId") else ""), timeout=60)
        items = data_of(p4).get("items")
        check("G1 GET /v2/sessions → 200 且能读到会话", st4 == 200 and isinstance(items, list) and len(items) > 0,
              "实际 %s items=%s" % (st4, len(items) if isinstance(items, list) else p4))
        check("G1 /status dsh.state = connected", (status1.get("dsh") or {}).get("state") == "connected",
              (status1.get("dsh") or {}).get("state"))

        print("\n== G2 login() 正常路径（mock 上游发 Set-Cookie） ==")
        mock = ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
        threading.Thread(target=mock.serve_forever, daemon=True).start()
        mport = mock.server_address[1]
        try:
            gw = DshGateway("http://127.0.0.1:%d" % 10119)
            cookie = gw.login("http://127.0.0.1:%d/?token=MOCKTOKEN" % mport)
            check("G2 login() 取回 dsh-auth-* cookie", cookie.startswith("dsh-auth-mock="), cookie[:32] + "…")
            check("G2 base_url 改到本次地址", gw.base_url == "http://127.0.0.1:%d" % mport, gw.base_url)
            gw2 = DshGateway("http://127.0.0.1:10119")
            try:
                gw2.login("http://127.0.0.1:%d/deny?token=MOCK" % mport)
                check("G2 401 → DSH_AUTH_REQUIRED", False, "没有抛错")
            except errors.AppError as e:
                check("G2 401 → DSH_AUTH_REQUIRED", e.http == 503 and e.code == errors.DSH_AUTH_REQUIRED,
                      "%s %s %s" % (e.http, e.code, e.message))
                check("G2 失败时 base_url 未改", gw2.base_url == "http://127.0.0.1:10119", gw2.base_url)
        finally:
            mock.shutdown()
            mock.server_close()

        print("\n== H 端口/主机解析不炸（parse_access_url 正常路径） ==")
        u, b = parse_access_url("127.0.0.1:10119/?token=x")
        check("H 缺 scheme 补 http://", u == "http://127.0.0.1:10119/?token=x" and b == "http://127.0.0.1:10119", u + " | " + b)
        u, b = parse_access_url("https://127.0.0.1:10119")
        check("H https 保留", b == "https://127.0.0.1:10119", b)
    finally:
        try:
            srv.shutdown()
        except Exception:  # noqa: BLE001
            pass
        try:
            srv.server_close()
        except Exception:  # noqa: BLE001
            pass

    print("\n== 结果：PASS %d / FAIL %d ==" % (len(PASS), len(FAIL)))
    if FAIL:
        print("失败项：" + "；".join(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    code = 1
    try:
        code = main()
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        code = 1
    sys.exit(code)
