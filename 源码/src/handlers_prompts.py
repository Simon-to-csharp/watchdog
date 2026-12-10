# -*- coding: utf-8 -*-
# 管什么：2.0.9 新增接口的入参校验与响应组装（prompt 两个接口）。
# 不管什么：不读文件正文（prompts.py 负责）、不做路由匹配与鉴权（server 按 routes 声明执行）。
"""2.0.9 新增处理器。"""

from __future__ import annotations

from . import errors, prompts, service


def _dsh_connected(store) -> bool:
    try:
        dsh = service.dsh_status(store) or {}
    except errors.AppError:
        return False
    except Exception:  # noqa: BLE001 状态取不到就当未连接，本接口本身不该因此失败
        return False
    return (dsh.get("state") or "") in ("connected", "ok")


def _prompt(ctx, kind: str):
    store = ctx["store"]
    dsh = {}
    try:
        dsh = service.dsh_status(store) or {}
    except Exception:  # noqa: BLE001
        dsh = {}
    data = prompts.render(kind,
                          version=ctx.get("version") or "",
                          protocol_version="2",
                          port=int(ctx.get("port") or 0),
                          instance_id=dsh.get("instanceId"),
                          dsh_connected=(dsh.get("state") or "") in ("connected", "ok"))
    return 200, data


def h_prompt_dsh(ctx, params, query, body):
    return _prompt(ctx, "dsh")


def h_prompt_workbuddy(ctx, params, query, body):
    return _prompt(ctx, "workbuddy")


HANDLERS = {
    "h_prompt_dsh": h_prompt_dsh,
    "h_prompt_workbuddy": h_prompt_workbuddy,
}
