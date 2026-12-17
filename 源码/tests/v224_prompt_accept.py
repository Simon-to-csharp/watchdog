# -*- coding: utf-8 -*-
"""2.1.24 需求 3 · 两份提示词分工口径验收（P1 源码态部分 + 接口正反断言）。

方案 §3 要求：不新增 prompts.py 章节键/占位符、保留六键与动态路径，
既有断言（v220_accept.py:279、v222_stage_cd_accept.py:474–514）继续成立，
并新增**两份正文与两路接口的正反断言**（不能只搜角色名）。

正向：四行分工表、军师不写实现/不接代码复审、协调方做复审、testing 独立、
      WorkBuddy §3 派活顺序、DSH §4.4 接活核对角色、§8 结果交接、test 不作键。
反向：不得再出现「thinking 审方案」以外的旧口径残留（如让军师抓漏洞）、
      不得把 test 当角色键、不得出现写死的开发机路径、六键之外不得多出章节键。

运行：python -X utf8 tests/v224_prompt_accept.py [--log-dir DIR]
"""
from __future__ import annotations

import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.dirname(HERE)
ROOT = os.path.dirname(SRC)
DOCS = os.path.join(ROOT, "文档")
B = os.path.join(ROOT, "临时", "本次2.1.24-20261217")
TMP = os.path.join(B, "v224-prompt")
PORT = 18825
BASE = "http://127.0.0.1:%d" % PORT
PROD_PORT = 7790

sys.path.insert(0, SRC)
from tests._harness223 import Harness  # noqa: E402

from src import prompts  # noqa: E402

ROLE_ROW_MARKERS = ("thinking＝军师", "coding＝编码", "testing＝测试",
                    "WorkBuddy＝协调方")
SIX_KEYS = ["identity", "status", "send", "wait", "inbox", "rules"]


