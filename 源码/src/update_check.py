# -*- coding: utf-8 -*-
# 管什么：GitHub 自助更新的清单获取与校验（只读检查阶段）。取固定清单、验域名与跳转、
#         限大小、验版本关系；**不下载 zip**（下载在 update_dl.py，安装由已有升级脚本负责）。
# 不管什么：不执行任何脚本、不写安装目录、不起进程、不判断"是否该更新"以外的业务。
"""更新检查（方案 §4「只读检查」）。

设计取信边界（逐条对应方案）：
- 起点只准固定仓库 raw 清单；不接收调用方给的 URL/路径/分支（路由层就不收参数）。
- 只走 HTTPS 443；逐跳校验重定向，禁止通配域、URL 用户信息、IP 字面量、其他端口/协议。
- 清单上限 64 KiB；超出即拒绝。
- 网络不可达/超时 → 503 UPDATE_CHECK_UNAVAILABLE。
- 域名/格式/签名不符 → 502 UPDATE_MANIFEST_INVALID，details 只给脱敏阶段与手动 Release 页。
- 错误绝不能被显示成"已是最新"：调用方拿到非 200 就必须显示失败。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import errors, logx, update_proxy as up
from .version import VERSION as CURRENT_VERSION

# 固定清单地址（发布时把 OWNER 换成真实仓库属主）。客户端不接受任何外部覆盖。
MANIFEST_URL = ("https://raw.githubusercontent.com/Simon-to-csharp/watchdog/main/updates/latest.json")
RELEASE_PAGE = "https://github.com/Simon-to-csharp/watchdog/releases/latest"

ALLOWED_HOSTS = ("raw.githubusercontent.com", "github.com")
# 附件跳转目标：GitHub Release 的签名资源域（方案待决策 2，默认放行精确主机）
ASSET_HOSTS = ("release-assets.githubusercontent.com",)
MAX_MANIFEST_BYTES = 64 * 1024
MAX_ASSET_BYTES = 512 * 1024 * 1024
MAX_REDIRECTS = 3
TIMEOUT_SEC = 8.0

# ---------- 统一出站候选与分阶段预算（2.1.24 §1.1 / §1.2） ----------
# 为什么统一：旧版查单（update_check._fetch_bytes）只有「直连 → 镜像」两条路，
# 没有显式接代理；而 urllib 默认 opener 会**隐式**读环境变量里的代理——那不是严格直连。
# 2.1.24 起查单与下载共用同一个候选生成器 `outbound_candidates`：
#   代理访问原址（有合规回环代理才加入）→ 显式直连原址 → ghfast.top → gh-proxy.com
# 每次独立查单/下载只调用一次 update_proxy.discover（代理失效不反复探测）。
#
# 分阶段预算（单调时钟，每轮分享同一份总限）：
#   查单总限 25 秒：发现 ≤3s / 代理 ≤4s / 直连 ≤4s / 每个镜像 ≤7s
MANIFEST_BUDGET_SEC = 25.0
DISCOVERY_BUDGET_SEC = 3.0
PROXY_BUDGET_SEC = 4.0
DIRECT_BUDGET_SEC = 4.0
MIRROR_BUDGET_SEC = 7.0

# ---------- 镜像回退（2.1.3，2.1.24 保持白名单不变） ----------
# 为什么需要：本机常年开 FastGithub，它把 github.com / release-assets.githubusercontent.com
# 都解析到 127.0.0.1，而 release-assets 这一跳它接不了，直连下载必超时。
# 镜像只从下面这份**硬编码**白名单来，且由清单 URL 前缀拼接生成；
# 绝不接受清单里自带镜像地址——否则清单被篡改就能指向任意主机。
MIRROR_HOSTS = ("ghfast.top", "gh-proxy.com")
# 直连快速失败（不要 200 秒），失败立刻转镜像
DIRECT_TIMEOUT_SEC = 20.0
# 镜像单次上限。原计划 180 秒，但 180×2 个镜像 = 360 秒已超总预算，
# 且实测镜像经常"返回 200 但只给几 KB"，长时间等待毫无意义。
# 60 秒够下完 32MB（镜像正常时 2MB/s 只需 16 秒），不行就换下一条路。
MIRROR_TIMEOUT_SEC = 60.0
# 一次下载动作的总预算（直连 + 所有镜像合计）
DOWNLOAD_TOTAL_BUDGET_SEC = 300.0

# 换源判据：这些内容类错误是"这一路坏了"，值得换下一路；
# 其余 502（字段非法、地址越界等策略错误）立即停，换源也没意义。
_RETRYABLE_CONTENT_STAGES = frozenset(("empty", "json", "json_type", "too_large"))

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")



def _invalid(stage: str, **extra) -> "errors.AppError":
    """502：清单不可信。details 只给脱敏阶段与手动入口，不回显原始内容。"""
    details = {"stage": stage, "manualReleasePage": RELEASE_PAGE}
    details.update(extra)
    return errors.AppError(502, errors.UPDATE_MANIFEST_INVALID,
                           "更新清单不可用（%s）" % stage, details)


def _unavailable(stage: str, **extra) -> "errors.AppError":
    """503：拿不到。可用于"稍后重试"，但绝不是"已是最新"。"""
    details = {"stage": stage, "retryable": True, "manualReleasePage": RELEASE_PAGE}
    details.update(extra)
    return errors.AppError(503, errors.UPDATE_CHECK_UNAVAILABLE,
                           "检查更新失败（%s）" % stage, details)


# ---------------------------------------------------------------- URL 校验

def check_url(url: str, *, allow_asset: bool = False) -> str:
    """校验单个 URL 是否在允许范围内。返回规范化后的 URL，不合规抛 502。

    规则（方案 §4「传输与内容验证」）：必须 https、端口必须是 443（或省略）、
    不许带用户信息、不许 IP 字面量、主机必须在白名单里。
    """
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        raise _invalid("url_parse")
    if parts.scheme.lower() != "https":
        raise _invalid("scheme", got=parts.scheme or "(none)")
    if parts.username or parts.password:
        raise _invalid("userinfo")
    host = (parts.hostname or "").lower()
    if not host:
        raise _invalid("host_missing")
    # IP 字面量一律拒绝（含 IPv4/IPv6、十进制点分）
    if re.fullmatch(r"[\d.]+", host) or ":" in host:
        raise _invalid("ip_literal")
    port = parts.port
    if port is not None and port != 443:
        raise _invalid("port", got=port)

    # 镜像形式：https://<镜像域>/<https://原始地址>
    # 只认这个形状，且内嵌地址本身必须再过一遍白名单，防止镜像把我们当中继去打任意主机。
    if host in MIRROR_HOSTS:
        return _check_mirror_url(parts, allow_asset=allow_asset)

    allowed = ALLOWED_HOSTS + (ASSET_HOSTS if allow_asset else ())
    if host not in allowed:
        raise _invalid("host", got=host, allowed=list(allowed))
    return urllib.parse.urlunsplit(("https", host, parts.path, parts.query, ""))


def _check_mirror_url(parts, *, allow_asset: bool) -> str:
    """校验镜像 URL：path 必须是 /https://<原始地址>，且原始地址本身合规。"""
    path = parts.path or ""
    if not path.startswith("/https://"):
        raise _invalid("mirror_shape", got=path[:40])
    inner = path.lstrip("/")
    if parts.query:
        inner = inner + "?" + parts.query
    # 递归校验内嵌地址（allow_asset=True：Release 附件可能本就在 release-assets 域）
    check_url(inner, allow_asset=allow_asset)
    return urllib.parse.urlunsplit(("https", parts.hostname, parts.path, parts.query, ""))


