# -*- coding: utf-8 -*-
"""阶段 E（OBS-E2）：V1 六组 + 常规回归的**总入口**。

用法：
    python -X utf8 tests\run_e_suites_223.py [--only S65,S42] [--log-dir DIR]

语义（与 `_harness223` 一致）：
  - 逐个子套件跑，收集 `<suite>.exitcode.json`；
  - **任一子套件非 0 → 总入口非 0**（不会被「最后一个成功」掩盖）；
  - 汇总表打印「应跑/实跑/通过/失败/退出码」。
"""
from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.dirname(HERE)
ROOT = os.path.dirname(SRC)
B = os.path.join(ROOT, "临时", "本次2.1.23-20261217")
TMP122 = os.path.join(ROOT, "临时", "本次2.1.22-20261216")

# 夹具目录清单（R6-1：**枚举 13 套全部**，逐个对应脚本里的 TMP/join 定义）。
# 这些目录若残留且文件数超过 safe-delete 阈值（50），会让对应套件清理失败退 1 —— 属于**假红**，
# 与产品无关。总入口在开跑前自动挪走；挪不动的会打印**完整路径**提醒复跑者手工处理。
#
# 对照表（组 → 脚本 → 夹具）：
#   S65    v222_stage_cd_accept.py   TMP122/v222-cd-fixture
#   S42    v222_recovery_accept.py   TMP122/v222-fixture          ← 实际名不是 v222-recovery-fixture
#   S31    v222_rework_accept.py     TMP122/v222-rework-fixture
#   S14    v222_b4_rework2_accept.py TMP122/v222-b4-rework2-fixture
#   S19    v222_crw1_probe.py        TMP122/v222-crw1-fixture
#   SCROSS v222_crw1b_cross_owner.py TMP122/v222-crw1b-fixture
#   v217   v217_usage_accept.py      ROOT/临时/v217check
#   v223_c v223_c_testing_green.py   B/v223-c-testing
#   v223_d v223_d_obs_green.py       B/v223-d-obs
#   OBS1   v223_obs1_close.py        B/v223-b3-fixture
#   OBS2   v223_obs2_exit_codes.py   B/v223-b2-fixture
#   R      v223_r_pairing_red.py     B/v223-r-fixture
#   RO     v223_readonly_dir.py      B/v223-b4-fixture
STALE_FIXTURES = [
    # —— 2.1.22 阶段留下的六组夹具（TMP122）——
    os.path.join(TMP122, "v222-cd-fixture"),            # S65
    os.path.join(TMP122, "v222-fixture"),               # S42
    os.path.join(TMP122, "v222-rework-fixture"),        # S31
    os.path.join(TMP122, "v222-b4-rework2-fixture"),    # S14
    os.path.join(TMP122, "v222-crw1-fixture"),          # S19
    os.path.join(TMP122, "v222-crw1b-fixture"),         # SCROSS
    # —— v217 的夹具（在 ROOT/临时 下）——
    os.path.join(ROOT, "临时", "v217check"),            # v217
    # —— 2.1.23 本阶段各套夹具（B 下）——
    os.path.join(B, "v223-c-testing"),                  # v223_c
    os.path.join(B, "v223-c-ui"),                       # v223_c 的 UI 子目录（若被单独创建）
    os.path.join(B, "v223-d-obs"),                      # v223_d
    os.path.join(B, "v223-b3-fixture"),                 # OBS1
    os.path.join(B, "v223-b2-fixture"),                 # OBS2
    os.path.join(B, "v223-r-fixture"),                  # R
    os.path.join(B, "v223-b4-fixture"),                 # RO
]

# 兼容旧名（历史上可能用过；存在就一起挪，避免遗漏）
STALE_ALIASES = [
    os.path.join(TMP122, "v222-recovery-fixture"),
    os.path.join(TMP122, "v222-stage-cd-fixture"),
    os.path.join(TMP122, "v217check"),
]


def mv_stale_fixtures(verbose=True):
    """跑前把旧夹具挪走（safe-delete 阈值友好），返回已挪 / 失败两份清单。

    R6-1：清单覆盖 13 套的全部夹具；另外按 `*.bak-*` 也扫一遍（复盘时常见的残留命名）。
    """
    moved, failed = [], []
    candidates = list(STALE_FIXTURES) + list(STALE_ALIASES)
    # 顺带把同名前缀的 .bak-* 残留也挪走（不动证据文件，只动目录）
    for base in STALE_FIXTURES:
        parent = os.path.dirname(base)
        stem = os.path.basename(base)
        if not os.path.isdir(parent):
            continue
        try:
            for name in os.listdir(parent):
                if name.startswith(stem + ".bak") and os.path.isdir(
                        os.path.join(parent, name)):
                    candidates.append(os.path.join(parent, name))
        except OSError:
            pass

    seen = set()
    for p in candidates:
        key = os.path.normcase(os.path.abspath(p))
        if key in seen:
            continue
        seen.add(key)
        if not os.path.isdir(p):
            continue
        dst = p + ".bak-suiterun-%d" % int(time.time())
        try:
            shutil.move(p, dst)
            moved.append(os.path.basename(p))
        except OSError as exc:
            failed.append((p, str(exc)[:80]))
    if verbose:
        if moved:
            print("  已挪走旧夹具（%d 个）：%s" % (len(moved), moved))
        if failed:
            print("  [警告] 以下旧夹具挪不动，可能导致假红，请手工处理：")
            for p, why in failed:
                print("    - %s（%s）" % (p, why))
        if not moved and not failed:
            print("  无残留夹具（无需前置清理）")
    return moved, failed


