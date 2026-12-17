# -*- coding: utf-8 -*-
"""C5 UI 自检：真 tkinter 建窗 → 断言控件 → 窄窗尺寸 → 截图。

用 Python312（带 tkinter）。隔离数据目录 + 18868 端口，不碰现网。
"""
import io
import json
import os
import shutil
import subprocess
import sys
import time

SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(SRC)
TMP = os.path.join(ROOT, "临时", "本次2.1.23-20261217", "v223-c-ui")
PORT = 18868
RES = []


def ck(name, cond, extra=""):
    RES.append((name, bool(cond)))
    print(("  PASS " if cond else "  FAIL ") + name + (("  " + str(extra)) if extra else ""))


def main() -> int:
    print("# 2.1.23 阶段 C · UI 自检（真 tkinter）")
    if os.path.isdir(TMP):
        shutil.rmtree(TMP, ignore_errors=True)
    os.makedirs(TMP, exist_ok=True)
    data_dir = os.path.join(TMP, "data")
    os.makedirs(data_dir, exist_ok=True)
    with io.open(os.path.join(data_dir, "runtime.json"), "w", encoding="utf-8",
                 newline="\n") as fh:
        json.dump({"port": PORT, "apiVersion": "2", "protocolVersion": "2"}, fh)
    shot = os.path.join(TMP, "ui-2.1.23.png")
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["DSH_WATCHDOG_DATA"] = data_dir
    # app.py --selftest：建窗 → 断言控件 → 截图 → 退出
    cmd = [sys.executable, os.path.join(SRC, "app.py"), "--selftest",
           "--port", str(PORT), "--data-dir", data_dir, "--no-tray", "--shot", shot]
    print("运行：%s" % " ".join(cmd))
    p = subprocess.run(cmd, cwd=SRC, env=env, capture_output=True, timeout=180)
    out = p.stdout.decode("utf-8", "replace")
    err = p.stderr.decode("utf-8", "replace")
    log = os.path.join(TMP, "ui-selftest.log")
    with io.open(log, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(out + ("\n--- stderr ---\n" + err if err.strip() else ""))
    print("退出码=%s" % p.returncode)
    print(out.strip()[-1200:])
    ck("C5-1 app.py --selftest 退出码 0（41→53 键控件全在、截图成功）", p.returncode == 0,
       "rc=%s" % p.returncode)
    ck("C5-2 截图已生成", os.path.isfile(shot),
       "%d 字节" % (os.path.getsize(shot) if os.path.isfile(shot) else 0))
    ck("C5-3 自检输出无「缺控件」", "缺控件" not in out, "")

    # 直接检查 REQUIRED_WIDGETS 数量与新增键（不依赖 GUI 启动）
    sys.path.insert(0, SRC)
    from src import ui_app  # noqa: E402
    keys = ui_app.REQUIRED_WIDGETS
    testing_keys = [k for k in keys if "testing" in k]
    ck("C5-4 ROLE_KEYS 三个角色", list(ui_app.ROLE_KEYS) == ["thinking", "coding", "testing"],
       list(ui_app.ROLE_KEYS))
    ck("C5-5 标签含「测试」", ui_app.ROLE_LABELS.get("testing") == "测试",
       ui_app.ROLE_LABELS.get("testing"))
    ck("C5-6 采样键表含 testing 的 4 个键", len(testing_keys) == 4, testing_keys)
    ck("C5-7 采样键表含 role_sum_testing（摘要区第三行）",
       "role_sum_testing" in keys, "")
    ck("C5-8 采样键表含 roles_save_default（显式保存默认）",
       "roles_save_default" in keys, "")
    ck("C5-9 控件总数 = 53（原 48 + 5）", len(keys) == 53, len(keys))

    print("\n===== 结果 =====")
    passed = sum(1 for _, ok in RES if ok)
    for n, ok in RES:
        print(("PASS " if ok else "FAIL ") + n)
    print("合计：%d/%d 通过" % (passed, len(RES)))
    return 0 if passed == len(RES) else 1


if __name__ == "__main__":
    sys.exit(main())
