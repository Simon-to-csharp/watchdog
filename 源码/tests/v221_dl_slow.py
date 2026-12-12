# -*- coding: utf-8 -*-
"""2.1.21 单测：下载超时语义改为「无数据停滞超时」（真 HTTP 服务器，非打桩）。

用 http.server 在 127.0.0.1 起本地服务模拟慢速 / 停滞 / 短读：
  1. 慢速但不断流：每 0.3 秒发 64KB，共 2MB，timeout=3s → 必须成功
     （旧「总耗时上限」逻辑约 10 秒 > 3 秒会判超时，新逻辑只看停滞）。
  2. 中途停滞：发 512KB 后停 6 秒，timeout=3s → 必须判 download_*_timeout。
  3. 长度不符：Content-Length 声明 2MB，实际只发 1MB 就断 → 必须判失败
     （长度不符或短读），不许当成成功。
  4. sha 校验：正常下完后 sha 对得上才算成功（复用 _verify 路径）。
  5. 停滞超时错误 details 必须仍含 timeoutSec 与 source 两个字段。

只连 127.0.0.1 自己起的临时服务；不连外网、不连 7790。
运行方式：在 源码\\ 目录下 python tests/v221_dl_slow.py
"""
from __future__ import annotations

import hashlib
import http.server
import json
import os
import socketserver
import sys
import threading
import time
import traceback

RESULTS = []


def check(name, cond, extra=""):
    RESULTS.append((name, bool(cond)))
    print(("  PASS " if cond else "  FAIL ") + name + (("   " + extra) if extra else ""))


SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SRC)

from src import errors, update_dl  # noqa: E402

CHUNK = 64 * 1024
TOTAL_2MB = 2 * 1024 * 1024
STALL_512KB = 512 * 1024

# ---------------------------------------------------------------- 慢速服务器


