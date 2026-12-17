# -*- coding: utf-8 -*-
"""2.1.23 OBS-E2：测试退出码统一（只作用于测试侧，不碰产品代码）。

问题来源：2.1.22 阶段 E 的 `e7_real_upstream.py` 那类脚本，`FEIL` 时会 `return 0`，
属于「FAIL 仍 exit 0 的假绿」。本模块给出**所有新测试脚本必须遵守**的统一语义。

统一语义（硬规则）
------------------
1. 退出码 0 当且仅当：断言数 > 0、无 FAIL、无未捕获异常、未超时、
   必测项集合齐全、断言总数与 `expect_count` 相符（若声明）。
2. 下列任一情况必须非 0：
   - 任一断言 FAIL                        → 1
   - 未捕获异常（脚本崩了）                 → 3
   - 超时                                  → 4
   - 零断言（什么都没验）                  → 5
   - 缺必测项（required 里有没跑的 id）      → 6
   - 断言总数与 expect_count 不符           → 7
   - 子进程/总入口拿不到可解析结果           → 8
3. 必须保留：分项日志（每个断言一行）、夹具日志、独立退出码汇总（一行 JSON）。

用法（测试脚本内）
------------------
    from _harness223 import Harness
    h = Harness("v223_xxx", expect_count=12, required_ids=["X-1", "X-2"])
    h.check("X-1 描述", cond, "extra")
    sys.exit(h.finish(log_dir))

用法（总入口跑别的脚本）
------------------------
    from _harness223 import run_children
    rc = run_children([(name, cmd), ...], log_dir)   # 任一子项非 0 → 总入口非 0
"""
from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import time
import traceback

EXIT_OK = 0
EXIT_ASSERT_FAIL = 1
EXIT_CRASH = 3
EXIT_TIMEOUT = 4
EXIT_NO_ASSERTIONS = 5
EXIT_MISSING_REQUIRED = 6
EXIT_COUNT_MISMATCH = 7
EXIT_UNPARSABLE = 8

CODE_NAMES = {
    EXIT_OK: "OK",
    EXIT_ASSERT_FAIL: "ASSERT_FAIL",
    EXIT_CRASH: "CRASH",
    EXIT_TIMEOUT: "TIMEOUT",
    EXIT_NO_ASSERTIONS: "NO_ASSERTIONS",
    EXIT_MISSING_REQUIRED: "MISSING_REQUIRED",
    EXIT_COUNT_MISMATCH: "COUNT_MISMATCH",
    EXIT_UNPARSABLE: "UNPARSABLE",
}