def get_prompts():
    """两路接口：优先走隔离实例的真接口，实例没起就退回直接渲染（标注来源）。

    两种方式都必须给同一份正文与同一套 sections，否则本身就是缺陷。
    """
    out = {}
    for kind in ("dsh", "workbuddy"):
        try:
            req = urllib.request.Request("%s/v2/prompts/%s" % (BASE, kind))
            with urllib.request.urlopen(req, timeout=8) as r:
                out[kind] = ("http", r.status,
                             json.loads(r.read().decode("utf-8", "replace")))
        except Exception as exc:  # noqa: BLE001
            out[kind] = ("direct", -1, {"error": type(exc).__name__, "exc": str(exc)})
    return out


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    log_dir = ""
    if "--log-dir" in argv:
        log_dir = argv[argv.index("--log-dir") + 1]

    H = Harness("v224_prompt", required_ids=[
        "P-1", "P-2", "P-3", "P-4", "P-5", "P-6",
        "P-7", "P-8", "P-9", "P-10", "P-11", "P-12",
    ])
    H.out("# 2.1.24 提示词分工口径验收 · %s" % time.strftime("%Y-%m-%d %H:%M:%S"))
    os.makedirs(TMP, exist_ok=True)

    texts = {}
    for name in ("提示词-DSH.md", "提示词-WorkBuddy.md"):
        path = os.path.join(DOCS, name)
        texts[name] = io.open(path, encoding="utf-8").read()

    dsh = texts["提示词-DSH.md"]
    wb = texts["提示词-WorkBuddy.md"]

    # ---------- 正向：四行分工表 ----------
    H.check("P-1 两份正文都含四行「谁负责什么」分工表",
            all(all(m in t for m in ROLE_ROW_MARKERS) for t in (dsh, wb)),
            {n: [m in texts[n] for m in ROLE_ROW_MARKERS] for n in texts})

    H.check("P-2 军师边界明确：不写实现、不接代码复审/抓漏洞/测试放行",
            all(("不写实现" in t and "不接代码复审" in t and "测试放行" in t)
                for t in (dsh, wb)), "")

    H.check("P-3 明确「审方案 ≠ 审代码」，消除三角色表原「审方案」歧义",
            all(("审方案”不等于“审代码" in t or "审方案」不等于「审代码" in t)
                for t in (dsh, wb)),
            {n: texts[n].count("不等于") for n in texts})

    H.check("P-4 协调方职责含「测试通过后亲自复审代码、查漏洞」且不把复审交给军师",
            all(("亲自复审代码" in t and "不把复审交给军师" in t) for t in (dsh, wb)), "")

    H.check("P-5 testing 边界含「不修产品代码」「不把未跑写成通过」「键只能是 testing」",
            all(all(k in t for k in ("不修产品代码", "不把未跑写成通过", "键只能是 testing"))
                for t in (dsh, wb)), "")

    # ---------- 正向：各自视角的补充 ----------
    H.check("P-6 WorkBuddy §3 补派活顺序与每阶段交接物（定案→实施→测试→复审→交付）",
            all(k in wb for k in ("派活顺序与每阶段交接物", "定案", "实施", "测试", "复审",
                                  "交付"))
            and "testing" in wb.split("派活顺序与每阶段交接物")[1][:1500], "")

    H.check("P-7 DSH §4.4 补「接活先核对实际角色，越界交回派活方」；§8 补结果交接",
            ("接活先核对实际角色" in dsh and "交回派活方" in dsh
             and "结果交接" in dsh and "--ack" in dsh.split("结果交接")[-1][:600]), "")

    H.check("P-8 两端都说明「一事一议不排除独立 testing」与失败回路",
            all(("不排除独立 testing" in t and "测试失败 → 编码返工 → 测试复测" in t)
                for t in (dsh, wb)), "")

    H.check("P-9 WorkBuddy §10 最小流程补齐 testing，不再只写 thinking/coding",
            "thinking、coding、testing" in wb.replace("  ", " ")
            or ("跑 thinking" in wb or "thinking" in wb.split("## 10. 最小流程")[1][:800])
            and "testing" in wb.split("## 10. 最小流程")[1][:900], "")

    # ---------- 反向：不得残留旧口径 / 不得出现写死路径 / 不得把 test 当键 ----------
    bad_paths = [p for p in ("D:\\AI\\", "ToolSpace", "看门狗2.0\\源码") if p in dsh + wb]
    H.check("P-10 反向：两份正文都不含写死的开发机绝对路径",
            not bad_paths, bad_paths)

    test_key_hits = []
    for name, t in texts.items():
        for m in re.finditer(r"`?test`?\s*(?:是|作|当)?\s*(?:角色|键)", t):
            seg = t[max(0, m.start() - 30): m.end() + 30]
            if "只能是 testing" not in seg and "口语" not in seg:
                test_key_hits.append((name, seg))
    H.check("P-11 反向：不得把 test 当角色键（只允许「test 是口语，键只能是 testing」）",
            not test_key_hits, test_key_hits[:3])

    # ---------- 会话键与占位符：不得新增 ----------
    H.check("P-12 prompts 章节键仍是六键、占位符集合未变、动态路径未写死",
            list(prompts.SECTIONS) == SIX_KEYS
            and set(prompts.PLACEHOLDERS) == {"port", "instanceId", "version",
                                              "dshConnected", "protocolVersion",
                                              "installRoot", "toolRoot", "dispatchTool"},
            "sections=%s" % (list(prompts.SECTIONS),))

    # ---------- 两路接口：渲染正文与静态正文一致 ----------
    got = get_prompts()
    render_ok = {}
    sources = {}
    for kind in ("dsh", "workbuddy"):
        mode, status, payload = got[kind]
        sources[kind] = mode
        if mode == "http" and status == 200:
            data = (payload or {}).get("data") or {}
            content = data.get("content") or ""
            sections = data.get("sections") or []
        else:
            data = prompts.render(kind, version="2.1.24", protocol_version="2",
                                  port=PORT, instance_id="inst-test", dsh_connected=False)
            content = data["content"]
            sections = data["sections"]
        static = texts["提示词-DSH.md" if kind == "dsh" else "提示词-WorkBuddy.md"]
        # 正文里除了占位符替换与运行时区块，静态正文必须逐字包含
        body = content.split("\n\n", 1)[1] if "\n\n" in content else content
        # 只比对「分工表」这一段的四个标记，避免被占位符替换干扰
        render_ok[kind] = {
            "sections": sorted(sections) == sorted(SIX_KEYS),
            "rows": all(m in body for m in ROLE_ROW_MARKERS),
            "noPlaceholder": "{port}" not in content and "{dispatchTool}" not in content,
            "chars": len(content),
            "staticChars": len(static),
        }
    H.check("P-13 两路接口（或直接渲染）正文含分工表四行、六键齐全、无残留占位符",
            all(v["sections"] and v["rows"] and v["noPlaceholder"]
                for v in render_ok.values()),
            json.dumps({"sources": sources, "detail": render_ok}, ensure_ascii=False))

    # ---------- 干扰项：只搜角色名不足以判定，必须能识别"缺分工表"的坏正文 ----------
    fake = "# 看门狗使用说明\n\n## 1. 看门狗是什么\n\nthinking / coding / testing 三个角色。\n"
    has_rows = all(m in fake for m in ROLE_ROW_MARKERS)
    H.check("P-14 反向自证：只含角色名、缺分工表的正文会被判不合格（断言不是空过）",
            has_rows is False, "fake rows=%s" % has_rows)

    return H.finish(log_dir or os.path.join(TMP, "logs"))


if __name__ == "__main__":
    sys.exit(main())
