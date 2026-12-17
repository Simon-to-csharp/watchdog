# -*- coding: utf-8 -*-
# 管什么：DSH 网关连接（地址发现、用本机 token 链接换 cookie、POST /api/{method} 信封）与错误归类；
#         封装 session/state、session/events、session/prompt、session/create、session/list 的原始调用。
# 不管什么：不做分页策略、不配对轮次、不落库、不判断任务完成。
"""DSH 网关客户端。信封固定 {type:"client-request", rpcId, method, payload:{args}}。"""

from __future__ import annotations

import errno
import ipaddress
import json
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from . import errors, logx, paths

DEFAULT_TIMEOUT = 25


SESSION_NOT_FOUND_CODE = "session/not-found"


def new_rpc_id(prefix: str = "wd") -> str:
    """外层 rpcId：标识这一次 RPC 调用（与 session/prompt 的 requestId 分开生成）。"""
    return "%s-%s" % (prefix, uuid.uuid4().hex[:16])


def normalize_base(base_url: str) -> str:
    base = (base_url or "").strip().rstrip("/")
    if not base:
        return ""
    if not base.startswith("http://") and not base.startswith("https://"):
        base = "http://" + base
    return base

_ALLOWED_SCHEMES = ("http", "https")
_HOST_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?$")

_NET_KIND_MESSAGES = {
    "dns": "连不上 DSH：主机名解析失败（DNS 查不到这个地址）",
    "refused": "连不上 DSH：端口没有在监听（连接被拒绝）",
    "timeout": "连不上 DSH：连接超时",
    "other": "连不上 DSH：网络不可用",
}


def classify_net_error(exc: BaseException) -> str:
    """把连接层异常归成 dns / refused / timeout / other。只看类型与 errno，不读异常文本。"""
    reason = exc
    if isinstance(exc, urllib.error.URLError) and getattr(exc, "reason", None) is not None:
        reason = exc.reason
    if isinstance(reason, (socket.gaierror, socket.herror)):
        return "dns"
    if isinstance(reason, (socket.timeout, TimeoutError)):
        return "timeout"
    if isinstance(reason, ConnectionRefusedError) or getattr(reason, "errno", None) in (
            errno.ECONNREFUSED, 10061):          # 10061 = WSAECONNREFUSED（Windows）
        return "refused"
    name = type(reason).__name__.lower()
    if "timeout" in name or "timedout" in name:
        return "timeout"
    if "refused" in name:
        return "refused"
    if "dns" in name or "resolution" in name or "getaddrinfo" in name:
        return "dns"
    return "other"


def offline_error(exc: BaseException, **details) -> "errors.AppError":
    """构造 503 DSH_OFFLINE：固定话术 + details.network。绝不带异常原文，也不带请求 URL。"""
    kind = classify_net_error(exc)
    body = {"network": kind}
    for k, v in details.items():
        if v:
            body[k] = v
    return errors.AppError(503, errors.DSH_OFFLINE, _NET_KIND_MESSAGES[kind], body)


def _host_ok(host: str) -> bool:
    """主机名认得出来才算合法：IP 字面量、localhost，或带点的域名。"""
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    if host.lower() == "localhost":
        return True
    if "." not in host:                     # not-a-url / abc 这种裸词按非法处理
        return False
    return bool(_HOST_RE.match(host))


