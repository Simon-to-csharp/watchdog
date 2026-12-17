# -*- coding: utf-8 -*-
"""2.1.24 总入口：既有六组 + 常规回归 + 本次三套新用例。

用法：
    python -X utf8 tests/run_e_suites_224.py [--only U,T,P] [--log-dir DIR]

与 `run_e_suites_223.py` 的关系：
  - 不修改、不复用 2.1.23 的入口与证据目录（历史报告不覆盖）；
  - 夹具与日志一律落在 `临时\\本次2.1.24-20261217\\` 下；
  - 沿用同一套 OBS-E2 语义（任一子套件非 0 → 总入口非 0），汇总表同格式。
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.dirname(HERE)
ROOT = os.path.dirname(SRC)
B224 = os.path.join(ROOT, "临时", "本次2.1.24-20261217")
B223 = os.path.join(ROOT, "临时", "本次2.1.23-20261217")
TMP122 = os.path.join(ROOT, "临时", "本次2.1.22-20261216")

# 本入口会挪走**本套件自己**的夹具残留（上一次跑失败留下的半截文件），
# 其他轮次的证据目录一律不碰。
OWN_FIXTURES = [
    os.path.join(B224, "v224-update"),
    os.path.join(B224, "v224-title"),
    os.path.join(B224, "v224-prompt"),
    os.path.join(B224, "e2-suites-224"),
]

# (组名, 脚本, 期望断言数或 None)
SUITES = [
    ("U224", "v224_update_accept.py", 34),
    ("T224", "v224_title_accept.py", 21),
    ("P224", "v224_prompt_accept.py", 14),
    # —— 既有回归（与 2.1.23 同一批脚本、同一批期望值）——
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
    ("v219c", "v219_cleanup_accept.py", None),
    ("v219s", "v219_spawn_attempts.py", None),
    ("v220", "v220_accept.py", None),
    ("v221", "v221_dl_slow.py", None),
    ("v218", "v218_accept.py", None),
]


def mv_own_fixtures(verbose=True):
    """只挪本入口自己的夹具残留；其他轮次目录一律不碰。"""
    moved, failed = [], []
    for p in OWN_FIXTURES:
        if not os.path.isdir(p):
            continue
        dst = p + ".bak-run224-%d" % int(time.time())
        try:
            shutil.move(p, dst)
            moved.append(os.path.basename(p))
        except OSError as exc:
            failed.append((p, str(exc)[:80]))
    if verbose:
        if moved:
            print("  已挪走本入口旧夹具（%d 个）：%s" % (len(moved), moved))
        if failed:
            print("  [警告] 以下夹具挪不动，可能导致假红，请手工处理：")
            for p, why in failed:
                print("    - %s（%s）" % (p, why))
        if not moved and not failed:
            print("  无本入口残留夹具")
    return moved, failed


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="")
    ap.add_argument("--log-dir", default="")
    args = ap.parse_args(argv)

    log_dir = args.log_dir or os.path.join(B224, "e2-suites-%d" % int(time.time()))
    os.makedirs(log_dir, exist_ok=True)
    only = {x.strip() for x in args.only.split(",") if x.strip()}

    mv_own_fixtures()

    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    # 隔离：不许把外部数据目录/端口/工具根带进子进程
    for k in ("DSH_WATCHDOG_DATA", "DSH_DISPATCH_HOME", "DSH_WATCHDOG_PORT",
              "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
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
        time.sleep(1.5)          # 让上一套的隔离实例/假上游端口完全释放
        log = os.path.join(log_dir, "%s.log" % tag)
        t0 = time.time()
        with io.open(log, "w", encoding="utf-8", newline="\n") as fh:
            proc = subprocess.run([sys.executable, "-X", "utf8", path],
                                  cwd=SRC, env=env, stdout=fh,
                                  stderr=subprocess.STDOUT, timeout=2400)
        rc = proc.returncode
        txt = io.open(log, encoding="utf-8", errors="replace").read()
        m = re.search(r"合计：(\d+)/(\d+) 通过", txt)
        if m:
            passed, ran = int(m.group(1)), int(m.group(2))
            failed = ran - passed
        elif "通过" in txt and "失败" in txt:
            m2 = re.search(r"通过\s*(\d+)，失败\s*(\d+)", txt)
            if m2:
                passed, failed = int(m2.group(1)), int(m2.group(2))
                ran = passed + failed
            else:
                passed = failed = ran = 0
        else:
            passed = sum(1 for ln in txt.splitlines() if ln.strip().startswith("PASS "))
            failed = sum(1 for ln in txt.splitlines() if ln.strip().startswith("FAIL "))
            ran = passed + failed
        rows.append((tag, script, expect, ran, passed, failed, rc))
        if rc != 0:
            worst = max(worst, rc)
        with io.open(os.path.join(log_dir, "%s.exitcode.json" % tag), "w",
                     encoding="utf-8", newline="\n") as fh:
            json.dump({"suite": tag, "script": script, "expected": expect,
                       "ran": ran, "passed": passed, "failed": failed,
                       "exitCode": rc, "log": log,
                       "seconds": round(time.time() - t0, 1)}, fh,
                      ensure_ascii=False, indent=2)
            fh.write("\n")

    print("# 2.1.24 总入口（%s）" % log_dir)
    print("%-8s %-32s %6s %6s %6s %6s %6s" %
          ("组", "脚本", "应跑", "实跑", "通过", "失败", "退出码"))
    for r in rows:
        print("%-8s %-32s %6s %6s %6s %6s %6s" % r)

    ok = sum(1 for r in rows if r[6] == 0)
    print("\n子套件 %d 个，全过 %d 个，总入口退出码 = %d" % (len(rows), ok, worst))
    with io.open(os.path.join(log_dir, "SUMMARY.json"), "w", encoding="utf-8",
                 newline="\n") as fh:
        json.dump({"rows": rows, "total": len(rows), "ok": ok,
                   "exitCode": worst, "round": "2.1.24"}, fh,
                  ensure_ascii=False, indent=2)
        fh.write("\n")
    return worst


if __name__ == "__main__":
    sys.exit(main())
