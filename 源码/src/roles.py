# -*- coding: utf-8 -*-
# 管什么：三个内置角色（thinking/coding/testing）的配置结构、按键合并语义、按实时目录校验，
#        以及「持久化原始映射」与「对外有效映射」的区分（2.1.23 #3）。
# 不管什么：不读 HTTP、不写库、不建会话；目录读取走 models.py，落库由 handlers 调 store。
"""会话角色配置：thinking（思考会话）/ coding（编码会话）/ testing（测试）。

2.1.23 #3：新增第三角色 testing，与另两角色平级。
关键区分（契约 ROLE-1~5）：
  - **持久化原始映射**：库里 config.roles_json 的原样内容，可能只有两个键、可能 testing:null。
  - **有效映射**：持久化映射 + 「缺 testing 键」时内存补默认后的结果，GET/建会话冻结/UI 共用。
  - 默认只在**内存**补，不因启动/GET/建会话/改其它角色而落盘（ROLE-3）；
    只有显式 PATCH testing（非 null）才写该键。
  - 显式 `testing: null` 表示「用户已清空」，有效映射保持 null，**不补默认**（ROLE-2）。
"""

from __future__ import annotations

from . import errors, logx, models

ROLE_KEYS = ("thinking", "coding", "testing")

# 显式 label（界面与提示词共用同一套中文名）
ROLE_LABELS = {"thinking": "思考会话", "coding": "编码会话", "testing": "测试"}

# 2.1.23 #3 / ROLE-1：testing 缺键时的默认选型（用户已拍板）。
# 只补 provider/model，**不虚构 reasoningEffort**。
TESTING_DEFAULT = {"provider": "magpie", "model": "workbuddy-ai/hy4flash-free"}

# 哪些键「缺键时补默认」。thinking/coding 不补（缺就是缺，要求用户先配）。
DEFAULTS = {"testing": dict(TESTING_DEFAULT)}


def empty() -> dict:
    return {key: None for key in ROLE_KEYS}


def _shape_keep_keys(raw, keys) -> dict:
    """只整形**给定键集合**，绝不补出其它键（C-B1 修复的核心）。

    与 `shaped()` 的区别：`shaped()` 用 `empty()` 铺满三个键，适合「对外有效映射」；
    但**持久化映射**必须保留「键缺失」这件事本身——否则一次 PATCH 就会把
    「本来不存在的 testing 键」写成显式 `testing: null`，而显式 null 按 ROLE-2
    表示「用户已清空、不补默认」，默认选型就被永久压掉了（所有 2.1.22 升级上来的
    老配置都没有 testing 键，全都会中招）。

    规则：
      - 只输出 `keys` 里列出的键（= current 已有的键 ∪ 本次 patch 出现的键）；
      - 值为 None 的键**原样保留为 None**（显式 null 语义不变，ROLE-7/8）；
      - 值是非空 dict 且有 provider/model 才保留，否则保留 None。
    """
    out = {}
    src = raw if isinstance(raw, dict) else {}
    for key in keys:
        if key not in src:
            continue
        value = src.get(key)
        if value is None:
            out[key] = None
            continue
        if isinstance(value, dict) and value.get("provider") and value.get("model"):
            entry = {"provider": value["provider"], "model": value["model"]}
            if value.get("reasoningEffort"):
                entry["reasoningEffort"] = value["reasoningEffort"]
            out[key] = entry
        else:
            out[key] = None
    return out


def shaped(raw) -> dict:
    """把库里读到的映射补齐成固定结构（只保留认识的键）。**这是持久化映射视图**。

    注意：本函数**不补默认**，保持 `testing` 缺键时仍为 None——区分「缺键」与「显式 null」
    要靠调用方看原始 dict 的键存在性，所以这里不臆造。
    """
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


def effective(raw) -> dict:
    """**有效映射**（ROLE-1/2/3/5）：持久化映射 + 缺键时内存补默认。

    三条规则：
      1. 键**不存在** → 补 DEFAULTS（testing 补用户指定的 magpie/hy4flash-free）；
      2. 键**存在但为 null**（显式清空）→ 保持 None，**不补默认**；
      3. 键存在且有值 → 原样。
    GET /v2/config、建会话冻结、UI 三处都必须调这个函数（ROLE-5：同一份规则）。
    """
    base = shaped(raw)
    raw_map = raw if isinstance(raw, dict) else {}
    for key, default in DEFAULTS.items():
        if key in base and base[key] is not None:
            continue          # 有值：原样
        if key in raw_map:
            # 键存在（含显式 null）：尊重用户，不补默认
            continue
        base[key] = dict(default)
    return base


