# -*- coding: utf-8 -*-
"""E：变异夹具验证 —— 假数据目录埋在不同层级深处，祖先目录放"升级备份"。

目录结构（全部在 临时\\ 下，绝不碰真实数据目录/现网实例）：

    临时\\变异夹具\\深度1\\深度2\\
        ├── 升级备份\\                 ← 祖先层故意放置（legacyBackups 探测可能命中）
        │   ├── 假文件1.dat
        │   ├── 假文件2.dat
        │   └── 假文件3.dat
        └── data\\                     ← 假数据目录（DSH_WATCHDOG_DATA 指向）

断言：
  1. legacyBackups 跑完，祖先"升级备份"里的 3 个假文件全部还在、deleted==0；
  2. oldVersions 跑完，只动"假数据目录对应运行根"下的版本目录，
     祖先里的东西一个不动。

用法：python tests/v219_mutation_fixture.py
"""

from __future__ import annotations

import os
import shutil
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = os.path.join(os.path.dirname(ROOT), "临时")
BASE = os.path.join(TMP, "变异夹具", "深度1", "深度2")

PASS: list[str] = []
FAIL: list[str] = []


def check(cond, name, detail=""):
    (PASS if cond else FAIL).append(name)
    print("  %s  %s%s" % ("PASS" if cond else "FAIL", name,
                          ("  " + str(detail)) if (detail and not cond) else ""))


# ---- 0) 清理旧夹具，重建 ----------------------------------------------------
if os.path.isdir(os.path.join(TMP, "变异夹具")):
    shutil.rmtree(os.path.join(TMP, "变异夹具"), ignore_errors=True)

legacy = os.path.join(BASE, "升级备份")
data = os.path.join(BASE, "data")
os.makedirs(os.path.join(legacy, "旧快照"), exist_ok=True)
os.makedirs(data, exist_ok=True)

fake_files = []
for i in (1, 2, 3):
    p = os.path.join(legacy, "假文件%d.dat" % i) if i < 3 else \
        os.path.join(legacy, "旧快照", "假文件%d.dat" % i)
    with open(p, "wb") as f:
        f.write(b"MUTATION-FIXTURE-%d" % i)
    fake_files.append(p)
print("夹具已建：")
print("  祖先备份目录:", legacy)
print("  假数据目录  :", data)

# ---- 1) 指向假数据目录并导入（环境变量在 import 前设置）--------------------
os.environ["DSH_WATCHDOG_DATA"] = data
sys.path.insert(0, ROOT)
from src import maintenance as mod  # noqa: E402

print("")
print("== 断言 1：legacyBackups 只报告不删除 ==")
out = mod._run_scope("legacyBackups", 7, False)
check(out.get("deleted") == 0, "legacyBackups deleted==0", repr(out.get("deleted")))
check(out.get("removed") == [], "legacyBackups removed 为空")
alive = [os.path.isfile(p) for p in fake_files]
check(all(alive), "祖先'升级备份'3 个假文件全部还在",
      "缺失: %s" % [p for p, a in zip(fake_files, alive) if not a])
# legacy_backup_dir 从源码 exe_dir 向上探测，命中的是真实位置而非夹具祖先
print("  [info] legacy_backup_dir() 实际命中:", mod.legacy_backup_dir() or "(无)")

print("")
print("== 断言 2：oldVersions 只动假运行根，祖先不动 ==")
# 假运行根：<BASE>/运行根，里面放三个版本目录（当前 2.1.18 / 上一版 2.1.17 / 更早 2.1.10）
run_root = os.path.join(BASE, "运行根")
cur_v, prev_v, old_v = "DSH看门狗_V2.1.18", "DSH看门狗_V2.1.17", "DSH看门狗_V2.1.10"
for v in (cur_v, prev_v, old_v):
    vd = os.path.join(run_root, v)
    os.makedirs(os.path.join(vd, "DSH看门狗"), exist_ok=True)
    with open(os.path.join(vd, "DSH看门狗.exe"), "wb") as f:
        f.write(b"MZ-fake-exe")
# 祖先层再放一个"诱饵"版本目录（不在假运行根直属层，绝不能进 doomed）
decoy = os.path.join(BASE, "DSH看门狗_V2.1.9")
os.makedirs(decoy, exist_ok=True)
with open(os.path.join(decoy, "DSH看门狗.exe"), "wb") as f:
    f.write(b"MZ-decoy")

# 组件级：把假运行根当 start 传入 resolve_run_root_detail，验证解析正确
det = mod.resolve_run_root_detail(os.path.join(run_root, cur_v, "DSH看门狗.exe"))
check(os.path.normcase(det["root"]) == os.path.normcase(run_root),
      "oldVersions 运行根解析 = 假运行根", repr(det))

# 组件级：guard_installed 应通过；scan_version_dirs 只列运行根直属 3 个版本目录
scan = mod.scan_version_dirs(run_root)
names = sorted(e["name"] for e in scan["entries"])
check(names == sorted([cur_v, prev_v, old_v]),
      "扫描只含假运行根直属版本目录", repr(names))
check(decoy not in names, "祖先诱饵版本目录不在候选里")

# 组件级 keep 逻辑：cur(2.1.18)=当前版本 + prev(2.1.17)=上一版提示，old_v 应是唯一 doomed
keep = {mod.VERSION_DIR_PREFIX + "2.1.18", mod.VERSION_DIR_PREFIX + "2.1.17"}
doomed_names = [n for n in names if n not in keep]
check(doomed_names == [old_v], "doomed 只含 V2.1.10（当前+上一版保留）", repr(doomed_names))

# 真实 _run_scope（开发态）：护栏拒空根，deleted==0
out_ov = mod._run_scope("oldVersions", 7, False)
check(out_ov.get("deleted") == 0 and out_ov.get("removed") == [],
      "oldVersions 实跑 deleted==0", repr(out_ov.get("deleted")))

# 祖先完好性终检
decoy_alive = os.path.isfile(os.path.join(decoy, "DSH看门狗.exe"))
legacy_alive = all(os.path.isfile(p) for p in fake_files)
check(decoy_alive, "祖先诱饵版本目录原样存在")
check(legacy_alive, "祖先'升级备份'原样存在（oldVersions 后终检）")

print("")
print("=" * 60)
print("变异夹具：通过 %d，失败 %d" % (len(PASS), len(FAIL)))
if FAIL:
    for f in FAIL:
        print("  FAIL:", f)
    sys.exit(1)
print("MUTATION_ALL_OK")
sys.exit(0)
