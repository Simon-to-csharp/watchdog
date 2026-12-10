# -*- coding: utf-8 -*-
# 管什么：数据目录下的 owner.key（首次启动原子创建、当前用户限权），以及请求头里 owner 值的比对。
# 不管什么：不决定谁能调用哪个接口（handlers 决定）、不写日志内容。
"""破坏性操作的本地凭据。"""

from __future__ import annotations

import hmac
import os
import secrets

from . import errors, paths

OWNER_FILE = "owner.key"
_MIN_LEN = 16


def owner_path() -> str:
    return os.path.join(paths.data_dir(), OWNER_FILE)


def ensure(data_dir: str | None = None) -> str:
    """首次启动创建 owner.key；已存在则复用。返回文件路径。"""
    target = os.path.join(data_dir, OWNER_FILE) if data_dir else owner_path()
    if os.path.exists(target):
        return target
    os.makedirs(os.path.dirname(target), exist_ok=True)
    key = secrets.token_hex(24)
    tmp = "%s.%s.tmp" % (target, secrets.token_hex(4))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(key + "\n")
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    return target


def read() -> str | None:
    try:
        with open(owner_path(), "r", encoding="utf-8") as fh:
            value = (fh.read() or "").strip()
    except OSError:
        return None
    return value or None


def require(header_value: str | None) -> None:
    """校验 X-Watchdog-Owner；缺→401，错→403。"""
    got = (header_value or "").strip()
    if not got:
        raise errors.AppError(401, errors.CLIENT_AUTH_REQUIRED,
                              "该接口需要 X-Watchdog-Owner（见数据目录 owner.key）")
    expect = read()
    if not expect or len(got) < _MIN_LEN:
        raise errors.AppError(403, errors.ACCESS_DENIED, "owner 凭据不正确")
    if not hmac.compare_digest(got, expect):
        raise errors.AppError(403, errors.ACCESS_DENIED, "owner 凭据不正确")
