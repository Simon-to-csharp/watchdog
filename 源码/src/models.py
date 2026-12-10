# -*- coding: utf-8 -*-
# 管什么：DSH 模型目录（session/modelCatalog）的取用、投影脱敏、供应商/模型/思考档位查询。
# 不管什么：不做 HTTP 传输（用 dsh_gateway）、不建设会话、不写库、不判断角色配置。

"""模型目录：取一次、投影成对外字段、按 provider/model/effort 查。"""

from __future__ import annotations

from . import errors, logx, store as st

CATALOG_METHOD = "session/modelCatalog"
FAILURE_UNKNOWN = "PROVIDER_UNAVAILABLE"


def _s(value):
    return value if isinstance(value, str) and value.strip() else ""


def _strs(value) -> list:
    if not isinstance(value, list):
        return []
    out = []
    for item in value:
        if isinstance(item, str) and item:
            out.append(item)
    return out


def _failure_code(item) -> str:
    """只给稳定分类，绝不回传上游原文。"""
    code = str(item.get("code") or item.get("providerId") or "").strip().lower()
    if not code:
        return FAILURE_UNKNOWN
    for known in ("unavailable", "auth", "rate-limit", "rate_limit", "timeout",
                  "disabled", "network", "not-found", "not_found"):
        if known in code:
            return FAILURE_UNKNOWN if known in ("not-found", "not_found") else code.upper().replace("-", "_")
    return FAILURE_UNKNOWN


def project(raw, instance_id: str | None = None, observed_at: int | None = None) -> dict:
    """把上游目录投影成契约字段：default / routableProviders / groups / failures。"""
    raw = raw if isinstance(raw, dict) else {}
    default = raw.get("default")
    default_out = None
    if isinstance(default, dict):
        provider = _s(default.get("provider")) or _s(default.get("providerId"))
        model = _s(default.get("model")) or _s(default.get("modelId"))
        if provider and model:
            default_out = {"provider": provider, "model": model}
            effort = _s(default.get("reasoningEffort"))
            if effort:
                default_out["reasoningEffort"] = effort

    groups_out = []
    groups = raw.get("groups")
    for group in (groups if isinstance(groups, list) else []):
        if not isinstance(group, dict):
            continue
        gid = _s(group.get("id"))
        if not gid:
            continue
        models_out = []
        for model in (group.get("models") if isinstance(group.get("models"), list) else []):
            if not isinstance(model, dict):
                continue
            mid = _s(model.get("id"))
            if not mid:
                continue
            reasoning = model.get("reasoning") if isinstance(model.get("reasoning"), dict) else {}
            efforts = []
            for effort in (reasoning.get("efforts") if isinstance(reasoning.get("efforts"), list) else []):
                if not isinstance(effort, dict):
                    continue
                eid = _s(effort.get("id"))
                if not eid:
                    continue
                efforts.append({"id": eid, "name": _s(effort.get("name")) or eid})
            entry = {"id": mid, "name": _s(model.get("name")) or mid,
                     "reasoning": {"efforts": efforts}}
            if _s(reasoning.get("defaultEffort")):
                entry["reasoning"]["defaultEffort"] = _s(reasoning.get("defaultEffort"))
            models_out.append(entry)
        groups_out.append({"id": gid, "name": _s(group.get("name")) or gid,
                           "models": models_out})

    failures_out = []
    seen = set()
    for item in (raw.get("failures") if isinstance(raw.get("failures"), list) else []):
        if not isinstance(item, dict):
            continue
        pid = _s(item.get("id")) or _s(item.get("providerId"))
        if not pid or pid in seen:
            continue
        seen.add(pid)
        failures_out.append({"providerId": pid, "code": _failure_code(item)})

    return {"instanceId": instance_id,
            "observedAt": observed_at if observed_at is not None else st.now_ms(),
            "default": default_out,
            "routableProviders": _strs(raw.get("routableProviders")),
            "groups": groups_out,
            "failures": failures_out}


