# -*- coding: utf-8 -*-
"""出口代理探测（2.1.3）。

下载更新包时的出站优先级：
1. 环境变量代理（HTTPS_PROXY / https_proxy / HTTP_PROXY / http_proxy）
2. Windows 系统代理（HKCU\\...\\Internet Settings 的 ProxyEnable / ProxyServer）
3. 本机常见代理端口（只探 127.0.0.1:7897、127.0.0.1:7890，不扫范围）
4. 都不通 → 交给镜像回退

安全约束（本模块是安全边界，不是便利函数）：
- 只接受 **本机回环** 的代理地址（127.0.0.1 / localhost / ::1）。用户配置里指向
  外网的代理一律忽略——否则等于把本机流量交给一个"配置里的任意主机"。
- 只接受 http/https 代理协议与合法端口，不接受带用户信息的代理 URL。
- 代理只影响**出站连接**，不参与任何校验：证书链、主机名、sha256、size 全部照旧。

`via` 取值用于错误详情与日志：env / system / local / mirror / direct。
"""

from __future__ import annotations

import os
import re
import socket
import time
import urllib.parse
import urllib.request

# 只探这两个固定端口：Clash 默认 7897（Verge）/ 7890（Clash for Windows）
LOCAL_PROXY_PORTS = (7897, 7890)
LOCAL_PROXY_HOSTS = ("127.0.0.1", "localhost")
# 回环地址白名单（含 IPv6 回环）
LOOPBACK = ("127.0.0.1", "localhost", "::1", "0:0:0:0:0:0:0:1")
CONNECT_TIMEOUT_SEC = 1.0

_ENV_KEYS = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")


def _normalize(raw: str) -> str | None:
    """把各种写法归一成 http://host:port，并强制回环限制。不合规返回 None。"""
    text = (raw or "").strip()
    if not text:
        return None
    if "://" not in text:
        text = "http://" + text
    try:
        parts = urllib.parse.urlsplit(text)
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https"):
        return None
    if parts.username or parts.password:
        # 代理 URL 里带凭据：不接受（也可能被用来掩盖真实目标）
        return None
    host = (parts.hostname or "").lower()
    if host not in LOOPBACK:
        # 关键限制：只允许本机代理。用户机上的任意 ProxyServer 不采用。
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    if port is None or not (1 <= port <= 65535):
        return None
    return "http://%s:%d" % (host, port)


def _probe_port(host: str, port: int) -> bool:
    """TCP 连一下，1 秒超时。只判断"有没有东西在听"，不发任何业务数据。"""
    try:
        with socket.create_connection((host, port), timeout=CONNECT_TIMEOUT_SEC):
            return True
    except OSError:
        return False


def _read_system_proxy() -> str | None:
    """读 Windows 系统代理。非 Windows 或读不到返回 None。"""
    if os.name != "nt":
        return None
    try:
        import winreg
    except ImportError:
        return None
    try:
        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings")
    except OSError:
        return None
    try:
        try:
            enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
        except OSError:
            return None
        if int(enabled or 0) != 1:
            return None
        try:
            server, _ = winreg.QueryValueEx(key, "ProxyServer")
        except OSError:
            return None
    finally:
        try:
            winreg.CloseKey(key)
        except OSError:
            pass
    if not isinstance(server, str):
        return None
    # 系统代理可能是 "host:port" 或 "http=h:p;https=h:p"；取 https 段优先
    text = server.strip()
    if "=" in text:
        chosen = None
        for chunk in text.split(";"):
            if "=" not in chunk:
                continue
            scheme, value = chunk.split("=", 1)
            if scheme.strip().lower() in ("https", "http"):
                candidate = value.strip()
                if candidate:
                    chosen = candidate
                    if scheme.strip().lower() == "https":
                        break
        text = chosen or ""
    if not re.fullmatch(r"[^\s:]+:\d{1,5}", text):
        return None
    return _normalize(text)


def discover(deadline: float | None = None) -> dict:
    """返回 {proxy, via, candidates, discoveredInMs?}。

    proxy 为 None 表示没有可用代理（调用方应转而走镜像）。
    via 标明来路，便于错误详情与日志排错。

    2.1.24：可选 `deadline` 是**单调时钟**绝对时刻（time.monotonic() 基准）。
    发现阶段（2.1.24 §1.2）预算 ≤3 秒；到点后不再做新的端口探测，已经收集到的
    候选照常返回——绝不因为探测超时就把「本来可用的代理」判成没有。
    旧调用方不传参数，行为与 2.1.23 完全一致。
    """
    candidates = []
    # 1) 环境变量（纯字符串解析，不产生网络行为，不受 deadline 影响）
    for key in _ENV_KEYS:
        value = os.environ.get(key)
        if not value:
            continue
        norm = _normalize(value)
        if norm:
            candidates.append(("env", norm, key))
            break
    # 2) 系统代理（读注册表，不产生网络行为）
    sys_proxy = _read_system_proxy()
    if sys_proxy:
        candidates.append(("system", sys_proxy, "registry"))
    # 3) 本机常见端口（TCP 探测：受 deadline 约束）
    for port in LOCAL_PROXY_PORTS:
        if deadline is not None and time.monotonic() >= deadline:
            break
        if _probe_port("127.0.0.1", port):
            candidates.append(("local", "http://127.0.0.1:%d" % port, "probe"))
            break

    if not candidates:
        return {"proxy": None, "via": "", "candidates": []}
    via, proxy, origin = candidates[0]
    return {"proxy": proxy, "via": via, "origin": origin,
            "candidates": [{"via": v, "proxy": p, "origin": o} for v, p, o in candidates]}


class _NoBypassProxyHandler(urllib.request.ProxyHandler):
    """强制走代理的 ProxyHandler。

    为什么需要：urllib 在 `proxy_bypass()` 返回真时会**静默跳过**代理（Windows 上
    默认对本机/内网地址 bypass）。那会让"用了代理"这件事变成假象——
    via 标成 system 但实际是直连，排错时会被误导。
    这里把 bypass 判定固定为 False，只在本类实例存活期间生效，用完即恢复，
    不影响进程内其他 urllib 调用。
    """

    def __init__(self, proxies: dict):
        super().__init__(proxies)
        self._orig_bypass = None

    def _install(self):
        if self._orig_bypass is None:
            self._orig_bypass = urllib.request.proxy_bypass

            def _never(host):
                return False

            urllib.request.proxy_bypass = _never

    def _restore(self):
        if self._orig_bypass is not None:
            urllib.request.proxy_bypass = self._orig_bypass
            self._orig_bypass = None

    def proxy_open(self, req, proxy, type):
        self._install()
        try:
            return super().proxy_open(req, proxy, type)
        finally:
            self._restore()


def apply_to_opener(proxy: str | None):
    """构造 urllib opener 的 ProxyHandler。proxy=None 表示不使用代理。

    注意：这里只设置 proxy；TLS 校验由调用方的 HTTPSHandler 负责，绝不在此放宽。
    """
    if not proxy:
        return urllib.request.ProxyHandler({})
    return _NoBypassProxyHandler({"http": proxy, "https": proxy})