def diagnose(raw) -> list:
    """ROLE-4：配置损坏给诊断，不把损坏当成「用户选了默认」。

    返回诊断条目列表（每条 {"key","kind","detail"}），空列表表示没有发现问题。
    只做诊断，不改写数据、不落库。
    """
    problems = []
    if raw is None:
        return problems
    if not isinstance(raw, dict):
        problems.append({"key": "roles", "kind": "not_object",
                         "detail": "roles_json 不是对象（%s）" % type(raw).__name__})
        return problems
    for key in ROLE_KEYS:
        if key not in raw:
            continue
        value = raw.get(key)
        if value is None:
            continue  # 显式 null 是合法状态（已清空）
        if not isinstance(value, dict):
            problems.append({"key": key, "kind": "not_object",
                             "detail": "角色值不是对象（%s）" % type(value).__name__})
            continue
        for field in ("provider", "model"):
            v = value.get(field)
            if not isinstance(v, str) or not v.strip():
                problems.append({"key": key, "kind": "missing_" + field,
                                 "detail": "缺少有效 %s" % field})
        effort = value.get("reasoningEffort")
        if effort is not None and (not isinstance(effort, str) or not effort.strip()):
            problems.append({"key": key, "kind": "bad_reasoningEffort",
                             "detail": "reasoningEffort 必须是非空字符串或省略"})
    return problems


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
    """解析 PATCH 的 roles 字段。

    - `raw is None` → 三个键都置 null（ROLE-8：roles:null 清所有已知角色）
    - 未知键 → 400 INVALID_ROLE + unknownKeys（ROLE-12）
    - 只返回**提交里出现的键**（ROLE-6：缺键保留，不在这里补）
    """
    if raw is None:
        return {key: None for key in ROLE_KEYS}
    if not isinstance(raw, dict):
        raise errors.AppError(400, errors.INVALID_ROLE, "roles 必须是对象", {})
    unknown = [k for k in raw.keys() if k not in ROLE_KEYS]
    if unknown:
        raise errors.AppError(400, errors.INVALID_ROLE,
                              "roles 只接受 %s" % "、".join(ROLE_KEYS),
                              {"unknownKeys": sorted(str(k) for k in unknown)})
    return {key: _one(key, raw[key]) for key in raw.keys()}


def merge(current: dict, patch: dict, projected: dict, touched_roles: list | None = None) -> dict:
    """按键合并：省略保留旧值、null 清空、给出 Selection 则按目录校验后写入。

    合并基准是**持久化原始映射**（不是有效映射）——否则「缺键补默认」会被误当作用户已配置
    而在一次 PATCH 里固化下来（违反 ROLE-3）。

    **返回值必须保留键的缺失性（C-B1）**：只输出「current 已有的键」∪「本次 patch 出现的键」。
    绝不能为了整形把 `testing`/`thinking`/`coding` 凭空补成 None —— 一旦补出，
    一次「只改 coding」的 PATCH 就会把不存在的 testing 键落成 `testing: null`，
    而显式 null 表示「用户已清空、不补默认」，默认选型从此消失（ROLE-1/3/11 全破）。
    显式 null（patch 里给了 null）仍保留为 null（ROLE-7/8 语义不变）。
    """
    current_map = current if isinstance(current, dict) else {}
    merged = dict(current_map)
    for key, value in patch.items():
        if value is None:
            merged[key] = None
            if touched_roles is not None:
                touched_roles.append(key)
            continue
        merged[key] = models.validate(projected, value, where="角色 %s" % key)
        if touched_roles is not None:
            touched_roles.append(key)
    # 输出键集合 = current 已有 ∪ patch 出现（去重，保持 ROLE_KEYS 的稳定顺序便于比对）
    keys = [k for k in ROLE_KEYS if (k in current_map or k in patch)]
    # 兜底：current/patch 里若有非 ROLE_KEYS 的键（历史脏数据），也原样带着，不擅自丢弃
    for k in list(current_map.keys()) + list(patch.keys()):
        if k not in keys:
            keys.append(k)
    return _shape_keep_keys(merged, keys)


def selection_of(roles_cfg: dict, role: str) -> dict | None:
    """从给定映射里取某角色的选型。

    **调用方必须先传有效映射**（`effective()` 的结果）——这样「缺 testing 键」时会拿到默认，
    与 GET /v2/config 显示的一致（ROLE-5：避免「界面有默认、建会话报没配置」）。
    """
    value = (roles_cfg or {}).get(role)
    return dict(value) if isinstance(value, dict) and value.get("provider") else None


def log_diagnostics(raw, where: str = "config.roles") -> list:
    """ROLE-4：把诊断写进结构化日志（不落库、不改写）。返回诊断条目。"""
    problems = diagnose(raw)
    for p in problems:
        logx.log(where, "角色配置存在异常项", level="WARN",
                 key=p["key"], kind=p["kind"], detail=p["detail"])
    return problems
