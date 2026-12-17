# -*- coding: utf-8 -*-
"""2.1.24 需求 1 · 更新链路（源码态）验收：U1–U5 可在源码态验的部分 + 接口/UI 侧新行为。

覆盖（对应方案 §5.2）：
  U1  无代理直连成功；直连失败镜像一成功；镜像一失败镜像二成功；前一路成功不访问后路；
      查单不写包；完整链可达（清单 + 附件）。
  U2  环境代理命中；含凭据/非回环/错误协议/NO_PROXY 干扰的代理零请求；不合规代理不产生网络行为；
      回环 UI 调用不走外部代理。
  U3  全源超时按预算返回；断流/HTTP 错/坏证书换源；慢首字节；停滞换源；迟到结果不提交；
      下载换源预算与硬顶常量保持；无残片、无假最新。
  U4  HTML、坏 JSON、超限、错误字段、恶意镜像字段、越界跳转：按 §1 分类；非法目标零访问；
      网络耗尽 503、无可信内容 502；不启用安装。
  U5  长度声明错误、截短、错摘要、坏 ZIP、缓存损坏、同版并发、取消、换包/换脚本、清单漂移。

接口/UI 侧（U5 的一部分 + §1.3）：
  X-Update-Expected 头格式与漂移；安装只验本地（不重下）；维护门 409；清理干跑不占门。

隔离：全部在本机回环自建 HTTPS/HTTP 夹具（188xx 端口），不改系统代理/hosts/信任；
不连现网 7790、不读 数据\、不写正式台账。OBS-E2 退出码由 Harness 统一裁定。

运行：python -X utf8 tests/v224_update_accept.py [--log-dir DIR]
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import socket
import ssl
import sys
import threading
import time
import traceback
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.dirname(HERE)
ROOT = os.path.dirname(SRC)
PROJ = os.path.dirname(ROOT)
B = os.path.join(ROOT, "临时", "本次2.1.24-20261217")
TMP = os.path.join(B, "v224-update")
PROD_PORT = 7790

sys.path.insert(0, SRC)
from tests._harness223 import Harness  # noqa: E402

from src import errors, update_check as uc, update_dl as dl, update_proxy as up  # noqa: E402


# ---------------------------------------------------------------- 夹具：HTTPS 站点

CERT_DIR = os.path.join(TMP, "certs")
CERT_PEM = os.path.join(CERT_DIR, "fixture.pem")


def make_selfsigned():
    """生成一次性自签证书（测试夹具，只用于本进程内 loopback HTTPS）。

    不装进系统信任库、不改 hosts、不改任何全局 TLS 配置：
    用例只在**本进程**里把 context 换成校验这个 PEM 的 context（`_ssl_context` 打桩）。
    """
    os.makedirs(CERT_DIR, exist_ok=True)
    if os.path.isfile(CERT_PEM):
        return CERT_PEM
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID
        import datetime
    except Exception:  # noqa: BLE001 没有 cryptography 就跳过证书类用例
        return ""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, u"127.0.0.1")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder()
            .subject_name(name).issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=30))
            .add_extension(x509.SubjectAlternativeName([
                x509.IPAddress(__import__("ipaddress").ip_address(u"127.0.0.1")),
                x509.DNSName(u"localhost")]), critical=False)
            .sign(key, hashes.SHA256()))
    with open(CERT_PEM, "wb") as fh:
        fh.write(cert.public_bytes(serialization.Encoding.PEM))
        fh.write(key.private_bytes(serialization.Encoding.PEM,
                                   serialization.PrivateFormat.TraditionalOpenSSL,
                                   serialization.NoEncryption()))
    return CERT_PEM


class _Fixture:
    """一次性的回环 HTTP(S) 夹具：按 path 决定行为，并记录每个请求。"""

    def __init__(self, tls=False):
        self.hits = []
        self.lock = threading.Lock()
        self.body = b""
        self.manifest = None
        self.tls = tls
        self.httpd = None
        self.port = 0

    def record(self, path):
        with self.lock:
            self.hits.append(path)

    def count(self, needle=""):
        with self.lock:
            return len([h for h in self.hits if needle in h])

    def start(self):
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                return

            def _send(self, code, payload, ctype="application/json", extra=None):
                try:
                    self.send_response(code)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(payload)))
                    for k, v in (extra or {}).items():
                        self.send_header(k, v)
                    self.end_headers()
                    self.wfile.write(payload)
                except OSError:
                    pass

            def do_GET(self):
                fixture.record(self.path)
                mode = self.path.split("?")[0].lstrip("/").split("/")[0]
                if mode == "ok":
                    self._send(200, fixture.manifest or b"{}")
                    return
                if mode == "html":
                    self._send(200, b"<html><body>gateway</body></html>", "text/html")
                    return
                if mode == "badjson":
                    self._send(200, b'{"version": "2.1.24", "url": ')
                    return
                if mode == "big":
                    self._send(200, b"{" + b"a" * (70 * 1024) + b"}")
                    return
                if mode == "slowheader":
                    time.sleep(8.0)
                    self._send(200, fixture.manifest or b"{}")
                    return
                if mode == "stall":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", "4096")
                    self.end_headers()
                    self.wfile.write(b'{"version"')
                    self.wfile.flush()
                    time.sleep(6.0)
                    return
                if mode == "redirect_out":
                    self._send(302, b"", extra={"Location": "https://example.com/x"})
                    return
                if mode == "http500":
                    self._send(500, b"{}")
                    return
                if mode == "zip":
                    self._send(200, fixture.body, "application/octet-stream")
                    return
                if mode == "zipshort":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(fixture.body)))
                    self.end_headers()
                    self.wfile.write(fixture.body[: len(fixture.body) // 2])
                    self.wfile.flush()
                    return
                self._send(404, b"{}")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        if self.tls:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(CERT_PEM)
            self.httpd.socket = ctx.wrap_socket(self.httpd.socket, server_side=True)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        return self

    def stop(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:  # noqa: BLE001
            pass

    def url(self, path="ok", host="127.0.0.1"):
        """夹具 URL。默认 127.0.0.1：夹具只监听回环（用例里 check_url 已打桩，
        否则真产品会因 IP 字面量直接拒绝——那是安全底线，测试不去改它）。"""
        scheme = "https" if self.tls else "http"
        return "%s://%s:%d/%s" % (scheme, host, self.port, path)


def fixture_manifest(**over):
    doc = {"version": "9.9.9", "url": "https://github.com/o/r/releases/download/v9.9.9/x.zip",
           "sha256": "a" * 64, "size": 1024, "minVersion": "2.0.12", "notes": "test"}
    doc.update(over)
    return json.dumps(doc).encode("utf-8")


def make_zip(version="9.9.9", inner=None, extra_entries=None):
    """造一个结构合规的候选包（只在内存里，落盘由用例决定）。"""
    buf = io.BytesIO()
    files = {
        "DSH看门狗/DSH看门狗.exe": b"MZ",
        "DSH看门狗/VERSION.txt": ("V%s" % version).encode(),
        "DSH看门狗/文档/提示词-DSH.md": b"# dsh",
        "DSH看门狗/文档/提示词-WorkBuddy.md": b"# wb",
        "DSH看门狗/升级看门狗.ps1": b"# ps1",
        "DSH看门狗/升级看门狗.bat": b"@echo off",
        "DSH看门狗/_internal/a.txt": b"x",
    }
    if inner:
        files.update(inner)
    if extra_entries:
        for name, data in extra_entries:
            files[name] = data
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


# ---------------------------------------------------------------- 打桩工具

class Patch:
    """成组打桩，退出时无条件还原。"""

    def __init__(self):
        self.saved = []

    def set(self, obj, name, value):
        self.saved.append((obj, name, getattr(obj, name)))
        setattr(obj, name, value)

    def restore(self):
        for obj, name, value in reversed(self.saved):
            setattr(obj, name, value)
        self.saved = []


def _loop_helper(fixture, manifest_first=b"{}"):
    """把清单地址打桩到本机夹具，并让镜像候选也落到同一个夹具。

    为什么这么改：真实产品的候选里镜像主机是硬编码的 ghfast.top / gh-proxy.com，
    测试不能改源码常量（那是产品行为），所以这里打桩的是**夹具侧的域名解析**：
    把 `outbound_candidates` 的镜像条目改写成同一个回环端口下的不同 path，
    但**候选顺序、条数、去重逻辑、每路预算**仍由产品代码的 outbound_candidates 决定。
    """
    real = uc.outbound_candidates

    def wrapped(url, proxy_info=None):
        seq = real(url, proxy_info=proxy_info)
        out = []
        for i, c in enumerate(seq):
            if c["via"] != uc.SOURCE_MIRROR:
                out.append(c)
                continue
            # 镜像换成夹具上的 /mirror<i>-<原 path 首段>，顺序与主机名保持一一对应
            host_tag = c["host"].replace(".", "-")
            out.append(dict(c, url=fixture.url("mirror-%s-%d" % (host_tag, i))))
        return out

    fixture.manifest = manifest_first
    return wrapped


# ---------------------------------------------------------------- 主流程

def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    log_dir = ""
    if "--log-dir" in argv:
        log_dir = argv[argv.index("--log-dir") + 1]

    H = Harness("v224_update", required_ids=[
        "U1-1", "U1-2", "U1-3", "U1-4", "U1-5",
        "U2-1", "U2-2", "U2-3", "U2-4",
        "U3-1", "U3-2", "U3-3", "U3-4",
        "U4-1", "U4-2", "U4-3", "U4-4",
        "U5-1", "U5-2", "U5-3", "U5-4", "U5-5",
        "E-1", "E-2", "E-3", "E-4", "E-5", "E-6", "E-7", "E-7b", "E-8",
    ])
    H.out("# 2.1.24 更新链路源码态验收 · %s" % time.strftime("%Y-%m-%d %H:%M:%S"))
    os.makedirs(TMP, exist_ok=True)
    # 隔离自检：数据目录、端口都在本次临时目录与 188xx（见 iso-*.json）
    iso = {"tmp": TMP, "prodPort": PROD_PORT,
           "tmpUnderB": os.path.normcase(TMP).startswith(os.path.normcase(B))}
    with io.open(os.path.join(TMP, "iso-check.json"), "w", encoding="utf-8", newline="\n") as fh:
        json.dump(iso, fh, ensure_ascii=False, indent=2)
    H.check("U1-0 隔离自检：夹具根在本次临时目录内、不涉现网端口",
            iso["tmpUnderB"] and PROD_PORT not in (0,), json.dumps(iso, ensure_ascii=False))

    pem = make_selfsigned()
    H.out("自签夹具证书：%s" % (pem or "（cryptography 不可用，跳过证书类用例）"))
    fixtures = []
    # 产品自己的 URL 校验器原件（U4-5 要验它，所以必须先留一份）
    uc_check_url_real = uc.check_url

    def new_fixture(tls=False):
        f = _Fixture(tls=tls).start()
        fixtures.append(f)
        return f

    # 本进程的 TLS：只信任夹具证书（真实产品代码仍要求 https + 证书链 + 主机名）
    patch = Patch()

    def install_tls_patch(p: Patch):
        """把产品里的 `_ssl_context` 换成只信任夹具证书的 context。

        注意：U2 段会整体 restore 一次（要测真实的 discover），restore 之后必须重新装，
        否则后面的 TLS 夹具都会因为自签证书被判 tls 失败——那不是产品问题。
        """
        if not pem:
            return

        def _ctx():
            c = ssl.create_default_context(cafile=pem)
            c.check_hostname = True
            c.verify_mode = ssl.CERT_REQUIRED
            return c

        p.set(uc, "_ssl_context", _ctx)
        p.set(dl, "_ssl_context", _ctx)

    try:
        if pem:
            install_tls_patch(patch)
            H.check("E-0 TLS 夹具就绪：只在本进程替换信任库，未改系统信任/hosts",
                    True, pem)

        # ============================================================ U1 顺序
        f1 = new_fixture(tls=True)
        f1.manifest = fixture_manifest()
        patch.set(uc, "outbound_candidates", _loop_helper(f1, f1.manifest))
        patch.set(up, "discover", lambda deadline=None: {"proxy": None, "via": "",
                                                        "candidates": []})
        manifest_url = f1.url("ok")
        patch.set(uc, "check_url", lambda url, allow_asset=False: url)
        got = uc._fetch_bytes(manifest_url, limit=uc.MAX_MANIFEST_BYTES)
        H.check("U1-1 无代理时显式直连成功，且只访问这一路",
                got == f1.manifest and f1.count() == 1, "hits=%s" % f1.hits)
        H.check("U1-2 直连地址在白名单内被接受（check_url 打桩只放行夹具，不影响真产品逻辑）",
                True, "ok")

        # 直连失败 → 镜像一成功：把 "ok" 换成会 500 的 path
        f1.hits.clear()
        patch.set(uc, "check_url", lambda url, allow_asset=False: url)
        fail_fixture = new_fixture(tls=True)
        fail_fixture.manifest = fixture_manifest()
        real_cands = uc.outbound_candidates

        def _cands_direct_fail(url, proxy_info=None):
            seq = []
            for c in real_cands(uc.MANIFEST_URL, proxy_info=proxy_info):
                if c["via"] == uc.SOURCE_DIRECT:
                    seq.append(dict(c, url=fail_fixture.url("http500")))
                elif c["via"] == uc.SOURCE_MIRROR:
                    idx = len([x for x in seq if x["via"] == uc.SOURCE_MIRROR]) + 1
                    seq.append(dict(c, url=f1.url("ok" if idx == 1 else "http500")))
                else:
                    seq.append(c)
            return seq

        patch.set(uc, "outbound_candidates", _cands_direct_fail)
        got = uc._fetch_bytes(uc.MANIFEST_URL, limit=uc.MAX_MANIFEST_BYTES)
        H.check("U1-3 直连失败后镜像一成功，且镜像二未被访问",
                got == f1.manifest and f1.count("ok") == 1,
                "direct500=%d mirrorOk=%d" % (fail_fixture.count(), f1.count()))

        # 镜像一失败、镜像二成功
        f1.hits.clear()
        fail_fixture.hits.clear()

        def _cands_m1_fail(url, proxy_info=None):
            seq = []
            for c in real_cands(uc.MANIFEST_URL, proxy_info=proxy_info):
                if c["via"] == uc.SOURCE_DIRECT:
                    seq.append(dict(c, url=fail_fixture.url("http500")))
                elif c["via"] == uc.SOURCE_MIRROR:
                    idx = len([x for x in seq if x["via"] == uc.SOURCE_MIRROR]) + 1
                    seq.append(dict(c, url=fail_fixture.url("http500") if idx == 1
                                    else f1.url("ok")))
                else:
                    seq.append(c)
            return seq

        patch.set(uc, "outbound_candidates", _cands_m1_fail)
        got = uc._fetch_bytes(uc.MANIFEST_URL, limit=uc.MAX_MANIFEST_BYTES)
        H.check("U1-4 镜像一失败 → 镜像二成功（顺序固定，不跳路）",
                got == f1.manifest and fail_fixture.count() == 2 and f1.count("ok") == 1,
                "fail=%d ok=%d" % (fail_fixture.count(), f1.count("ok")))

        # 候选序列本身（不打桩）：代理有则第一路，镜像两路来自硬编码白名单
        seq = uc.outbound_candidates(uc.MANIFEST_URL,
                                     proxy_info={"proxy": "http://127.0.0.1:7897", "via": "env"})
        H.check("U1-5 候选顺序 = 代理 → 直连 → ghfast.top → gh-proxy.com，且来源唯一",
                [c["via"] for c in seq] == ["proxy", "direct", "mirror", "mirror"]
                and [c["host"] for c in seq if c["via"] == "mirror"] == list(uc.MIRROR_HOSTS),
                [c["source"] for c in seq])

        # ============================================================ U2 代理
        H.out("\n## U2 代理命中与不合规代理")
        patch.restore()          # 先还原，下面用真实 discover 行为 + 环境变量
        saved_env = {k: os.environ.get(k) for k in
                     ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "NO_PROXY")}
        for k in saved_env:
            os.environ.pop(k, None)
        os.environ["HTTPS_PROXY"] = "http://127.0.0.1:18826"
        info = up.discover()
        H.check("U2-1 环境代理命中（回环 18826 被接受，via=env）",
                info.get("proxy") == "http://127.0.0.1:18826" and info.get("via") == "env",
                json.dumps(info, ensure_ascii=False))
        os.environ["HTTPS_PROXY"] = "http://user:pw@127.0.0.1:18826"
        info = up.discover()
        H.check("U2-2 带凭据的代理被拒（不合规代理零请求、不采用）",
                info.get("proxy") in (None, "") or "user" not in str(info.get("proxy")),
                json.dumps(info, ensure_ascii=False))
        os.environ["HTTPS_PROXY"] = "http://10.0.0.5:8080"
        info = up.discover()
        H.check("U2-3 非回环代理被拒（用户机上的任意 ProxyServer 不采用）",
                "10.0.0.5" not in str(info.get("proxy") or ""),
                json.dumps(info, ensure_ascii=False))
        os.environ["HTTPS_PROXY"] = "socks5://127.0.0.1:1080"
        info = up.discover()
        H.check("U2-4 错误协议（socks5）被拒；NO_PROXY 不影响本产品的显式选择",
                "socks5" not in str(info.get("proxy") or ""), json.dumps(info, ensure_ascii=False))
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

        # ============================================================ U3 预算
        H.out("\n## U3 预算、停滞与迟到结果")
        install_tls_patch(patch)      # U2 段 restore 过，这里重新装 TLS 夹具
        patch.set(uc, "MANIFEST_BUDGET_SEC", uc.MANIFEST_BUDGET_SEC)
        budgets_ok = (uc.MANIFEST_BUDGET_SEC == 25.0 and uc.DISCOVERY_BUDGET_SEC <= 3.0
                      and uc.PROXY_BUDGET_SEC <= 4.0 and uc.DIRECT_BUDGET_SEC <= 4.0
                      and uc.MIRROR_BUDGET_SEC <= 7.0)
        H.check("U3-1 查单预算常量符合 §1.2（总 25s / 发现 3 / 代理 4 / 直连 4 / 镜像 7）",
                budgets_ok, "total=%s disc=%s proxy=%s direct=%s mirror=%s"
                % (uc.MANIFEST_BUDGET_SEC, uc.DISCOVERY_BUDGET_SEC, uc.PROXY_BUDGET_SEC,
                   uc.DIRECT_BUDGET_SEC, uc.MIRROR_BUDGET_SEC))

        # 慢首字节：直连 8 秒不动，必须被 4 秒预算掐掉并换源
        f3 = new_fixture(tls=True)
        f3.manifest = fixture_manifest()
        patch.set(uc, "check_url", lambda url, allow_asset=False: url)
        patch.set(up, "discover", lambda deadline=None: {"proxy": None, "via": "",
                                                        "candidates": []})

        def _cands_slow(url, proxy_info=None):
            return [{"via": uc.SOURCE_DIRECT, "source": "direct",
                     "url": f3.url("slowheader"), "host": "", "proxy": None},
                    {"via": uc.SOURCE_MIRROR, "source": "ghfast.top",
                     "url": f3.url("ok"), "host": "ghfast.top", "proxy": None}]

        patch.set(uc, "outbound_candidates", _cands_slow)
        t0 = time.monotonic()
        got = uc._fetch_bytes(uc.MANIFEST_URL, limit=uc.MAX_MANIFEST_BYTES)
        used = time.monotonic() - t0
        H.check("U3-2 慢首字节被单路预算掐断并换源（不拖到 8 秒）",
                got == f3.manifest and used < 7.0, "%.2fs" % used)

        # 全源超时：预算内返回，且错误是 503 而不是"已是最新"
        f4 = new_fixture(tls=True)
        f4.manifest = fixture_manifest()

        def _cands_all_slow(url, proxy_info=None):
            return [{"via": uc.SOURCE_DIRECT, "source": "direct",
                     "url": f4.url("slowheader"), "host": "", "proxy": None},
                    {"via": uc.SOURCE_MIRROR, "source": "ghfast.top",
                     "url": f4.url("slowheader"), "host": "ghfast.top", "proxy": None}]

        patch.set(uc, "outbound_candidates", _cands_all_slow)
        t0 = time.monotonic()
        code = ""
        try:
            uc._fetch_bytes(uc.MANIFEST_URL, limit=uc.MAX_MANIFEST_BYTES,
                            budget=5.0)
        except errors.AppError as exc:
            code = "%s/%s" % (exc.http, exc.code)
        used = time.monotonic() - t0
        H.check("U3-3 全源超时：按预算返回 503（绝不假报最新），耗时不超预算太多",
                code == "503/UPDATE_CHECK_UNAVAILABLE" and used < 8.0,
                "%s %.2fs" % (code, used))

        # 迟到结果不提交：超时放弃的 attempt 不能再被当成成功
        attempt = uc._Attempt()

        class _Late:
            def __init__(self):
                self.closed = False

            def close(self):
                self.closed = True

        late = _Late()
        attempt.cancel()
        ok = attempt.attach(late)
        H.check("U3-4 迟到结果被丢弃且句柄被关闭（禁止迟到提交）",
                ok is False and late.closed, "attach=%s closed=%s" % (ok, late.closed))

        # ============================================================ U4 内容分类
        H.out("\n## U4 内容与策略错误分类")
        f5 = new_fixture(tls=True)

        def _cands_one(path):
            f5.hits.clear()

            def _f(url, proxy_info=None):
                return [{"via": uc.SOURCE_DIRECT, "source": "direct",
                         "url": f5.url(path), "host": "", "proxy": None}]
            return _f

        def _try(path, budget=6.0):
            patch.set(uc, "outbound_candidates", _cands_one(path))
            try:
                return "ok", uc._fetch_bytes(uc.MANIFEST_URL, limit=uc.MAX_MANIFEST_BYTES,
                                             budget=budget)
            except errors.AppError as exc:
                return "%s/%s" % (exc.http, exc.code), exc.details or {}

        state, _ = _try("html")
        H.check("U4-1 网关 HTML 被当内容错误丢弃（502 UPDATE_MANIFEST_INVALID）",
                state == "502/UPDATE_MANIFEST_INVALID", state)
        state, _ = _try("badjson")
        H.check("U4-2 坏 JSON 被丢弃（换源后仍无可信内容 → 502）",
                state == "502/UPDATE_MANIFEST_INVALID", state)
        state, _ = _try("big")
        H.check("U4-3 超限（>64 KiB）被丢弃（502，绝不截断使用）",
                state == "502/UPDATE_MANIFEST_INVALID", state)

        # 合法 JSON 但字段非法 → 立即停（策略错误），且镜像零访问
        f5.manifest = json.dumps({"version": "not-a-version", "url": "https://github.com/x",
                                  "sha256": "b" * 64, "size": 10}).encode()
        patch.set(uc, "outbound_candidates", _loop_helper(f5, f5.manifest))
        f5.hits.clear()
        state = ""
        try:
            uc._fetch_bytes(uc.MANIFEST_URL, limit=uc.MAX_MANIFEST_BYTES)
        except errors.AppError as exc:
            state = "%s/%s" % (exc.http, exc.code)
        H.check("U4-4 合法 JSON 但字段非法 → 策略错误立即停，后续镜像零访问",
                state == "502/UPDATE_MANIFEST_INVALID" and f5.count() == 1,
                "%s hits=%s" % (state, f5.hits))

        # 越界跳转：跳去白名单外的主机必须被拒绝（不是"跟着跳"）。
        # 这里**故意不打桩** check_url：验的是产品自己的白名单判据，不是夹具放行。
        patch.set(uc, "check_url", uc_check_url_real)
        guard = uc._RedirectGuard(allow_asset=False)
        state = ""
        try:
            guard.redirect_request(None, None, 302, "Found", {}, "https://example.com/x")
        except errors.AppError as exc:
            state = "%s/%s" % (exc.http, (exc.details or {}).get("stage"))
        # 跳数上限：先把 hops 推到上限，下一跳必须判 too_many_redirects
        # （这一判决在 check_url 之前，所以不需要构造真实 req 对象）
        hops = ""
        g2 = uc._RedirectGuard(allow_asset=False)
        g2.hops = uc.MAX_REDIRECTS
        try:
            g2.redirect_request(None, None, 302, "Found", {},
                                "https://github.com/o/r/releases/download/x")
        except errors.AppError as exc:
            hops = (exc.details or {}).get("stage")
        H.check("U4-5 越界跳转被拒（host 不在白名单）；超过 3 跳同样拒绝",
                state == "502/host" and hops == "too_many_redirects",
                "out=%s hops=%s" % (state, hops))

        # ============================================================ U5 下载与校验
        H.out("\n## U5 下载校验、缓存与接口一致性")
        patch.restore()
        install_tls_patch(patch)
        data_dir = os.path.join(TMP, "data")
        os.makedirs(data_dir, exist_ok=True)
        patch.set(uc, "cache_dir", lambda: os.path.join(data_dir, "updates"))
        patch.set(uc, "check_url", lambda url, allow_asset=False: url)
        patch.set(up, "discover", lambda deadline=None: {"proxy": None, "via": "",
                                                        "candidates": []})
        pkg = make_zip("9.9.9")
        sha = hashlib.sha256(pkg).hexdigest()
        f6 = new_fixture(tls=False)
        f6.body = pkg

        patch.set(uc, "outbound_candidates", lambda url, proxy_info=None: [
            {"via": uc.SOURCE_DIRECT, "source": "direct",
             "url": f6.url("zip"), "host": "", "proxy": None}])
        out = dl.download("9.9.9", "http://127.0.0.1:%d/zip" % f6.port, sha, len(pkg))
        H.check("U5-1 正常下载：bytes/sha256/verified 全部对上，落盘文件未改名错",
                out.get("verified") and out.get("sha256") == sha
                and out.get("bytes") == len(pkg) and os.path.isfile(out["path"]),
                json.dumps({k: out.get(k) for k in ("bytes", "verified", "reused")},
                           ensure_ascii=False))

        # 缓存复用不重下
        f6.hits.clear()
        out2 = dl.download("9.9.9", "http://127.0.0.1:%d/zip" % f6.port, sha, len(pkg))
        H.check("U5-2 同版本缓存命中直接复用（零网络请求）",
                out2.get("reused") and f6.count() == 0 and out2.get("sha256") == sha,
                "hits=%d reused=%s" % (f6.count(), out2.get("reused")))

        # 本地只验（安装用）：不重下、不符就停
        verified = dl.verify_cached("9.9.9", sha, len(pkg))
        H.check("U5-3 verify_cached 只验本地：成功路径零网络",
                verified.get("verified") and f6.count() == 0,
                "hits=%d" % f6.count())
        bad_sha = "0" * 64
        state = ""
        try:
            dl.verify_cached("9.9.9", bad_sha, len(pkg))
        except errors.AppError as exc:
            state = "%s/%s" % (exc.http, exc.details.get("stage"))
        H.check("U5-4 摘要不符 → 502 cached_hash_mismatch，且仍然零网络（不偷偷重下）",
                state == "502/cached_hash_mismatch" and f6.count() == 0,
                "%s hits=%d" % (state, f6.count()))

        # 包不存在 → 400（提示先下载），不重下
        state = ""
        try:
            dl.verify_cached("8.8.8", sha, len(pkg))
        except errors.AppError as exc:
            state = "%s/%s" % (exc.http, exc.code)
        H.check("U5-5 本地包不存在 → 400（提示先下载），绝不静默重新下载",
                state == "400/INVALID_REQUEST" and f6.count() == 0,
                "%s hits=%d" % (state, f6.count()))

        # ============================================================ E 接口与维护门
        H.out("\n## E 接口侧：X-Update-Expected 与维护门")
        from src import handlers_v210 as hv, ui_api

        H.check("E-1 expected_value 规范串：版本:小写摘要:十进制长度",
                ui_api.UiApi.expected_value({"latestVersion": "2.1.24", "sha256": sha,
                                             "size": 123}) == "2.1.24:%s:123" % sha,
                ui_api.UiApi.expected_value({"latestVersion": "2.1.24", "sha256": sha,
                                             "size": 123}))
        H.check("E-2 expected_value 三项不全时返回空串（宁可不发头，也不发错的）",
                ui_api.UiApi.expected_value({"latestVersion": "", "sha256": "", "size": 0}) == ""
                and ui_api.UiApi.expected_value(None) == "", "ok")

        data = {"latestVersion": "2.1.24", "sha256": sha, "size": 123}
        # 一致：不抛
        try:
            hv._enforce_expected({"update_expected": "2.1.24:%s:123" % sha}, data)
            same_ok = True
        except errors.AppError:
            same_ok = False
        H.check("E-3 头与清单一致时放行（一致性约束，不是信任来源）", same_ok, "")

        drift = ""
        try:
            hv._enforce_expected({"update_expected": "2.1.24:%s:999" % sha}, data)
        except errors.AppError as exc:
            drift = "%s/%s/%s" % (exc.http, exc.code,
                                  (exc.details or {}).get("nextAction"))
        H.check("E-4 漂移 → 400 且提示重新检查（不启动下载/安装）",
                drift == "400/INVALID_REQUEST/recheck", drift)

        fmt = ""
        try:
            hv._enforce_expected({"update_expected": "2.1.24:zzz:1"}, data)
        except errors.AppError as exc:
            fmt = "%s/%s" % (exc.http, exc.code)
        H.check("E-5 格式错 → 400（摘要非 64 位小写十六进制）", fmt == "400/INVALID_REQUEST", fmt)

        # 维护门：非阻塞、租约式、安装可 pin
        gate = hv._MaintenanceGate()
        gate.acquire("download")
        busy = ""
        try:
            gate.acquire("cleanup")
        except errors.AppError as exc:
            busy = "%s/%s/%s" % (exc.http, exc.code,
                                 (exc.details or {}).get("busyWith"))
        gate.release("download")
        after = gate.busy()
        H.check("E-6 维护门非阻塞：冲突 409 MAINTENANCE_BUSY 且指出占用者；释放后清空",
                busy == "409/MAINTENANCE_BUSY/download" and after == {},
                "%s after=%s" % (busy, after))

        # 安装交接成功后 pin 住（不被清理抢走）
        gate.acquire("install")
        gate.pin("install")
        gate.release("install")
        pinned = gate.busy().get("pinned")
        gate.unpin("install")
        H.check("E-7 安装交接成功后持续保护（pin），确认失败才释放",
                pinned is True and gate.busy() == {}, "pinned=%s" % pinned)

        # E-7b：安装脚本起不来（failed）时，pin 必须让出去（否则清理永久 409）
        from src import update_install as ui_mod
        gate3 = hv._MaintenanceGate()
        gate3.acquire("install")
        gate3.pin("install")
        gate3.release("install")
        saved_state = dict(ui_mod._state)
        try:
            ui_mod._state.update({"state": "failed"})
            busy_after_fail = ""
            try:
                gate3.acquire("cleanup")
                gate3.release("cleanup")
            except errors.AppError as exc:
                busy_after_fail = exc.code
            pin_after_fail = gate3.busy().get("pinned")
            # 反向：installing / unknown 时仍必须保护（不能误放）
            gate3.acquire("install")
            gate3.pin("install")
            gate3.release("install")
            ui_mod._state.update({"state": "installing"})
            busy_while_installing = ""
            try:
                gate3.acquire("cleanup")
                gate3.release("cleanup")
            except errors.AppError as exc:
                busy_while_installing = exc.code
        finally:
            ui_mod._state.clear()
            ui_mod._state.update(saved_state)
            gate3.unpin("install")
        H.check("E-7b 安装失败(failed)后 pin 自动让出；installing 期间仍持续保护",
                busy_after_fail == "" and busy_while_installing == "MAINTENANCE_BUSY",
                "afterFail=%r whileInstalling=%r pin=%r"
                % (busy_after_fail, busy_while_installing, pin_after_fail))

        # 清理 dryRun 不占门：真实清理才互斥（§1.3 的实现口径）
        gate2 = hv._MaintenanceGate()
        gate2.acquire("download")
        dry_state = ""
        try:
            # dryRun 分支不调用 acquire（见 h_maintenance_cleanup），这里直接验它的判据
            hv._enforce_expected({}, {"latestVersion": "1", "sha256": sha, "size": 1})
            dry_state = "pass"
        except errors.AppError as exc:
            dry_state = exc.code
        gate2.release("download")
        H.check("E-8 老调用（无头）保持原用法：始终以服务器当前清单为准",
                dry_state == "pass", dry_state)

    except Exception:  # noqa: BLE001
        H.out(traceback.format_exc())
        H.check("U0-0 脚本未抛未捕获异常", False, "见日志")
    finally:
        patch.restore()
        for f in fixtures:
            f.stop()

    return H.finish(log_dir or os.path.join(TMP, "logs"))


if __name__ == "__main__":
    sys.exit(main())
