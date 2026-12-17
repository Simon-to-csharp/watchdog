# -*- coding: utf-8 -*-
# 管什么：界面调用本机 v2 API 的薄客户端（urllib），把 {ok,data,error} 解成 Python 值；
#         错误统一成 UiApiError(code,message)，界面只负责显示，不重试、不兜底。
# 不管什么：不做业务判断、不拼 SQL、不直接读库。
"""界面用 HTTP 客户端：只跟本进程里的 127.0.0.1 API 说话。"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

DEFAULT_TIMEOUT = 15

# 2.1.24 §1.3：三个更新动作的超时（秒）。
# - check：后端查单总预算 25 秒（发现 3 + 代理 4 + 直连 4 + 镜像 7×2），留余量给排队与回包；
# - download：后端换源预算 300 秒 + 30 分钟硬顶，界面侧取 1900 秒（覆盖收尾与本地校验余量）；
# - install：交接是本地动作，90 秒足够覆盖"重查清单 + 本地只验 + 起进程"。
# 清理链路仍是 60 秒（maintenance 的活没变）。
UPDATE_CHECK_TIMEOUT = 35
UPDATE_DOWNLOAD_TIMEOUT = 1900
UPDATE_INSTALL_TIMEOUT = 90
CLEANUP_TIMEOUT = 60

# 2.1.24 §1.3：下载/安装用的清单一致性头，格式「版本:小写摘要:十进制长度」。
EXPECTED_HEADER = "X-Update-Expected"


class UiApiError(Exception):
    def __init__(self, code: str, message: str, status: int | None = None):
        super().__init__("%s: %s" % (code, message))
        self.code = code
        self.message = message
        self.status = status


class UiApi:
    def __init__(self, port: int, wb_session_id: str = "watchdog-ui"):
        self.base = "http://127.0.0.1:%d" % int(port)
        self.wb = wb_session_id

    def _call(self, method: str, path: str, body=None, timeout: int = DEFAULT_TIMEOUT,
              headers: dict | None = None):
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        req.add_header("X-Wb-Session-Id", self.wb)
        for name, value in (headers or {}).items():
            if value:
                req.add_header(name, value)
        try:
            # 本机服务显式禁代理（2.1.24 §1.1）：环境变量里的 http_proxy 曾把
            # 127.0.0.1 的请求带走，导致界面连"自己的进程"都连不上。
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
                status = resp.status
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            status = e.code
        except Exception as e:  # noqa: BLE001 - 连不上自己就是进程有问题，要报出来
            raise UiApiError("UI_OFFLINE", "连不上看门狗自身（%s: %s）" % (type(e).__name__, e))
        try:
            payload = json.loads(raw) if raw else {}
        except ValueError:
            raise UiApiError("UI_BAD_JSON", "响应不是 JSON（HTTP %s）" % status, status)
        if payload.get("ok"):
            return payload.get("data")
        err = payload.get("error") or {}
        raise UiApiError(err.get("code") or "UI_ERROR", err.get("message") or "未知错误", status)

    # ---- 具体接口 ----
    def status(self):
        return self._call("GET", "/status")

    def state(self):
        return self._call("GET", "/v2/state")

    def config(self):
        return self._call("GET", "/v2/config")

    def config_patch(self, changes: dict):
        return self._call("PATCH", "/v2/config", changes)

    def workspaces(self, instance_id: str):
        return self._call("GET", "/v2/workspaces?instanceId=%s" % instance_id)

    def sessions(self, instance_id: str, workspace_id: str | None = None):
        q = "/v2/sessions?instanceId=%s" % instance_id
        if workspace_id:
            q += "&workspaceId=%s" % workspace_id
        return self._call("GET", q)

    def handshakes(self):
        return self._call("GET", "/v2/handshakes")

    def session_usage(self, observe: bool = False, instance_id: str | None = None,
                      dsh_session_id: str | None = None):
        """GET /v2/sessions/usage（2.1.17）：会话用量观测摘要。"""
        from urllib.parse import quote
        parts = ["observe=1" if observe else "observe=0"]
        if instance_id:
            parts.append("instanceId=%s" % quote(instance_id))
        if dsh_session_id:
            parts.append("dshSessionId=%s" % quote(dsh_session_id))
        return self._call("GET", "/v2/sessions/usage?" + "&".join(parts), timeout=60)

    def release(self, lease_id: str, generation: int):
        return self._call("POST", "/v2/handshakes/%s/release" % lease_id,
                          {"generation": int(generation)})

    def send(self, body: dict):
        return self._call("POST", "/v2/send", body)

    def connect(self, url: str):
        return self._call("POST", "/v2/connection", {"browserAccessUrl": url}, timeout=30)

    def models(self, instance_id: str | None = None):
        q = "/v2/models"
        if instance_id:
            q += "?instanceId=%s" % instance_id
        return self._call("GET", q, timeout=30)

    def sessions_create(self, body: dict):
        return self._call("POST", "/v2/sessions", body, timeout=60)

    def prompt(self, kind: str = "dsh"):
        """GET /v2/prompts/<kind>：随包教材正文（免会话头，这里仍带头无害）。"""
        return self._call("GET", "/v2/prompts/%s" % kind, timeout=20)

    def cleanup(self, dry_run: bool = False, scopes=None, log_retention_days: int = 7):
        """POST /v2/maintenance/cleanup：清理旧日志/下载缓存/升级备份。"""
        body = {"dryRun": bool(dry_run), "logRetentionDays": int(log_retention_days)}
        if scopes:
            body["scopes"] = list(scopes)
        return self._call("POST", "/v2/maintenance/cleanup", body, timeout=CLEANUP_TIMEOUT)

    def update_check(self):
        """GET /v2/update/check：只读检查（不下载）。"""
        return self._call("GET", "/v2/update/check", timeout=UPDATE_CHECK_TIMEOUT)

    @staticmethod
    def expected_value(data: dict) -> str:
        """由已查清单拼出 X-Update-Expected 的值（版本:小写摘要:十进制长度）。

        三项任一缺失/非法就返回空串——**宁可不发头，也不发一个错的**：
        发错会被服务器判 400，用户看到的是"清单已变化"，比老用法更难判断。
        """
        try:
            version = str((data or {}).get("latestVersion") or "").strip()
            sha = str((data or {}).get("sha256") or "").strip().lower()
            size = int((data or {}).get("size") or 0)
        except (TypeError, ValueError):
            return ""
        if not version or len(sha) != 64 or size <= 0:
            return ""
        return "%s:%s:%d" % (version, sha, size)

    def update_download(self, expected: str | None = None):
        """POST /v2/update/download：下载并校验到本地缓存。

        `expected` 是已查清单的三项串（见 expected_value）；传了就由服务器做一致性约束。
        """
        return self._call("POST", "/v2/update/download", {},
                          timeout=UPDATE_DOWNLOAD_TIMEOUT,
                          headers={EXPECTED_HEADER: expected} if expected else None)

    def update_install(self, expected: str | None = None):
        """POST /v2/update/install：把已校验的包交给本机升级脚本。"""
        return self._call("POST", "/v2/update/install", {},
                          timeout=UPDATE_INSTALL_TIMEOUT,
                          headers={EXPECTED_HEADER: expected} if expected else None)

    def inbox_counts(self):
        st = self.state() or {}
        inbox = st.get("inbox") or {}
        return int(inbox.get("available") or 0), int(inbox.get("claimed") or 0)