def _classify(exc: errors.AppError) -> errors.AppError:
    """把上游异常收敛成目录层的稳定错误：方法缺失 501、离线 503、其余 502，正文不外泄。"""
    if exc.http in (503, 501):
        return exc
    upstream = (exc.details or {}).get("upstream") or {}
    text = (str(upstream.get("body") or "") + " " + str(exc.message or "")).lower()
    if "method" in text and ("not found" in text or "not-found" in text or "unknown" in text):
        return errors.AppError(501, errors.CAPABILITY_UNAVAILABLE,
                               "当前 DSH 不支持读取模型目录", {"method": CATALOG_METHOD})
    return errors.AppError(502, errors.CATALOG_UNAVAILABLE,
                           "读取 DSH 模型目录失败", {"method": CATALOG_METHOD})


def fetch(gw, instance_id: str | None = None) -> dict:
    """调一次目录并投影。失败抛 AppError（501/503/502）。"""
    try:
        raw = gw.rpc(CATALOG_METHOD, {})
    except errors.AppError as exc:
        logx.log("models.fetch.fail", level="WARN", instanceId=instance_id,
                 code=exc.code, status=exc.http)
        raise _classify(exc)
    result = project(raw, instance_id=instance_id)
    if not result["groups"] and not result["failures"]:
        raise errors.AppError(502, errors.CATALOG_UNAVAILABLE,
                              "DSH 返回的模型目录为空或不认识",
                              {"method": CATALOG_METHOD})
    logx.log("models.fetch", instanceId=instance_id,
             count=len(result["groups"]), candidateCount=len(result["failures"]))
    return result


def find_model(projected: dict, provider: str, model: str):
    """按供应商 + 模型 ID 找模型条目，找不到返回 None。"""
    for group in projected.get("groups") or []:
        if group.get("id") != provider:
            continue
        for entry in group.get("models") or []:
            if entry.get("id") == model:
                return entry
        return None
    return None


def provider_unreadable(projected: dict, provider: str) -> bool:
    for item in projected.get("failures") or []:
        if item.get("providerId") == provider:
            return True
    return False


def efforts_of(entry) -> list:
    if not isinstance(entry, dict):
        return []
    reasoning = entry.get("reasoning") or {}
    return [e.get("id") for e in (reasoning.get("efforts") or []) if e.get("id")]


def validate(projected: dict, selection: dict, where: str = "selection") -> dict:
    """校验一个 Selection 是否存在于当前目录。通过返回规范化后的 dict，否则抛 AppError。"""
    provider = selection.get("provider")
    model = selection.get("model")
    effort = selection.get("reasoningEffort")
    if provider_unreadable(projected, provider):
        raise errors.AppError(503, errors.CATALOG_UNAVAILABLE,
                              "供应商目录当前读不到，无法校验 %s" % where,
                              {"providerId": provider})
    entry = find_model(projected, provider, model)
    if entry is None:
        raise errors.AppError(400, errors.INVALID_SELECTION,
                              "%s 的模型不在当前目录里" % where,
                              {"providerId": provider, "modelId": model})
    if effort:
        efforts = efforts_of(entry)
        if not efforts:
            raise errors.AppError(400, errors.INVALID_SELECTION,
                                  "%s 指定的模型没有思考档位" % where,
                                  {"providerId": provider, "modelId": model})
        if effort not in efforts:
            raise errors.AppError(400, errors.INVALID_SELECTION,
                                  "%s 的思考档位不在该模型可选范围内" % where,
                                  {"providerId": provider, "modelId": model,
                                   "efforts": efforts})
        out = {"provider": provider, "model": model, "reasoningEffort": effort}
    else:
        out = {"provider": provider, "model": model}
    return out


def resolve_default(projected: dict) -> dict | None:
    default = projected.get("default")
    return dict(default) if isinstance(default, dict) else None
