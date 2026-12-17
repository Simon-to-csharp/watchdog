# -*- coding: utf-8 -*-
"""A4 失败注入实验：证明 OBS-E2 的退出码统一真的能拦住假绿。

四个子场景，各自就是一个独立的小测试脚本（用 _harness223.Harness 写成）：
  inj-pass   全过                     → 期望 0
  inj-fail   一条断言 FAIL            → 期望 1
  inj-crash  未捕获异常               → 期望 3（或 shell 非零）
  inj-zero   零断言（什么都不验）      → 期望 5
  inj-miss   缺必测项                 → 期望 6
  inj-count  断言数不符               → 期望 7

再跑一个「总入口」`run_children` 把上面全部串起来：因为其中有失败项，
**总入口必须非 0**。然后单独跑一次「只有全过项」的编组：**总入口必须 0**。

两个演练都留日志与退出码汇总。
"""
import io
import os
import sys

SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SRC)

from tests._harness223 import (  # noqa: E402
    CODE_NAMES, Harness, run_children, EXIT_OK)

TMP = os.path.join(SRC, "..", "临时", "本次2.1.23-20261217")
LOGD = os.path.join(TMP, "obs-e2-logs")


def chk_file():
    return os.path.abspath(__file__)


def scenario(name):
    """各场景用一个函数实现，由 --inject 参数决定跑哪个。"""
    if name == "pass":
        h = Harness("inj-pass", expect_count=3)
        h.check("P-1 恒真", True)
        h.check("P-2 相等", 1 + 1 == 2)
        h.check("P-3 非空", bool("x"))
        return h.finish(LOGD)
    if name == "fail":
        h = Harness("inj-fail", expect_count=3)
        h.check("F-1 恒真", True)
        h.check("F-2 人为失败", False, "注入的失败")
        h.check("F-3 恒真", True)
        return h.finish(LOGD)
    if name == "crash":
        h = Harness("inj-crash", expect_count=2)
        h.check("C-1 恒真", True)
        h.out("即将抛未捕获异常……")
        raise RuntimeError("注入的未捕获异常（模拟脚本崩了）")
    if name == "zero":
        h = Harness("inj-zero", expect_count=None)
        h.out("本脚本故意一条断言都不做")
        return h.finish(LOGD)
    if name == "miss":
        h = Harness("inj-miss", required_ids=["M-1", "M-2", "M-9"])
        h.check("M-1 只跑一条", True)
        h.check("M-2 也跑一条", True)
        return h.finish(LOGD)
    if name == "count":
        h = Harness("inj-count", expect_count=5)
        h.check("N-1 只有一条", True)
        return h.finish(LOGD)
    raise SystemExit("未知场景：%s" % name)


def main() -> int:
    args = sys.argv[1:]
    if args and args[0] == "--inject":
        return scenario(args[1])
    py = sys.executable
    me = chk_file()
    os.makedirs(LOGD, exist_ok=True)

    print("# A4 失败注入实验 · OBS-E2 退出码统一")
    print("harness：%s" % os.path.join(SRC, "tests", "_harness223.py"))

    cases = [("inj-pass", "pass", EXIT_OK),
             ("inj-fail", "fail", 1),
             ("inj-crash", "crash", 3),
             ("inj-zero", "zero", 5),
             ("inj-miss", "miss", 6),
             ("inj-count", "count", 7)]

    # ---------- 第一轮：混编（含失败）→ 总入口必须非 0 ----------
    print("\n## 第一轮：混编（含失败项），总入口必须非 0")
    mixed = [(n, [py, me, "--inject", s]) for n, s, _exp in cases]
    code1, total1 = run_children(mixed, LOGD, summary_name="round1-mixed")
    per_item = {c["name"]: c for c in total1["children"]}
    print()
    ok_expected = True
    for name, scen, exp in cases:
        got = per_item.get(name, {})
        real_exit = got.get("exit")
        # crash 场景的真实退出码是解释器给的 1，harness 判 CRASH；其它看 harness 自报
        verdict_ok = (got.get("verdict") == exp) if exp != 3 else (got.get("verdict") == 3)
        print("  %-10s 期望 verdict=%d(%s)  实得 verdict=%s(%s) exit=%s %s"
              % (name, exp, CODE_NAMES.get(exp, "?"), got.get("verdict"),
                 got.get("verdictName"), real_exit, "PASS" if verdict_ok else "FAIL"))
        ok_expected = ok_expected and verdict_ok
    print("  总入口：exitCode=%d(%s) —— %s"
          % (code1, total1.get("exitName"), total1.get("reason")))

    # ---------- 第二轮：只有全过项 → 总入口必须 0 ----------
    print("\n## 第二轮：只有全过项，总入口必须 0")
    only_pass = [("inj-pass", [py, me, "--inject", "pass"])]
    code2, total2 = run_children(only_pass, LOGD, summary_name="round2-allpass")
    print("  总入口：exitCode=%d(%s) —— %s"
          % (code2, total2.get("exitName"), total2.get("reason")))

    # ---------- 第三轮：假绿陷阱（子进程 exit 0 但零断言/有 FAIL 行）----------
    print("\n## 第三轮：假绿陷阱（编排器要能识破 exit 0 的假绿）")
    fake_green = os.path.join(LOGD, "_fake_green.py")
    with io.open(fake_green, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("# 故意：打印 FAIL 行 + 零或少数断言，却 exit 0\n"
                 "import sys\n"
                 "print('  PASS X-1 ok')\n"
                 "print('  FAIL X-2 deliberately broken')\n"
                 "print('合计：1/2 通过')\n"
                 "sys.exit(0)\n")
    fake_empty = os.path.join(LOGD, "_fake_empty.py")
    with io.open(fake_empty, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("# 故意：什么都不验，exit 0\n"
                 "import sys\n"
                 "print('本脚本什么都没做')\n"
                 "sys.exit(0)\n")
    code3, total3 = run_children(
        [("fake-green", [py, fake_green]), ("fake-empty", [py, fake_empty])],
        LOGD, summary_name="round3-fakegreen")
    print("  总入口：exitCode=%d(%s) —— %s"
          % (code3, total3.get("exitName"), total3.get("reason")))

    print("\n===== 结论 =====")
    r1 = (code1 != 0) and ok_expected
    r2 = (code2 == 0)
    r3 = (code3 != 0)
    print("  第一轮 混编必须非 0：%s（exitCode=%d）" % ("PASS" if r1 else "FAIL", code1))
    print("  第二轮 全过必须 0  ：%s（exitCode=%d）" % ("PASS" if r2 else "FAIL", code2))
    print("  第三轮 假绿必须拦下：%s（exitCode=%d）" % ("PASS" if r3 else "FAIL", code3))
    all_ok = r1 and r2 and r3
    print("  合计：%s" % ("PASS" if all_ok else "FAIL"))
    print("  退出码汇总：%s" % LOGD)
    # 本实验脚本自身遵守 OBS-E2：不通过就非 0
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
