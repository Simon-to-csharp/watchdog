# -*- coding: utf-8 -*-
# 管什么：两个内置角色（thinking/coding）的配置结构、按键合并语义、按实时目录校验。
# 不管什么：不读 HTTP、不写库、不建会话；目录读取走 models.py，落库由 handlers 调 store。

"""会话角色配置：thinking（思考会话）/ coding（编码会话）。"""

from __future__ import annotations

from . import errors, models

ROLE_KEYS = ("thinking", "coding")


def empty() -> dict:
    return {key: None for key in ROLE_KEYS}


def shaped(raw) -> dict:
    """把库里读到的映射补齐成固定结构（只保留认识的键）。"""
    out = empty()
    if isinstance(raw, dict):
        for key in ROLE_KEYS:
            value = raw.get(key)
            if isinstance(value, dict) and value.get("provider") and value.get("model"):
                entry = {"provider": value["provider"], "model": value["model"]}
                if value.get("reasoningEffort"):
                    entry["reasoningEffort"] = value["reasoningEffort"]
                out[key] = entry
    return out


def _one(key: str, value) -> dict | None:
    """校验单个角色的结构（不查目录）。null/None 表示清空该键。"""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise errors.AppError(400, errors.INVALID_SELECTION,
                              "角色 %s 必须是对象或 null" % key, {"role": key})
    provider = value.get("provider")
    model = value.get("model")
    effort = value.get("reasoningEffort")
    if not isinstance(provider, str) or not provider.strip():
        raise errors.AppError(400, errors.INVALID_SELECTION,
                              "角色 %s 缺少 provider" % key, {"role": key})
    if not isinstance(model, str) or not model.strip():
        raise errors.AppError(400, errors.INVALID_SELECTION,
                              "角色 %s 缺少 model" % key, {"role": key})
    if effort is not None and (not isinstance(effort, str) or not effort.strip()):
        raise errors.AppError(400, errors.INVALID_SELECTION,
                              "角色 %s 的 reasoningEffort 必须是非空字符串或省略" % key,
                              {"role": key})
    out = {"provider": provider.strip(), "model": model.strip()}
    if effort:
        out["reasoningEffort"] = effort.strip()
    return out


def parse_patch(raw) -> dict:
    """解析 PATCH 的 roles 字段：只允许 thinking/coding；未知键 400 INVALID_ROLE。"""
    if raw is None:
        return {key: None for key in ROLE_KEYS}
    if not isinstance(raw, dict):
        raise errors.AppError(400, errors.INVALID_ROLE, "roles 必须是对象", {})
    unknown = [k for k in raw.keys() if k not in ROLE_KEYS]
    if unknown:
        raise errors.AppError(400, errors.INVALID_ROLE,
                              "roles 只接受 thinking 与 coding",
                              {"unknownKeys": sorted(str(k) for k in unknown)})
    return {key: _one(key, raw[key]) for key in raw.keys()}


def merge(current: dict, patch: dict, projected: dict, touched_roles: list | None = None) -> dict:
    """按键合并：省略保留旧值、null 清空、给出 Selection 则按目录校验后写入。"""
    merged = dict(current or {})
    for key, value in patch.items():
        if value is None:
            merged[key] = None
            continue
        merged[key] = models.validate(projected, value, where="角色 %s" % key)
        if touched_roles is not None:
            touched_roles.append(key)
    return shaped(merged)


def selection_of(roles_cfg: dict, role: str) -> dict | None:
    value = (roles_cfg or {}).get(role)
    return dict(value) if isinstance(value, dict) and value.get("provider") else None