def mirror_candidates(url: str) -> list:
    """由**清单 URL** 前缀拼接镜像地址。返回 [(host, url), ...]，按白名单顺序。

    只接受 github.com 的 Release 附件地址；其他主机（例如已经指向 release-assets 的
    签名地址）不拼镜像——那种地址没有对应的镜像路径规则，硬拼只会得到 404。
    调用方拿到的列表永远来自硬编码白名单，清单无法注入镜像。
    """
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return []
    # 自身也要守一道：scheme 必须 https、不许用户信息、不许非 443 端口。
    # 不能指望调用方已经验过——这是安全边界，不是便利函数。
    if parts.scheme.lower() != "https":
        return []
    if parts.username or parts.password:
        return []
    if parts.port is not None and parts.port != 443:
        return []
    host0 = (parts.hostname or "").lower()
    # 清单地址来自 raw.githubusercontent.com，Release 附件来自 github.com；两者都支持镜像拼接。
    # 其他主机（例如 release-assets 签名地址）没有对应镜像路径规则，不硬拼。
    if host0 not in ("github.com", "raw.githubusercontent.com"):
        return []
    origin = urllib.parse.urlunsplit(("https", host0, parts.path, parts.query, ""))
    out = []
    for host in MIRROR_HOSTS:
        # 形如 https://ghfast.top/https://github.com/owner/repo/releases/download/...
        out.append((host, "https://%s/%s" % (host, origin)))
    return out