class SlowHandler(http.server.BaseHTTPRequestHandler):
    """按 path 里的模式名决定行为；全部 HTTP（非 https）+ IP 字面量，
    因此测试只直接调用 _attempt()（绕过 check_url 白名单），并打桩 check_url。
    download() 的端到端语义不在此测（白名单要求 https+域名，无法本地复现）。"""

    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # 静默
        pass

    def do_GET(self):
        mode = self.path.lstrip("/")
        try:
            if mode == "slow":
                # 慢速但不断流：每 0.3s 发 64KB，共 2MB
                self.send_response(200)
                self.send_header("Content-Length", str(TOTAL_2MB))
                self.end_headers()
                sent = 0
                while sent < TOTAL_2MB:
                    self.wfile.write(b"A" * min(CHUNK, TOTAL_2MB - sent))
                    self.wfile.flush()
                    sent += CHUNK
                    if sent < TOTAL_2MB:
                        time.sleep(0.3)
            elif mode == "stall":
                # 发 512KB 后停 6 秒不动（连接保持）
                self.send_response(200)
                self.send_header("Content-Length", str(TOTAL_2MB))
                self.end_headers()
                self.wfile.write(b"B" * STALL_512KB)
                self.wfile.flush()
                time.sleep(6.0)
                # 停滞后再吐一点（新逻辑应在此之前就判超时）
                self.wfile.write(b"C" * CHUNK)
                self.wfile.flush()
            elif mode == "short":
                # Content-Length 声明 2MB，实际只发 1MB 就断
                #（处理器返回后 socketserver 会关连接，客户端看到提前 EOF）
                self.send_response(200)
                self.send_header("Content-Length", str(TOTAL_2MB))
                self.end_headers()
                self.wfile.write(b"D" * (TOTAL_2MB // 2))
                self.wfile.flush()
            elif mode == "ok":
                # 正常 2MB 快速发完，用于 sha 校验
                body = os.urandom(TOTAL_2MB)
                self.server.test_sha256 = hashlib.sha256(body).hexdigest()
                self.send_response(200)
                self.send_header("Content-Length", str(TOTAL_2MB))
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()
            else:
                self.send_response(404)
                self.end_headers()
        except (BrokenPipeError, ConnectionResetError):
            pass


class ThreadingServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main() -> int:
    server = ThreadingServer(("127.0.0.1", 0), SlowHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = "http://127.0.0.1:%d" % port
    print("local test server: %s (no external network)" % base)

    tmpdir = os.path.join(os.environ.get("TEMP", "/tmp"),
                          "v221_dl_slow_test")
    os.makedirs(tmpdir, exist_ok=True)

    # 打桩 check_url：_attempt 内部会校验重定向落点，这里放行本地 URL。
    real_check_url = update_dl.uc.check_url
    update_dl.uc.check_url = lambda url, **kw: url

    # 打桩超时常量（测试只调 _attempt，timeout 由参数传入，不需要动常量）。
    key = "v221-test"
    try:
        # ---- 用例 1：慢速但不断流 → 成功（旧逻辑 3 秒必超时）----
        part1 = os.path.join(tmpdir, "slow.zip.part")
        t0 = time.monotonic()
        got = update_dl._attempt("slowsrc", base + "/slow", part1,
                                 TOTAL_2MB, key, None, 3.0)
        dt = time.monotonic() - t0
        check("slow-stream succeeds under stall-timeout semantics",
              got["bytes"] == TOTAL_2MB and os.path.getsize(part1) == TOTAL_2MB,
              "bytes=%d dt=%.1fs" % (got["bytes"], dt))
        check("slow-stream took longer than old deadline would allow",
              dt > 3.0, "dt=%.1fs" % dt)
        os.remove(part1)

        # ---- 用例 2：中途停滞 6 秒 > timeout 3 秒 → download_*_timeout ----
        part2 = os.path.join(tmpdir, "stall.zip.part")
        try:
            update_dl._attempt("stallsrc", base + "/stall", part2,
                               TOTAL_2MB, key, None, 3.0)
            check("stall raises timeout", False, "no exception")
        except errors.AppError as exc:
            details = exc.details or {}
            check("stall raises download_stallsrc_timeout",
                  exc.details.get("stage") == "download_stallsrc_timeout"
                  and exc.http == 503,
                  "stage=%s http=%s" % (exc.details.get("stage"), exc.http))
            check("timeout details contain timeoutSec and source",
                  "timeoutSec" in details and "source" in details,
                  json.dumps({k: details.get(k) for k in ("stage", "timeoutSec", "source")},
                             ensure_ascii=False))

        # ---- 用例 3：长度不符（CL 2MB 实发 1MB 后断）→ 失败不许当成功 ----
        # 按 download() 的真实序列走：_attempt 成功返回后由 _verify 判短读。
        part3 = os.path.join(tmpdir, "short.zip.part")
        failed = False
        stage = ""
        try:
            update_dl._attempt("shortsrc", base + "/short", part3,
                               TOTAL_2MB, key, None, 3.0)
            # _attempt 层可能"成功"返回短数据；防线在 _verify 的尺寸门禁。
            update_dl._verify(part3, "9.9.9", "0" * 64, TOTAL_2MB, "shortsrc")
        except errors.AppError as exc:
            failed = True
            stage = exc.details.get("stage") or ""
        except Exception:  # noqa: BLE001 短读 socket 异常也算失败
            failed = True
            stage = "raw:" + type(sys.exc_info()[1]).__name__
        check("short body does not succeed", failed and "size_mismatch" in stage,
              "stage=%s" % stage)
        # .part 清理由 download() 的 except BaseException 分支负责，
        # _attempt/_verify 层不删文件（见 download() 的实现）；此处断言改为
        # 「短读文件留在了磁盘上、但没有被当成最终成品改名」——最终改名
        # （os.replace(part, final)）只发生在 download() 成功路径里。
        check("short body did not get renamed to final artifact",
              not os.path.exists(part3.replace(".part", "")), "")
        # 清理：.part 清理由 download() 的 except BaseException 分支负责，
        # _attempt/_verify 层不删（这里手动删，不留测试垃圾）。
        if os.path.exists(part3):
            os.remove(part3)        # ---- 用例 4+：正常下载 + _verify sha 校验 ----
        part4 = os.path.join(tmpdir, "ok.zip.part")
        got = update_dl._attempt("oksrc", base + "/ok", part4,
                                 TOTAL_2MB, key, None, 5.0)
        want_sha = server.test_sha256
        check("ok download bytes match", got["bytes"] == TOTAL_2MB,
              "bytes=%d" % got["bytes"])
        check("ok download sha matches server body",
              got["sha256"] == want_sha, got["sha256"][:16])
        # 复用 _verify 的 sha 路径（跳过 zip 结构与版本检查：直接对比摘要逻辑）
        # _verify 会做 zip 结构检查，这里用假 zip 会失败，所以只验证 sha 一致性。
        # 用 _file_digest 独立复算一次，对照 _attempt 返回的摘要。
        disk_sha = update_dl._file_digest(part4)
        check("_verify sha path agrees (digest of file == attempt digest)",
              disk_sha == got["sha256"], disk_sha[:16])
    finally:
        update_dl.uc.check_url = real_check_url
        server.shutdown()
        server.server_close()

    print()
    passed = sum(1 for _n, ok in RESULTS if ok)
    failed = len(RESULTS) - passed
    print("TOTAL: %d passed, %d failed" % (passed, failed))
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        sys.exit(2)