class Harness:
    """统一的断言收集与退出码裁定器。"""

    def __init__(self, name: str, expect_count: int | None = None,
                 required_ids: list | None = None):
        self.name = name
        self.expect_count = expect_count
        self.required_ids = list(required_ids or [])
        self.results: list = []      # [(id, name, ok, extra)]
        self.lines: list = []
        self.finished = False
        self.t0 = time.time()

    # ---------- 记录 ----------

    def out(self, line: str = "") -> None:
        print(line)
        self.lines.append(line)

    def check(self, name: str, cond, extra="") -> bool:
        """name 建议以稳定 id 开头（如 `R-1a ...`），便于必测项核对。"""
        ok = bool(cond)
        rid = _id_of(name)
        self.results.append((rid, name, ok, extra))
        self.out(("  PASS " if ok else "  FAIL ") + name
                 + (("  " + str(extra)) if extra else ""))
        return ok

    # ---------- 裁定 ----------

    def verdict(self) -> tuple:
        """返回 (退出码, 原因)。纯函数，不写文件。"""
        n = len(self.results)
        if n == 0:
            return EXIT_NO_ASSERTIONS, "零断言：脚本没有验任何东西"
        failed = [r for r in self.results if not r[2]]
        if failed:
            return EXIT_ASSERT_FAIL, "%d 条断言 FAIL：%s" % (
                len(failed), ", ".join(r[0] for r in failed[:8]))
        if self.required_ids:
            ran = {r[0] for r in self.results}
            missing = [x for x in self.required_ids if x not in ran]
            if missing:
                return EXIT_MISSING_REQUIRED, "缺必测项：%s" % ", ".join(missing)
        if self.expect_count is not None and n != self.expect_count:
            return EXIT_COUNT_MISMATCH, "断言数 %d != 期望 %d" % (n, self.expect_count)
        return EXIT_OK, "全过"

    def finish(self, log_dir: str | None = None, extra_summary: dict | None = None) -> int:
        """打印汇总、落日志、返回退出码。"""
        code, reason = self.verdict()
        self.finished = True
        passed = sum(1 for r in self.results if r[2])
        self.out("\n===== 结果 =====")
        for rid, name, ok, _e in self.results:
            self.out(("PASS " if ok else "FAIL ") + name)
        self.out("合计：%d/%d 通过" % (passed, len(self.results)))
        self.out("退出码：%d（%s）—— %s" % (code, CODE_NAMES.get(code, "?"), reason))
        summary = {
            "suite": self.name,
            "exitCode": code,
            "exitName": CODE_NAMES.get(code, "?"),
            "reason": reason,
            "assertions": len(self.results),
            "passed": passed,
            "failed": len(self.results) - passed,
            "expectCount": self.expect_count,
            "requiredIds": self.required_ids,
            "elapsedSec": round(time.time() - self.t0, 2),
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        if extra_summary:
            summary.update(extra_summary)
        if log_dir:
            os.makedirs(log_dir, exist_ok=True)
            log_path = os.path.join(log_dir, "%s.log" % self.name)
            with io.open(log_path, "w", encoding="utf-8", newline="\n") as fh:
                fh.write("\n".join(self.lines))
            sum_path = os.path.join(log_dir, "%s.exitcode.json" % self.name)
            with io.open(sum_path, "w", encoding="utf-8", newline="\n") as fh:
                json.dump(summary, fh, ensure_ascii=False, indent=2)
                fh.write("\n")
            self.out("日志：%s" % log_path)
            self.out("退出码汇总：%s" % sum_path)
        return code


def _id_of(name: str) -> str:
    """从断言名里抽稳定 id（形如 `R-1a`、`E4-12`、`C-RW1a`、`A1-1`）。"""
    m = re.match(r"\s*([A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)+)", name or "")
    if m:
        return m.group(1)
    return (name or "").split(" ", 1)[0][:24]


# ---------------------------------------------------------------- 子进程编排

_TOTAL_RE = re.compile(r"合计：(\d+)/(\d+) 通过")
_EXIT_RE = re.compile(r"退出码：(\d+)")


def parse_child(output: str) -> dict:
    """从子测试 stdout 解析断言总数/通过数/自报退出码。"""
    info = {"assertions": None, "passed": None, "selfExit": None,
            "passLines": 0, "failLines": 0}
    for ln in (output or "").splitlines():
        m = _TOTAL_RE.search(ln)
        if m:
            info["passed"] = int(m.group(1))
            info["assertions"] = int(m.group(2))
        m = _EXIT_RE.search(ln)
        if m:
            info["selfExit"] = int(m.group(1))
        s = ln.strip()
        if s.startswith("PASS "):
            info["passLines"] += 1
        elif s.startswith("FAIL "):
            info["failLines"] += 1
    if info["assertions"] is None:
        info["assertions"] = info["passLines"] + info["failLines"]
    if info["passed"] is None:
        info["passed"] = info["passLines"]
    return info


def run_child(name: str, cmd: list, log_dir: str, timeout: float = 3600.0,
              expect_count: int | None = None) -> dict:
    """跑一个子测试，返回结构化结果（不改它的退出码，只如实记录 + 判定）。"""
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, "%s.child.log" % name)
    t0 = time.time()
    rec = {"name": name, "cmd": cmd, "exit": None, "assertions": 0, "passed": 0,
           "failed": 0, "verdict": None, "reason": "", "log": log_path,
           "elapsedSec": 0.0}
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout, env=env)
        stdout = proc.stdout.decode("utf-8", "replace")
        stderr = proc.stderr.decode("utf-8", "replace")
        rec["exit"] = proc.returncode
        with io.open(log_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(stdout)
            if stderr.strip():
                fh.write("\n--- stderr ---\n" + stderr)
        info = parse_child(stdout)
        rec["assertions"] = info["assertions"] or 0
        rec["passed"] = info["passed"] or 0
        rec["failed"] = max(0, rec["assertions"] - rec["passed"])
        crashed = ("Traceback (most recent call last)" in stderr
                   or "Traceback (most recent call last)" in stdout)
        rc = proc.returncode
        if rc == 0:
            # 子进程说 0，还要看它到底验没验、有没有 FAIL 行
            if rec["assertions"] == 0:
                rec["verdict"] = EXIT_NO_ASSERTIONS
                rec["reason"] = "子进程 exit 0 但零断言（假绿）"
            elif info["failLines"] > 0:
                rec["verdict"] = EXIT_ASSERT_FAIL
                rec["reason"] = "子进程 exit 0 但有 %d 条 FAIL 行（假绿）" % info["failLines"]
            elif info["selfExit"] not in (None, 0):
                # 子进程 print 了非 0 的自评退出码，却真的 exit 0：以自评为准
                rec["verdict"] = info["selfExit"]
                rec["reason"] = "自报退出码 %d 但实际 exit 0（不一致）" % info["selfExit"]
            elif expect_count is not None and rec["assertions"] != expect_count:
                rec["verdict"] = EXIT_COUNT_MISMATCH
                rec["reason"] = "断言数 %d != 期望 %d" % (rec["assertions"], expect_count)
            else:
                rec["verdict"] = EXIT_OK
                rec["reason"] = "全过（%d 条）" % rec["assertions"]
        else:
            # 子进程非零：**优先采信它自报的失败类别**（OBS-E2 要求区分原因），
            # 自报缺失或不可解析时才退化，不把 crash/zero/miss/count 一律吞成 ASSERT_FAIL。
            self_exit = info["selfExit"]
            if crashed:
                # 有 traceback = 脚本崩了（未捕获异常），这一档优先于其它归类
                rec["verdict"] = EXIT_CRASH
                rec["reason"] = "未捕获异常（traceback，exit=%s）" % rc
            elif self_exit is not None and self_exit != 0 and self_exit in CODE_NAMES:
                rec["verdict"] = self_exit
                rec["reason"] = "自报退出码 %d（%s）；实际 exit=%s" % (
                    self_exit, CODE_NAMES.get(self_exit, "?"), rc)
            elif rc in (EXIT_TIMEOUT,):
                rec["verdict"] = EXIT_TIMEOUT
                rec["reason"] = "子进程 exit=%d（超时码）" % rc
            elif rc < 0 or rc > 128:
                rec["verdict"] = EXIT_CRASH
                rec["reason"] = "异常终止（exit=%s）" % rc
            elif rec["assertions"] == 0:
                rec["verdict"] = EXIT_NO_ASSERTIONS
                rec["reason"] = "子进程 exit=%s 且零断言" % rc
            elif info["failLines"] > 0:
                rec["verdict"] = EXIT_ASSERT_FAIL
                rec["reason"] = "子进程 exit=%s，%d 条 FAIL" % (rc, info["failLines"])
            else:
                rec["verdict"] = EXIT_UNPARSABLE
                rec["reason"] = ("子进程 exit=%s 但拿不到自报类别（无 FAIL 行、"
                                 "断言数 %d）" % (rc, rec["assertions"]))
    except subprocess.TimeoutExpired:
        rec["verdict"] = EXIT_TIMEOUT
        rec["reason"] = "超时 %ss" % timeout
        rec["exit"] = None
        with io.open(log_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("TIMEOUT after %ss\n" % timeout)
    except Exception as exc:  # noqa: BLE001
        rec["verdict"] = EXIT_CRASH
        rec["reason"] = "编排异常：%s: %s" % (type(exc).__name__, exc)
        with io.open(log_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(traceback.format_exc())
    rec["elapsedSec"] = round(time.time() - t0, 2)
    return rec


def run_children(children: list, log_dir: str, summary_name: str = "total",
                 timeout: float = 3600.0) -> tuple:
    """跑一组子测试；任一项不是 OK → 总入口非 0。返回 (退出码, 汇总)。"""
    records = []
    for item in children:
        name, cmd = item[0], item[1]
        expect = item[2] if len(item) > 2 else None
        rec = run_child(name, cmd, log_dir, timeout=timeout, expect_count=expect)
        print("[%s] exit=%s assertions=%d passed=%d → %s（%s）"
              % (name, rec["exit"], rec["assertions"], rec["passed"],
                 CODE_NAMES.get(rec["verdict"], "?"), rec["reason"]))
        records.append(rec)

    bad = [r for r in records if r["verdict"] != EXIT_OK]
    rows = []
    for r in records:
        rows.append({
            "name": r["name"], "exit": r["exit"],
            "assertions": r["assertions"], "passed": r["passed"],
            "failed": r["failed"],
            "verdict": r["verdict"],
            "verdictName": CODE_NAMES.get(r["verdict"], "?"),
            "reason": r["reason"], "log": r["log"],
            "elapsedSec": r["elapsedSec"],
        })
    total = {"suite": summary_name, "children": rows,
             "at": time.strftime("%Y-%m-%d %H:%M:%S")}
    if not records:
        code, reason = EXIT_NO_ASSERTIONS, "没有任何子测试"
    elif bad:
        code = bad[0]["verdict"] if bad[0]["verdict"] != EXIT_OK else EXIT_ASSERT_FAIL
        reason = "%d/%d 个子项未通过：%s" % (
            len(bad), len(records), ", ".join("%s(%s)" % (b["name"],
                                                          CODE_NAMES.get(b["verdict"], "?"))
                                              for b in bad))
    else:
        code, reason = EXIT_OK, "全部 %d 个子项通过" % len(records)
    total["exitCode"] = code
    total["exitName"] = CODE_NAMES.get(code, "?")
    total["reason"] = reason
    os.makedirs(log_dir, exist_ok=True)
    path = os.path.join(log_dir, "%s.exitcode.json" % summary_name)
    with io.open(path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(total, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    print("\n总入口退出码：%d（%s）—— %s" % (code, CODE_NAMES.get(code, "?"), reason))
    print("退出码汇总：%s" % path)
    return code, total
