# -*- coding: utf-8 -*-
"""登录链路单测：用本地假 DSH 复现 303 + Set-Cookie，验证 login() 不跟随重定向。

真 token 链接只能人工粘（见 ..\..\文档\手工验收-连接.md），但 303 这个坑必须自动验。
"""
from __future__ import annotations

import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from src import errors  # noqa: E402
from src.dsh_gateway import DshGateway  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  PASS " if cond else "  FAIL ") + name + (("  " + str(extra)) if extra else ""))


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # noqa: D401
        pass

    def do_GET(self):  # noqa: N802
        if "token=good" in self.path:
            self.send_response(303)
            self.send_header("Set-Cookie", "dsh-auth-abc123=xyz; Path=/; HttpOnly")
            self.send_header("Location", "/")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif "token=plain" in self.path:
            self.send_response(200)
            self.send_header("Set-Cookie", "other=1; Path=/")
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self.send_response(401)
            self.send_header("Content-Length", "0")
            self.end_headers()


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_port
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % port
    try:
        gw = DshGateway(base, cookie="")
        cookie = gw.login("%s/?token=good" % base)
        check("303 重定向里取到 dsh-auth cookie", cookie.startswith("dsh-auth-") and "xyz" in cookie, cookie)
        check("base_url 被链接里的端口纠正", gw.base_url == base, gw.base_url)

        gw2 = DshGateway(base, cookie="")
        try:
            gw2.login("%s/?token=plain" % base)
            check("没有 dsh-auth-* 时报可读错误", False)
        except errors.AppError as e:
            check("没有 dsh-auth-* 时报可读错误",
                  e.code == errors.DSH_AUTH_REQUIRED and "dsh-auth" in e.message, e.message)

        gw3 = DshGateway(base, cookie="")
        try:
            gw3.login("%s/?token=bad" % base)
            check("401 → DSH_AUTH_REQUIRED", False)
        except errors.AppError as e:
            check("401 → DSH_AUTH_REQUIRED", e.code == errors.DSH_AUTH_REQUIRED, e.code)

        gw4 = DshGateway(base, cookie="")
        try:
            gw4.login("")
            check("空链接 → INVALID_REQUEST", False)
        except errors.AppError as e:
            check("空链接 → INVALID_REQUEST", e.code == errors.INVALID_REQUEST, e.code)
    finally:
        srv.shutdown()
        srv.server_close()
    print("\n== 登录单测：PASS %d / FAIL %d ==" % (len(PASS), len(FAIL)))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    raise SystemExit(main())