# 契约 §4.1 六组身份 + 阶段 E 的常规回归
SUITES = [
    ("S65", "v222_stage_cd_accept.py", 65),
    ("S42", "v222_recovery_accept.py", 42),
    ("S31", "v222_rework_accept.py", 31),
    ("S14", "v222_b4_rework2_accept.py", 14),
    ("S19", "v222_crw1_probe.py", 19),
    ("SCROSS", "v222_crw1b_cross_owner.py", 3),
    ("v217", "v217_usage_accept.py", 20),
    ("v223_c", "v223_c_testing_green.py", 21),
    ("v223_d", "v223_d_obs_green.py", 86),
    ("OBS1", "v223_obs1_close.py", 11),
    ("OBS2", "v223_obs2_exit_codes.py", 14),
    ("R", "v223_r_pairing_red.py", 12),
    ("RO", "v223_readonly_dir.py", 7),
]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="")
    ap.add_argument("--log-dir", default="")
    args = ap.parse_args(argv)

    log_dir = args.log_dir or os.path.join(B, "e2-suites-%d" % int(time.time()))
    os.makedirs(log_dir, exist_ok=True)
    only = {x.strip() for x in args.only.split(",") if x.strip()}

    # E-R4-5：跑前自动挪旧夹具，避免复跑者踩 safe-delete 假红
    mv_stale_fixtures()

    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    for k in ("DSH_WATCHDOG_DATA", "DSH_DISPATCH_HOME", "DSH_WATCHDOG_PORT"):
        env.pop(k, None)

    rows = []
    worst = 0
    for tag, script, expect in SUITES:
        if only and tag not in only:
            continue
        path = os.path.join(HERE, script)
        if not os.path.isfile(path):
            rows.append((tag, script, expect, 0, 0, "MISSING", -1))
            worst = max(worst, 8)
            continue
        # 每套跑前等一会儿，避免上一套的隔离实例/假上游端口尚未完全释放
        time.sleep(1.5)
        log = os.path.join(log_dir, "%s.log" % tag)
        t0 = time.time()
        with io.open(log, "w", encoding="utf-8", newline="\n") as fh:
            proc = subprocess.run([sys.executable, "-X", "utf8", path],
                                  cwd=SRC, env=env, stdout=fh,
                                  stderr=subprocess.STDOUT, timeout=1800)
        rc = proc.returncode
        txt = io.open(log, encoding="utf-8", errors="replace").read()
        # harness 的 check 会 print 一次，finish() 又会把 lines 再打一遍，
        # 直接数行会翻倍。优先解析「合计：N/M 通过」；没有就退回数去重后的断言 id 行。
        import re as _re
        m = _re.search(r"合计：(\d+)/(\d+) 通过", txt)
        if m:
            passed, ran = int(m.group(1)), int(m.group(2))
            failed = ran - passed
        else:
            ids = set()
            for ln in txt.splitlines():
                s = ln.strip()
                if s.startswith("PASS ") or s.startswith("FAIL "):
                    ids.add(s.split(" ", 1)[1][:40])
            passed = sum(1 for ln in txt.splitlines()
                         if ln.strip().startswith("PASS "))
            failed = sum(1 for ln in txt.splitlines()
                         if ln.strip().startswith("FAIL "))
            ran = passed + failed
        rows.append((tag, script, expect, ran, passed, failed, rc))
        if rc != 0:
            worst = max(worst, rc)
        # 每个子套件的退出码落盘
        with io.open(os.path.join(log_dir, "%s.exitcode.json" % tag), "w",
                     encoding="utf-8", newline="\n") as fh:
            json.dump({"suite": tag, "script": script, "expected": expect,
                       "ran": ran, "passed": passed, "failed": failed,
                       "exitCode": rc, "log": log,
                       "seconds": round(time.time() - t0, 1)}, fh,
                      ensure_ascii=False, indent=2)
            fh.write("\n")

    print("# 阶段 E 总入口（%s）" % log_dir)
    print("%-8s %-32s %6s %6s %6s %6s %6s" %
          ("组", "脚本", "应跑", "实跑", "通过", "失败", "退出码"))
    for r in rows:
        print("%-8s %-32s %6s %6s %6s %6s %6s" % r)

    total = sum(1 for r in rows if r[6] == 0)
    print("\n子套件 %d 个，全过 %d 个，总入口退出码 = %d" % (len(rows), total, worst))
    with io.open(os.path.join(log_dir, "SUMMARY.json"), "w", encoding="utf-8",
                 newline="\n") as fh:
        json.dump({"rows": rows, "total": len(rows), "ok": total,
                   "exitCode": worst}, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    return worst


if __name__ == "__main__":
    sys.exit(main())
