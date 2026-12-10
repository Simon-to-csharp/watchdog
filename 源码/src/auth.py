# -*- coding: utf-8 -*-
# 管什么：DSH 登录 cookie 的落盘与读取（%LOCALAPPDATA%\DSHWatchdog\auth.json），登录换 cookie。
# 不管什么：不判断 cookie 是否有效、不做 RPC、不打印 cookie 内容（只记长度）。
"""登录凭据存储。cookie 绑 DSH 进程，进程重启后失效，必须重新走 /v2/connection。"""

from __future__ import annotations

import json
import os
import time

from . import errors, logx, paths

AUTH_FILE = "auth.json"


def auth_path() -> str:
    return os.path.join(paths.data_dir(), AUTH_FILE)


def load() -> dict:
    p = auth_path()
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save(base_url: str, cookie: str) -> dict:
    cookie = (cookie or "").strip()
    if not cookie:
        raise errors.invalid("cookie 不能为空")
    paths.ensure_data_dirs()
    data = {"baseUrl": base_url, "cookie": cookie, "savedAt": int(time.time() * 1000)}
    p = auth_path()
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, p)
    logx.log("auth.save", "登录凭据已保存", base=base_url, cookieLen=len(cookie))
    return data


def clear() -> None:
    try:
        os.remove(auth_path())
    except OSError:
        pass


def cookie() -> str:
    return (load().get("cookie") or "").strip()


def login(gw, browser_access_url: str) -> str:
    """用 DSH「浏览器访问」的带 token 链接换 cookie，并保存。"""
    cookie_value = gw.login(browser_access_url)
    save(gw.base_url, cookie_value)
    return cookie_value