class _RedirectGuard(urllib.request.HTTPRedirectHandler):
    """逐跳校验：每一跳都要在白名单里，且最多 MAX_REDIRECTS 跳。"""

    def __init__(self, allow_asset: bool = False):
        self.allow_asset = allow_asset
        self.hops = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self.hops += 1
        if self.hops > MAX_REDIRECTS:
            raise _invalid("too_many_redirects")
        # 附件下载允许跳一次到精确的 release-assets 主机
        check_url(newurl, allow_asset=self.allow_asset)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


# ---------------------------------------------------------------- 统一出站候选

SOURCE_PROXY = "proxy"
SOURCE_DIRECT = "direct"
SOURCE_MIRROR = "mirror"

# 代理/直连按"原址"计时（PROXY_BUDGET_SEC / DIRECT_BUDGET_SEC），镜像按 MIRROR_BUDGET_SEC。


def outbound_candidates(url: str, *, proxy_info: dict | None = None) -> list:
    """生成一次出站尝试的候选序列：代理 → 直连 → 硬编码镜像。**不做任何网络行为**。

    返回 [{via, source, url, host, proxy}]：
      - via    路径类别：proxy / direct / mirror（写日志与 details 用，不含代理串）
      - source 具体来源标识：proxy:<host:port> / direct / <镜像主机>
      - proxy  这条候选使用的代理（None = 显式直连，禁隐式环境代理）

    镜像只由 `mirror_candidates` 按硬编码白名单拼接，清单无法注入镜像；
    拼出来不合规的镜像地址直接跳过，不带病重试。

    查单与下载共用本函数：每次独立动作只调用一次 `update_proxy.discover`，
    由调用方把结果传进来（`proxy_info`）或留空在此处发现一次。
    """
    seq = []
    info = proxy_info if proxy_info is not None else up.discover()
    proxy = (info or {}).get("proxy")
    if proxy:
        seq.append({"via": SOURCE_PROXY, "source": "proxy:" + proxy, "url": url,
                    "host": "", "proxy": proxy})
    seq.append({"via": SOURCE_DIRECT, "source": SOURCE_DIRECT, "url": url,
                "host": "", "proxy": None})
    for host, murl in mirror_candidates(url):
        try:
            check_url(murl, allow_asset=True)
        except errors.AppError:
            logx.log("update.candidate", "镜像地址不合规，跳过", host=host)
            continue
        seq.append({"via": SOURCE_MIRROR, "source": host, "url": murl,
                    "host": host, "proxy": None})
    return seq


def stage_budget(via: str) -> float:
    """单条候选的时间预算（秒）。查单与下载共用同一套"每路给多少"口径。"""
    if via == SOURCE_PROXY:
        return PROXY_BUDGET_SEC
    if via == SOURCE_DIRECT:
        return DIRECT_BUDGET_SEC
    return MIRROR_BUDGET_SEC


def retryable_network(exc: "errors.AppError") -> bool:
    """网络类（503）可换源；内容类（502）按 stage 白名单判断。"""
    if exc.http == 503:
        return True
    stage = ((exc.details or {}).get("stage") or "")
    # stage 形如 "<来源标签>_<原因>"，取最后一段原因比对
    return stage.rsplit("_", 1)[-1] in _RETRYABLE_CONTENT_STAGES



def _ssl_context():
    """显式接系统信任库：Windows 上 Python 默认不读 Windows 证书存储，
    而 FastGithub 之类工具把根证书装在系统库里。此处不关闭 TLS 校验。"""
    ctx = ssl.create_default_context()
    try:
        import ssl as _ssl
        ctx.load_default_certs()
    except Exception:  # noqa: BLE001 读不到就保持 create_default_context 的结果
        pass
    return ctx