def parse_access_url(raw: str) -> "tuple[str, str]":
    """校验「浏览器访问」链接，返回 (完整请求 URL, 只含 scheme/host/port 的 base)。只做字符串判断，不联网。

    校验项：非空、无空白字符、scheme 只能 http/https、主机名非空且认得出来、端口为 1..65535 的整数。
    任何一项失败抛 400 INVALID_REQUEST，消息是中文人话，且不回显 URL 原文（可能带 ?token=）。
    """
    url = (raw or "").strip()
    if not url:
        raise errors.invalid("browserAccessUrl 不能为空")
    if re.search(r"\s", url):
        raise errors.invalid("browserAccessUrl 不能包含空白字符")
    if "://" not in url:
        url = "http://" + url                # 用户常只粘 127.0.0.1:10119/?token=…
    split = urllib.parse.urlsplit(url)
    scheme = (split.scheme or "").lower()
    if scheme not in _ALLOWED_SCHEMES:
        raise errors.invalid("browserAccessUrl 只支持 http:// 或 https:// 地址")
    host = split.hostname or ""
    if not host:
        raise errors.invalid("browserAccessUrl 里没有主机名")
    try:
        port = split.port
    except ValueError:                        # urlsplit 对非数字/越界端口抛裸 ValueError
        raise errors.invalid("browserAccessUrl 的端口不合法（必须是 1..65535 的整数）")
    if port is not None and not 1 <= port <= 65535:
        raise errors.invalid("browserAccessUrl 的端口不合法（必须是 1..65535 的整数）")
    if not _host_ok(host):
        raise errors.invalid("browserAccessUrl 的主机名不合法（既不是 IP，也不是域名）")
    hostpart = "[%s]" % host if ":" in host else host
    base = "%s://%s" % (scheme, hostpart if port is None else "%s:%d" % (hostpart, port))
    return url, base


# 控制类 RPC（cancel/rename）的错因归类：只认显式未知方法、标题非法两类，其余原样上抛
_UNKNOWN_METHOD_HINTS = ("unknown-method", "unknown_method", "method-not-found",
                         "method_not_found", "not-implemented", "not_implemented")
_TITLE_INVALID_HINTS = ("title-invalid", "title_invalid", "invalid-title")


def _err_hints(err: "errors.AppError") -> str:
    """把上游 code/message 拼成小写串做子串判断（不用自由文本进响应）。"""
    up = (err.details or {}).get("upstream") or {}
    parts = [err.code or "", err.message or ""]
    if isinstance(up, dict):
        parts.extend([str(up.get("code") or ""), str(up.get("message") or "")])
    else:
        parts.append(str(up))
    return " ".join(parts).lower()


_MODEL_UNAVAILABLE_HINTS = ("model-unavailable", "model_unavailable", "model-not-found",
                          "model_not_found", "provider-unavailable", "provider_not_found")


def _map_select_error(err: "errors.AppError") -> "errors.AppError":
    """选型失败分类（规格 Q13）：方法缺失→501；模型/供应商不可用→502 SELECT_REJECTED；其余原样。"""
    hints = _err_hints(err)
    if any(h in hints for h in _UNKNOWN_METHOD_HINTS):
        return errors.AppError(501, errors.CAPABILITY_UNAVAILABLE,
                               "当前 DSH 不支持会话选型", {"upstream": err.details.get("upstream")})
    if err.http == 404 or any(h in hints for h in _MODEL_UNAVAILABLE_HINTS):
        return errors.AppError(502, errors.SELECT_REJECTED,
                               "DSH 拒绝了这次选型（模型或供应商不可用）",
                               {"upstream": err.details.get("upstream")})
    return err


