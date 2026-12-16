# -*- coding: utf-8 -*-
# 管什么：按 kind 定位随包提示词正文（文档/提示词-DSH.md、文档/提示词-WorkBuddy.md）、读取、按 kind 缓存、
#         五个运行时占位符替换、章节切分，以及两个 prompt 接口的响应组装。
# 不管什么：不写文档（不改盘上正文）、不做 HTTP 传输、不判断任务完成。
"""提示词与 onboarding（规格 §3.1 / §5.1 / §5.2，2.0.12 提示词收敛）。

正文来源（两份各自独立，不再共用一个教材文件）：
- kind=dsh       → 发行包 `文档/提示词-DSH.md`
- kind=workbuddy → 发行包 `文档/提示词-WorkBuddy.md`
运行时替换 {port}、{instanceId}、{version}、{dshConnected}、{protocolVersion}，
以及由当前安装根推导的 {installRoot}、{dispatchTool}（后者带引号，供命令示例直接使用）。
文件缺失 / 不可读 / 非 UTF-8 / 空文件 → 503 PROMPT_UNAVAILABLE（details.path 给对应相对路径）。
"""

from __future__ import annotations

import hashlib
import io
import os
import sys

from . import errors, logx, paths

KINDS = ("dsh", "workbuddy")

# kind → 相对程序根目录的正文路径（POSIX 形式用于 details/source，避免泄露绝对路径）
DOC_REL_POSIX = {
    "dsh": "文档/提示词-DSH.md",
    "workbuddy": "文档/提示词-WorkBuddy.md",
}
DOC_REL = {kind: os.path.join(*rel.split("/")) for kind, rel in DOC_REL_POSIX.items()}

SECTIONS = ("identity", "status", "send", "wait", "inbox", "rules")
PLACEHOLDERS = ("port", "instanceId", "version", "dshConnected", "protocolVersion",
                "installRoot", "toolRoot", "dispatchTool")

# 章节 → 对应正文里的标题关键字（按出现顺序取第一个命中的标题）。两份正文结构不同，分开列。
# 改任何一份提示词的章节标题，必须同步这里；tests/v222_stage_cd_accept.py 会验证两边一致。
_SECTION_KEYS = {
    "dsh": {
        "identity": ("## 1.", "看门狗是什么"),
        "status": ("## 2.", "开工前通道自检"),
        "send": ("### 4.1", "给 WorkBuddy 留言"),
        "inbox": ("### 4.2", "接收 WorkBuddy 的回复"),
        "wait": ("### 4.3", "需要 WorkBuddy 派活给 DSH 时"),
        "rules": ("## 5.", "协作规矩"),
    },
    "workbuddy": {
        "identity": ("## 1.", "看门狗是什么"),
        "status": ("## 2.", "开工前确认通道"),
        "send": ("## 4.", "给 DSH 派活的载荷长什么样"),
        "wait": ("## 5.", "派活、跟踪与确认（唯一入口）"),
        "inbox": ("## 6.", "收 DSH 留言三件套"),
        "rules": ("## 7.", "协作规矩"),
    },
}

# 摘要缓存按 kind 分开：两份正文各自独立失效，互不顶掉
_cache = {kind: {"digest": "", "text": "", "path": ""} for kind in KINDS}


def _check_kind(kind: str) -> str:
    if kind not in KINDS:
        raise errors.invalid("promptKind 只能是 dsh 或 workbuddy")
    return kind


def doc_path(kind: str = "dsh") -> str:
    """对应 kind 正文文件的实际路径。

    打包态（onedir）：exe 同级 `文档\\<kind 正文>`（build.py 负责拷进去）。
    源码态：`仓库/看门狗2.0/文档/...`，也就是 源码\\ 的上一级。
    """
    kind = _check_kind(kind)
    base = paths.exe_dir()
    cand = os.path.join(base, DOC_REL[kind])
    if os.path.isfile(cand):
        return cand
    if not getattr(sys, "frozen", False):
        cand = os.path.join(os.path.dirname(base), DOC_REL[kind])
        if os.path.isfile(cand):
            return cand
    return cand