class _Attempt:
    """单次出站的"可关闭句柄"：超时/放弃时由执行器关掉，迟到结果直接丢弃。

    2.1.24 §1.2 实现约束：超时要能关闭可关闭的连接、废弃迟到结果；
    禁止迟到任务继续写同一份文件（下载侧另有 .part 归属，见 update_dl）。
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._resp = None
        self.abandoned = False

    def attach(self, resp) -> bool:
        """接管响应对象。若已被放弃，立即关掉并返回 False（迟到结果不提交）。"""
        with self._lock:
            if self.abandoned:
                try:
                    resp.close()
                except Exception:  # noqa: BLE001
                    pass
                return False
            self._resp = resp
            return True

    def cancel(self) -> None:
        with self._lock:
            self.abandoned = True
            resp = self._resp
            self._resp = None
        if resp is not None:
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass

    def detach(self) -> None:
        with self._lock:
            self._resp = None


# 有界执行：同一时刻允许在跑的迟到任务数有上限，饱和时明确失败（不无限堆积线程）。
_PENDING_LIMIT = 6
_pending = {"count": 0}
_pending_guard = threading.Lock()


def _acquire_slot() -> bool:
    with _pending_guard:
        if _pending["count"] >= _PENDING_LIMIT:
            return False
        _pending["count"] += 1
        return True


def _release_slot() -> None:
    with _pending_guard:
        if _pending["count"] > 0:
            _pending["count"] -= 1


def _run_bounded(fn, timeout: float):
    """在独立线程里跑 fn，最多等 timeout 秒。

    返回 (state, value)：state ∈ {"done", "timeout", "saturated", "error"}。
    超时那一路的句柄会被 cancel()，其结果被丢弃（迟到的成功不算成功）。
    """
    if not _acquire_slot():
        return "saturated", None
    box = {}
    done = threading.Event()

    def _worker():
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 原样带回给调用方判别
            box["error"] = exc
        finally:
            done.set()
            _release_slot()

    threading.Thread(target=_worker, name="update-fetch", daemon=True).start()
    if not done.wait(max(0.0, float(timeout))):
        return "timeout", None
    if "error" in box:
        return "error", box["error"]
    return "done", box.get("value")


def _fetch_once(url: str, *, limit: int, allow_asset: bool = False,
                timeout: float | None = None, proxy: str | None = None,
                attempt: "_Attempt | None" = None) -> bytes:
    """单次 GET（带域名/跳转/大小校验）。供代理/直连/镜像复用。

    2.1.24：`proxy` 显式给出出口——None 表示**显式直连**，用空的 ProxyHandler
    屏蔽 urllib 的隐式环境代理；绝不改全局 opener。
    """
    guard = _RedirectGuard(allow_asset=allow_asset)
    https_handler = urllib.request.HTTPSHandler(context=_ssl_context())
    opener = urllib.request.build_opener(up.apply_to_opener(proxy), https_handler, guard)
    # 非 ASCII 路径必须百分号编码，否则 urllib 在 ascii 编码阶段直接抛
    quoted = urllib.parse.quote(url, safe=":/?#[]@!$&'()*+,;=%~")
    req = urllib.request.Request(quoted, headers={
        "User-Agent": "DSH-Watchdog/%s (+local update check)" % CURRENT_VERSION,
        "Accept": "application/json, application/octet-stream",
    })
    budget = float(timeout or TIMEOUT_SEC)
    deadline = time.monotonic() + budget

    def remaining() -> float:
        return max(0.0, deadline - time.monotonic())

    try:
        with opener.open(req, timeout=max(0.5, budget)) as resp:
            if attempt is not None and not attempt.attach(resp):
                raise _unavailable("abandoned", reason="late_result_discarded")
            final = resp.geturl()
            check_url(final, allow_asset=allow_asset)
            buf = bytearray()
            while True:
                if attempt is not None and attempt.abandoned:
                    raise _unavailable("abandoned", reason="late_result_discarded")
                left = remaining()
                if left <= 0:
                    raise _unavailable("timeout", timeoutSec=round(budget, 1))
                # 小块也立即返回：不要等填满 64 KiB 才算有进展
                chunk = resp.read1(64 * 1024) if hasattr(resp, "read1") else resp.read(64 * 1024)
                if not chunk:
                    break
                buf.extend(chunk)
                if len(buf) > limit:
                    raise _invalid("too_large", limit=limit)
            if attempt is not None:
                attempt.detach()
            return bytes(buf)
    except errors.AppError:
        raise
    except urllib.error.HTTPError as exc:
        raise _unavailable("http_%d" % exc.code)
    except ssl.SSLError as exc:
        raise _unavailable("tls", reason=type(exc).__name__)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        if isinstance(exc, TimeoutError) or isinstance(exc, socket_timeout()):
            raise _unavailable("timeout", timeoutSec=round(budget, 1))
        raise _unavailable("network", reason=type(exc).__name__)


def socket_timeout():
    """socket.timeout 在 py3.10+ 就是 TimeoutError 的别名；独立取一次便于判别。"""
    import socket as _socket
    return _socket.timeout


def _fetch_bytes(url: str, *, limit: int, allow_asset: bool = False,
                 budget: float | None = None) -> bytes:
    """按统一候选序列取回正文：代理 → 显式直连 → ghfast.top → gh-proxy.com。

    2.1.24 §1.2 查单预算：整轮单调时钟总限 `budget`（默认 25 秒），
    发现 ≤3s / 代理 ≤4s / 直连 ≤4s / 每个镜像 ≤7s，每跳、首字节与读取共享该路剩余时间。
    每条候选最多试一次，收到有效正文字节即返回。

    分类：连接、超时、证书失败、HTTP 非成功、断流 → 换下一路（不降级 TLS）；
    空体、网关 HTML、坏 JSON、超限 → 也换下一路（解析纳入逐源尝试）；
    合法 JSON 但字段/原址/越界等策略错误 → 立即停（换源无意义）。
    耗尽时内容错误优先，否则报网络错误；绝不假报"已是最新"。
    """
    total = float(budget if budget is not None else MANIFEST_BUDGET_SEC)
    started = time.monotonic()
    deadline = started + total

    def remaining() -> float:
        return max(0.0, deadline - time.monotonic())

    # 发现阶段单独计时（不占满整轮），代理失效不反复探测：整轮只 discover 一次
    discover_deadline = time.monotonic() + min(DISCOVERY_BUDGET_SEC, remaining())
    state, info = _run_bounded(lambda: up.discover(deadline=discover_deadline),
                               max(0.1, min(DISCOVERY_BUDGET_SEC, remaining())))
    proxy_info = info if state == "done" and isinstance(info, dict) else {"proxy": None, "via": ""}
    if state != "done":
        logx.log("update.fetch", "代理发现未在预算内完成，按无代理处理", state=state)

    last_net = None
    last_invalid = None
    attempted = []
    for cand in outbound_candidates(url, proxy_info=proxy_info):
        left = remaining()
        if left <= 0.2:
            logx.log("update.fetch", "预算耗尽，停止换源", tried=len(attempted))
            break
        via = cand["via"]
        route_budget = min(stage_budget(via), left)
        attempt = _Attempt()

        def _do(c=cand, t=route_budget, a=attempt):
            return _fetch_once(c["url"], limit=limit, allow_asset=allow_asset,
                               timeout=t, proxy=c["proxy"], attempt=a)

        t0 = time.monotonic()
        state, value = _run_bounded(_do, route_budget)
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        attempted.append(cand["source"])
        if state == "timeout":
            attempt.cancel()           # 关连接，迟到结果丢弃
            last_net = _unavailable("timeout", via=via,
                                    timeoutSec=round(route_budget, 1))
            logx.log("update.fetch", "来源超时，转下一路", via=via,
                     source=cand["source"], ms=elapsed_ms)
            continue
        if state == "saturated":
            last_net = _unavailable("busy", via=via, reason="pending_limit")
            logx.log("update.fetch", "并发占满，停止换源", via=via)
            break
        if state == "error":
            exc = value
            if not isinstance(exc, errors.AppError):
                exc = _unavailable("network", via=via, reason=type(exc).__name__)
            if retryable_network(exc):
                if exc.http == 503:
                    last_net = exc
                else:
                    last_invalid = exc
                logx.log("update.fetch", "来源失败，转下一路", via=via,
                         source=cand["source"], ms=elapsed_ms,
                         stage=(exc.details or {}).get("stage"))
                continue
            logx.log("update.fetch", "策略错误，立即停止", via=via,
                     source=cand["source"], stage=(exc.details or {}).get("stage"))
            raise exc
        # state == "done"：拿到正文（解析由调用方做，解析失败再换源）
        try:
            validate_manifest(value)
        except errors.AppError as exc:
            if retryable_network(exc):
                last_invalid = exc
                logx.log("update.fetch", "正文不合法，转下一路", via=via,
                         source=cand["source"], stage=(exc.details or {}).get("stage"))
                continue
            raise
        if cand["via"] != SOURCE_DIRECT:
            logx.log("update.fetch", "清单已取得", via=via, source=cand["source"],
                     ms=elapsed_ms, bytes=len(value))
        return value

    if last_invalid is not None:
        raise last_invalid
    if last_net is not None:
        details = dict(last_net.details or {})
        details["attempted"] = attempted
        details["via"] = "none"
        raise errors.AppError(last_net.http, last_net.code, last_net.message, details)
    raise _unavailable("no_source", attempted=attempted, via="none")



# ---------------------------------------------------------------- 版本比较

def parse_version(text: str) -> tuple:
    """'2.1.0' → (2,1,0)。非数字分量按 0 处理，不足三位补 0。"""
    parts = []
    for raw in str(text or "").strip().lstrip("vV").split("."):
        m = re.match(r"^(\d+)", raw)
        parts.append(int(m.group(1)) if m else 0)
        if len(parts) >= 3:
            break
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:3])


def compare(a: str, b: str) -> int:
    """a<b 返回 -1，相等 0，a>b 返回 1。按整数分量比较。"""
    pa, pb = parse_version(a), parse_version(b)
    return (pa > pb) - (pa < pb)


# ---------------------------------------------------------------- 清单校验

def validate_manifest(raw: bytes) -> dict:
    """校验清单字段。任何不合规都是 502（不可信），不是 503。"""
    if not raw:
        raise _invalid("empty")
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise _invalid("json")
    if not isinstance(doc, dict):
        raise _invalid("json_type")
    for key in ("version", "url", "sha256", "size"):
        if key not in doc:
            raise _invalid("missing_field", field=key)
    version = str(doc.get("version") or "").strip()
    if not re.fullmatch(r"^\d+\.\d+\.\d+$", version):
        raise _invalid("version_format", got=version)
    sha = str(doc.get("sha256") or "").strip().lower()
    if not _SHA256_RE.match(sha):
        raise _invalid("sha256_format")
    try:
        size = int(doc.get("size"))
    except (TypeError, ValueError):
        raise _invalid("size_format")
    if size <= 0 or size > MAX_ASSET_BYTES:
        raise _invalid("size_range", limit=MAX_ASSET_BYTES)
    url = str(doc.get("url") or "").strip()
    check_url(url)
    min_version = str(doc.get("minVersion") or "").strip()
    if min_version and not re.fullmatch(r"^\d+\.\d+\.\d+$", min_version):
        raise _invalid("minVersion_format", got=min_version)
    return {"version": version, "url": url, "sha256": sha, "size": size,
            "minVersion": min_version, "notes": str(doc.get("notes") or "")[:2000]}


def check(current: str | None = None, manifest_url: str = MANIFEST_URL) -> dict:
    """GET /v2/update/check 的实现。只读：不下载 zip、不写缓存。"""
    current = (current or CURRENT_VERSION).strip()
    url = check_url(manifest_url)
    raw = _fetch_bytes(url, limit=MAX_MANIFEST_BYTES)
    m = validate_manifest(raw)
    has_update = compare(m["version"], current) > 0
    eligible = True
    if has_update and m["minVersion"]:
        # 低于 minVersion：有新版但必须分段升级
        eligible = compare(current, m["minVersion"]) >= 0
    import time as _t
    data = {
        "currentVersion": current,
        "latestVersion": m["version"],
        "hasUpdate": has_update,
        "eligible": eligible if has_update else True,
        "url": m["url"] if has_update else "",
        "sha256": m["sha256"] if has_update else "",
        "size": m["size"] if has_update else 0,
        "notes": m["notes"] if has_update else "",
        "minVersion": m["minVersion"],
        "checkedAt": int(_t.time() * 1000),
    }
    logx.log("update.check", "检查更新", current=current, latest=m["version"],
             hasUpdate=has_update, eligible=data["eligible"])
    return data


def manifest_digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def cache_dir() -> str:
    """下载缓存：用户独占目录，放在数据目录下的 updates/（不入库、不进包）。"""
    from . import paths
    return os.path.join(paths.data_dir(), "updates")