def _map_control_error(err: "errors.AppError") -> "errors.AppError":
    """控制操作的错因分类（规格 Q3/Q11）：未知方法→501；标题非法→400；其余原样。"""
    hints = _err_hints(err)
    if any(h in hints for h in _UNKNOWN_METHOD_HINTS):
        return errors.AppError(501, errors.CAPABILITY_UNAVAILABLE,
                               "DSH 不支持该控制方法", {"upstream": err.details.get("upstream")})
    if any(h in hints for h in _TITLE_INVALID_HINTS):
        return errors.invalid("标题不合法（DSH 拒绝）", upstream=err.details.get("upstream"))
    return err


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """不跟随重定向：DSH 用 303 下发 cookie，跟随后就取不到了（v1 踩过的坑）。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401,ANN001
        return None


class DshGateway:
    """一个 DSH 实例的 HTTP 客户端。cookie 属于当前 DSH 进程，重启即失效。"""

    def __init__(self, base_url: str = "", cookie: str = "", timeout: int = DEFAULT_TIMEOUT):
        self.base_url = normalize_base(base_url)
        self.cookie = (cookie or "").strip()
        self.timeout = timeout
        self.last_call = None  # {method, rpcId, at, ms}

    # ---------- 连接 ----------

    @classmethod
    def from_prefs(cls, cookie: str = "", timeout: int = DEFAULT_TIMEOUT) -> "DshGateway":
        port = paths.dsh_port()
        if not port:
            raise errors.AppError(503, errors.DSH_UNCONFIGURED,
                                 "DSH 端口未固定（desktop-preferences.port 为 0 或缺失）",
                                 {"home": paths.dsh_home()})
        return cls("http://127.0.0.1:%d" % port, cookie=cookie, timeout=timeout)

    def login(self, browser_access_url: str, timeout: int = 15) -> str:
        """用 DSH「浏览器访问」给的带 token 链接换 dsh-auth-* cookie。返回值不回显 token。

        2.0.6：地址合法性在发起任何网络请求之前校验；非法一律 400 INVALID_REQUEST，
        网络不通才 503 DSH_OFFLINE，且只给固定话术 + details.network，不带异常原文与查询串。
        """
        url, base = parse_access_url(browser_access_url)
        req = urllib.request.Request(url, method="GET")
        # 关键：不能自动跟随 303。Set-Cookie 在第一次 303 响应里，跟随后第二个请求没凭据会被判 401。
        opener = urllib.request.build_opener(_NoRedirect)
        try:
            with opener.open(req, timeout=timeout) as resp:
                headers = resp.headers
                status = resp.status
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308):
                headers, status = e.headers, e.code      # 303 是正常路径，Cookie 就在这个响应头里
            elif e.code == 401:
                raise errors.AppError(503, errors.DSH_AUTH_REQUIRED,
                                      "登录失败：HTTP 401（token 属于旧进程或已过期）",
                                      {"http": 401})
            else:
                raise errors.AppError(503, errors.DSH_AUTH_REQUIRED,
                                      "登录失败：HTTP %s（端口或地址不对）" % e.code,
                                      {"http": e.code})
        except Exception as e:  # noqa: BLE001 - 连接层异常归为离线；原文只进日志，不进响应
            err = offline_error(e)
            logx.log("dsh.login.offline", "登录连接失败",
                     network=err.details.get("network"), errType=type(e).__name__)
            raise err
        cookies = headers.get_all("Set-Cookie") or []
        auth = next((c for c in cookies if c.lower().startswith("dsh-auth-")), None)
        if not auth:
            raise errors.AppError(503, errors.DSH_AUTH_REQUIRED,
                                  "登录响应没有 dsh-auth-* cookie（HTTP %s）" % status,
                                  {"http": status, "setCookieCount": len(cookies)})
        self.base_url = base          # 只有登录成功才把地址改到这次粘贴的主机
        self.cookie = auth.split(";")[0].strip()
        logx.log("dsh.login", "登录成功", base=self.base_url, cookieLen=len(self.cookie))
        return self.cookie

    # ---------- 底层 RPC ----------

    def rpc(self, method: str, args: dict, timeout: int | None = None,
            rpc_id: str | None = None) -> dict:
        """调用一个 DSH RPC。成功返回 result.value；失败抛 AppError（保留上游原始错误）。

        rpc_id 可由调用方给出（需要在发请求前就落库信封 id 的场景）。
        """
        if not self.base_url:
            raise errors.AppError(503, errors.DSH_UNCONFIGURED, "DSH 地址未配置", {})
        rpc_id = rpc_id or new_rpc_id()
        url = "%s/api/%s" % (self.base_url, method)
        body = json.dumps({
            "type": "client-request",
            "rpcId": rpc_id,
            "method": method,
            "payload": {"args": args or {}},
        }).encode("utf-8")
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "content-type": "application/json",
            "cookie": self.cookie,
        })
        tmo = timeout or self.timeout
        started = time.time()
        try:
            with urllib.request.urlopen(req, timeout=tmo) as resp:
                raw = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "replace")[:1000]
            except Exception:  # noqa: BLE001
                pass
            self._record(method, rpc_id, started)
            if e.code == 401:
                raise errors.AppError(503, errors.DSH_AUTH_REQUIRED,
                                      "DSH 登录已失效（HTTP 401）", {"http": 401})
            raise errors.AppError(502, errors.DSH_REJECTED,
                                  "DSH 返回 HTTP %s" % e.code,
                                  {"upstream": {"http": e.code, "body": detail}})
        except Exception as e:  # noqa: BLE001 - 连接层异常视为离线；原文只进日志，不进响应
            self._record(method, rpc_id, started)
            err = offline_error(e, base=self.base_url)
            logx.log("dsh.rpc.offline", "RPC 连接失败", method=method,
                     network=err.details.get("network"), errType=type(e).__name__)
            raise err
        self._record(method, rpc_id, started)
        try:
            data = json.loads(raw)
        except ValueError:
            raise errors.AppError(502, errors.DSH_PROTOCOL_ERROR,
                                  "DSH 响应不是 JSON", {"head": raw[:300]})
        result = data.get("result") if isinstance(data, dict) else None
        if not isinstance(result, dict):
            raise errors.AppError(502, errors.DSH_PROTOCOL_ERROR,
                                  "DSH 响应缺少 result", {"head": raw[:300]})
        if not result.get("ok"):
            err = result.get("error") or {}
            # 规格 §4：只有上游明确回 session/not-found 才算会话失效，映射成 404；
            # 其余错误原样透传（D3：不在这里枚举"哪些错算上下文满"之类）。
            if err.get("code") == SESSION_NOT_FOUND_CODE:
                raise errors.AppError(404, errors.SESSION_NOT_FOUND,
                                      err.get("message") or "DSH 会话不存在",
                                      {"upstream": err})
            raise errors.AppError(502, errors.DSH_REJECTED,
                                  err.get("message") or err.get("code") or "DSH 拒绝",
                                  {"upstream": err})
        return result.get("value")

    def _record(self, method: str, rpc_id: str, started: float) -> None:
        self.last_call = {"method": method, "rpcId": rpc_id, "at": int(time.time() * 1000),
                          "ms": int((time.time() - started) * 1000)}

    # ---------- 封装 ----------

    def session_state(self, session_id: str, timeout: float | None = None) -> dict:
        """session/state 必须把 sessionId 包进 request（文档缺口第 1 条）。"""
        if not session_id:
            raise errors.invalid("dshSessionId 不能为空")
        return self.rpc("session/state", {"request": {"sessionId": session_id}},
                        timeout=timeout or 15)

    def session_events(self, session_id: str, max_messages: int | None = None,
                       before_seq: int | None = None, through_seq: int | None = None,
                       turn_window: int | None = None, timeout: float | None = None) -> dict:
        """session/events 的 address 必须显式给（文档缺口第 2 条）；未填的可选参数直接省略。"""
        if not session_id:
            raise errors.invalid("dshSessionId 不能为空")
        req = {"address": {"kind": "session", "sessionId": session_id}}
        if max_messages is not None:
            req["maxMessages"] = int(max_messages)
        if before_seq is not None:
            req["beforeSeq"] = int(before_seq)
        if through_seq is not None:
            req["throughSeq"] = int(through_seq)
        if turn_window is not None:
            req["turnWindow"] = int(turn_window)
        return self.rpc("session/events", {"request": req}, timeout=timeout or 30)

    def session_prompt(self, session_id: str, text: str, request_id: str | None = None,
                       mode: str = "queue", envelope_rpc_id: str | None = None) -> dict:
        """投递一段用户输入。requestId 是这次输入的标识，会出现在 user/message.source.rpcId。"""
        if not session_id:
            raise errors.invalid("dshSessionId 不能为空")
        if not isinstance(text, str) or not text.strip():
            raise errors.invalid("text 不能为空")
        req_id = request_id or ("wd-req-%s" % uuid.uuid4().hex[:16])
        args = {"request": {"requestId": req_id, "sessionId": session_id, "mode": mode,
                            "content": [{"type": "text", "text": text}]}}
        value = self.rpc("session/prompt", args, timeout=30, rpc_id=envelope_rpc_id)
        return {"requestId": req_id, "rpcId": (self.last_call or {}).get("rpcId"),
                "accepted": bool((value or {}).get("accepted")), "raw": value}

    def session_create(self, workspace_id: str, session_id: str | None = None) -> dict:
        """session/create：可指定 sessionId（上游支持预留，lib/index.js:28364）。"""
        if not workspace_id:
            raise errors.invalid("workspaceId 不能为空")
        request = {"workspaceId": workspace_id}
        if session_id:
            request["sessionId"] = session_id
        return self.rpc("session/create", {"request": request}, timeout=40)

    def model_catalog(self) -> dict:
        """session/modelCatalog：空参裸传 {}（typert 端点，包 request 会 arguments-invalid）。"""
        value = self.rpc("session/modelCatalog", {}, timeout=30)
        return value if isinstance(value, dict) else {}

    def select_model(self, session_id: str, provider: str, model: str,
                     reasoning_effort: str | None = None) -> dict:
        """session/selectModel：args 要 {"request":{sessionId,provider,model,reasoningEffort?}}。

        回 {selected:{...}}。注意上游内部会异步 agentDefaultModel.saveSelection——
        派活会覆盖 DSH 默认模型，所以调用方必须采样前后默认值。
        """
        if not session_id:
            raise errors.invalid("dshSessionId 不能为空")
        if not provider or not model:
            raise errors.invalid("provider 与 model 不能为空")
        request = {"sessionId": session_id, "provider": provider, "model": model}
        if reasoning_effort:
            request["reasoningEffort"] = reasoning_effort
        try:
            value = self.rpc("session/selectModel", {"request": request}, timeout=30)
        except errors.AppError as e:
            raise _map_select_error(e)
        value = value if isinstance(value, dict) else {}
        selected = value.get("selected")
        return {"selected": selected if isinstance(selected, dict) else {},
                "upstream": value}

    def session_list(self) -> list:
        """session/list 的参数名是 _request（文档缺口第 4 条）。"""
        value = self.rpc("session/list", {"_request": {}}, timeout=20)
        return list((value or {}).get("items") or [])

    def session_cancel(self, session_id: str) -> dict:
        """session/cancel：取消当前运行中的一轮。args 形状 {"request":{"sessionId":SID}}。

        上游回 {accepted:true}。显式未知方法 → 501 CAPABILITY_UNAVAILABLE（规格 Q3）。
        """
        if not session_id:
            raise errors.invalid("dshSessionId 不能为空")
        try:
            value = self.rpc("session/cancel", {"request": {"sessionId": session_id}}, timeout=20)
        except errors.AppError as e:
            raise _map_control_error(e)
        return {"accepted": bool((value or {}).get("accepted")),
                "upstream": value if isinstance(value, dict) else {},
                "rpcId": (self.last_call or {}).get("rpcId")}

    def session_rename(self, session_id: str, title: str,
                       timeout: float | None = None) -> dict:
        """session/rename：改会话标题。args {"request":{"sessionId":SID,"title":T}}。

        上游回 {title,seq}；标题非法时上游 code=session/title-invalid → 400（规格 Q11）。

        2.1.24 §2.4：`timeout` 可调。**手工改名不传 → 默认 20 秒不变**；
        自动改名（建会话后尽力改）由调用方传很小上限（2 秒），它自己负责
        「超时不重试、只记日志」，这里只如实把超时抛上去。
        """
        if not session_id:
            raise errors.invalid("dshSessionId 不能为空")
        if not isinstance(title, str) or not title.strip():
            raise errors.invalid("title 不能为空")
        wait = 20 if timeout is None else max(0.2, float(timeout))
        try:
            value = self.rpc("session/rename",
                             {"request": {"sessionId": session_id, "title": title}},
                             timeout=wait)
        except errors.AppError as e:
            raise _map_control_error(e)
        value = value if isinstance(value, dict) else {}
        return {"title": value.get("title") or title, "seq": value.get("seq"),
                "upstream": value}

    def capabilities(self) -> dict:
        """探测 state / events 是否可用，用于 /v2/connection 的 capabilities。"""
        caps = {"state": False, "events": False}
        try:
            self.session_list()
        except errors.AppError:
            return caps
        try:
            sid = self.__probe_session_id()
            if sid:
                self.session_state(sid)
                caps["state"] = True
                ev = self.session_events(sid, max_messages=1)
                caps["events"] = isinstance(ev, dict) and "records" in ev
        except errors.AppError:
            pass
        return caps

    def __probe_session_id(self) -> str:
        for it in self.session_list():
            sid = it.get("sessionId")
            if sid:
                return sid
        return ""