def load(kind: str = "dsh") -> tuple:
    """读该 kind 的正文并按摘要缓存。返回 (text, path)。缺文件 → 503 PROMPT_UNAVAILABLE。"""
    kind = _check_kind(kind)
    rel = DOC_REL_POSIX[kind]
    path = doc_path(kind)
    try:
        with io.open(path, "r", encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        # 只在 details 里给相对路径，不泄露机器上的绝对路径
        raise errors.AppError(503, errors.PROMPT_UNAVAILABLE,
                              "随包提示词缺失或不可读",
                              {"path": rel,
                               "promptKind": kind,
                               "nextAction": "reinstall_package"})
    except UnicodeDecodeError:
        raise errors.AppError(503, errors.PROMPT_UNAVAILABLE,
                              "随包提示词不是 UTF-8 编码",
                              {"path": rel, "promptKind": kind})
    if not text.strip():
        raise errors.AppError(503, errors.PROMPT_UNAVAILABLE, "随包提示词是空文件",
                              {"path": rel, "promptKind": kind})
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    cache = _cache[kind]
    if digest != cache["digest"]:
        cache.update({"digest": digest, "text": text, "path": path})
        logx.log("prompt.load", "提示词已加载", kind=kind, digest=digest, chars=len(text))
    return cache["text"], path


def sections(kind: str, text: str) -> list:
    """按该 kind 正文里真实存在的标题判定有哪些章节（缺的就不报，绝不假装有）。"""
    keys = _SECTION_KEYS.get(kind) or _SECTION_KEYS["dsh"]
    found = []
    for name in SECTIONS:
        key = keys[name]
        if key[0] in text or key[1] in text:
            found.append(name)
    return found or ["identity"]


def dispatch_tool_path() -> str:
    """派活工具 dispatch.py 的实际路径（2.1.22 #2：工具路径必须跟着安装位置走）。

    打包态（onedir）：exe 同级 `_tools\\dispatch.py`（build.py 负责拷进去）。
    源码态：`仓库/看门狗2.0/_tools/dispatch.py`，也就是 源码\\ 的上一级——
    与 doc_path 同一套回退规则，不能拿开发机绝对路径写死在正文里。
    两处都找不到时给打包态约定位置（提示词里仍是明确路径，不猜）。
    """
    base = paths.exe_dir()
    cand = os.path.join(base, "_tools", "dispatch.py")
    if os.path.isfile(cand):
        return cand
    if not getattr(sys, "frozen", False):
        alt = os.path.join(os.path.dirname(base), "_tools", "dispatch.py")
        if os.path.isfile(alt):
            return alt
    return cand


def _fmt_bool(value) -> str:
    return "true" if value else "false"


def render(kind: str, *, version: str, protocol_version: str, port: int,
           instance_id, dsh_connected: bool) -> dict:
    """组装 prompt 响应：运行时真值区块 → 替换正文里的五个占位符。

    2.1.20：onboarding 按 Onboarding schema（contract.py）补齐 reason/action/promptUrl。
    promptUrl 对应本次请求的 kind（dsh → /v2/prompts/dsh，workbuddy → /v2/prompts/workbuddy）；
    action/reason 语义与建会话引导（service._onboarding，规格 §5.2）保持一致。
    """
    kind = _check_kind(kind)
    text, _path = load(kind)
    install_root = paths.exe_dir()
    tool_path = dispatch_tool_path()
    # 工具路径带引号（路径常见空格）；安装根与工具根都按实际位置推导，正文里不写死。
    dispatch_tool = '"%s"' % tool_path
    tool_root = os.path.dirname(os.path.dirname(tool_path))
    head = _runtime_block(kind, version=version, protocol_version=protocol_version,
                          port=port, instance_id=instance_id,
                          dsh_connected=dsh_connected,
                          install_root=install_root, tool_root=tool_root,
                          dispatch_tool=dispatch_tool)
    mapping = {"port": str(int(port)),
               "instanceId": str(instance_id or "(未连接 DSH)"),
               "version": str(version or ""),
               "dshConnected": _fmt_bool(dsh_connected),
               "protocolVersion": str(protocol_version or ""),
               "installRoot": install_root,
               "toolRoot": tool_root,
               "dispatchTool": dispatch_tool}
    body = text
    for key, value in mapping.items():
        body = body.replace("{%s}" % key, value)
    content = head + "\n\n" + body
    return {"promptKind": kind,
            "version": mapping["version"],
            "protocolVersion": mapping["protocolVersion"],
            "port": int(port),
            "instanceId": instance_id,
            "dshConnected": bool(dsh_connected),
            # 2.1.20：对齐 Onboarding schema（required/reason/action/promptUrl 必填）。
            # promptUrl 对应本次请求的 kind；action/reason 沿用建会话引导的语义。
            "onboarding": {"required": True,
                           "reason": "prompt_required",
                           "action": "GET /v2/prompts/%s" % kind,
                           "promptUrl": "/v2/prompts/%s" % kind,
                           "role": None},
            "sections": sections(kind, text),
            "content": content,
            "source": DOC_REL_POSIX[kind]}


def _runtime_block(kind: str, **kw) -> str:
    """首部运行时区块：只给本次请求的真值，角色身份由正文自己讲，不重复注入。"""
    return (
        "<!-- 本区块由看门狗 v%(v)s 运行时生成，正文来自 %(src)s -->\n"
        "## 运行时真值（本次请求的实际值）\n"
        "\n"
        "- 看门狗版本：`%(v)s`\n"
        "- 协议版本：`%(pv)s`\n"
        "- 中转端口：`%(port)d`\n"
        "- DSH 实例：`%(inst)s`\n"
        "- DSH 已连接：`%(conn)s`\n"
        "- 调用方角色：`%(kind)s`\n"
        "- 安装根：`%(root)s`\n"
        "- 派活工具根：`%(toolroot)s`\n"
        "- 派活工具：%(tool)s\n"
        "\n"
        % {"v": kw["version"], "pv": kw["protocol_version"], "port": int(kw["port"]),
           "inst": kw["instance_id"] or "(未连接 DSH)",
           "conn": _fmt_bool(kw["dsh_connected"]),
           "src": DOC_REL_POSIX[kind], "kind": kind,
           "root": kw["install_root"], "toolroot": kw.get("tool_root") or "",
           "tool": kw["dispatch_tool"]}
    )
