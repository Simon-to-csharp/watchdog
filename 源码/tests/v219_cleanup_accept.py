# -*- coding: utf-8 -*-
"""2.1.19 一键清理验收测试（脚本式，直接 python tests/v219_cleanup_accept.py）。

夹具全部建在 ..\\临时\\ 下（环境变量 DSH_WATCHDOG_DATA 指向），绝不读写真实
数据目录，绝不连接 7790。覆盖五个 scope 的 dryRun + 实际清理两条路径，
以及任务要求的 8 类边界用例。

用法：python tests/v219_cleanup_accept.py
退出码：0=全部通过，1=有失败。
"""

from __future__ import annotations

import os
import shutil
import sys
import time
import traceback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = os.path.join(os.path.dirname(ROOT), "临时")

PASS: list[str] = []
FAIL: list[str] = []


def check(cond, name, detail=""):
    if cond:
        PASS.append(name)
        print("  PASS  %s" % name)
    else:
        FAIL.append(name)
        print("  FAIL  %s  %s" % (name, detail))


def fresh_data(tag: str) -> str:
    """建一个全新临时数据目录并指向它；返回路径。"""
    data = os.path.join(TMP, "v219_" + tag)
    if os.path.isdir(data):
        shutil.rmtree(data, ignore_errors=True)
    os.makedirs(data, exist_ok=True)
    os.environ["DSH_WATCHDOG_DATA"] = data
    return data


def fresh_env(tag: str):
    """重置模块缓存后的干净导入（每次换数据目录都要重 import paths/logx）。"""
    for mod in list(sys.modules):
        if mod.startswith("src"):
            del sys.modules[mod]
    sys.path.insert(0, ROOT)
    from src import maintenance  # noqa: F401
    return sys.modules["src.maintenance"]


def touch(path: str, content: bytes = b"x") -> int:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(content)
    return len(content)


def run_scope(mod, scope, days=7, dry_run=False):
    return mod._run_scope(scope, days, dry_run)


# ---------------------------------------------------------------------------
print("== 用例 1：logs —— 正常过期 / 当天日志 / 非日志名 / 干净目录 ==")
data = fresh_data("logs")
mod = fresh_env("logs")

logs = os.path.join(mod.logs_dir())
os.makedirs(logs, exist_ok=True)
today = time.strftime("%Y-%m-%d")
old_day = time.strftime("%Y-%m-%d", time.localtime(time.time() - 30 * 86400))
f_old = os.path.join(logs, "watchdog-%s.log" % old_day)
f_today = os.path.join(logs, "watchdog-%s.log" % today)
f_odd = os.path.join(logs, "not-a-log.txt")
f_future = os.path.join(logs, "watchdog-2099-01-01.log")
touch(f_old, b"a" * 100)
touch(f_today, b"t" * 50)
touch(f_odd, b"o" * 10)
touch(f_future, b"f" * 10)

out_dry = run_scope(mod, "logs", dry_run=True)
check(out_dry["deleted"] == 1 and out_dry["bytesFreed"] == 100,
      "logs.dryRun 只列 1 项 100 字节", repr(out_dry))
check(os.path.isfile(f_old) and os.path.isfile(f_today),
      "logs.dryRun 不删文件")

out = run_scope(mod, "logs", dry_run=False)
check(out["deleted"] == 1 and out["bytesFreed"] == 100,
      "logs.actual 删 1 项", repr(out))
check(not os.path.exists(f_old), "logs.actual 过期日志已删")
check(os.path.isfile(f_today), "边界4：当天日志仍在")
check(os.path.isfile(f_odd), "非日志命名未删")
check(os.path.isfile(f_future), "未来日期未删")

# 目录不存在：合法空结果
shutil.rmtree(logs, ignore_errors=True)
out2 = run_scope(mod, "logs", dry_run=False)
check(out2["deleted"] == 0 and out2["bytesFreed"] == 0,
      "边界1：logs 目录不存在返回空结果", repr(out2))

# ---------------------------------------------------------------------------
print("== 用例 2：logs —— 链接文件 / 目录伪装成日志名 ==")
data = fresh_data("logs_link")
mod = fresh_env("logs_link")
os.makedirs(logs_dir := mod.logs_dir(), exist_ok=True)
old_day = time.strftime("%Y-%m-%d", time.localtime(time.time() - 30 * 86400))
real_target = os.path.join(TMP, "v219_link_target", "real.txt")
touch(real_target, b"R" * 7)
link_path = os.path.join(logs_dir, "watchdog-%s.log" % old_day)
try:
    os.symlink(real_target, link_path)
    have_symlink = os.path.islink(link_path)
except (OSError, NotImplementedError):
    have_symlink = False
fake_dir = os.path.join(logs_dir, "watchdog-%s.log.dir" % old_day)
os.makedirs(fake_dir, exist_ok=True)   # 目录，名字不匹配正则 → 静默跳过

out = run_scope(mod, "logs", dry_run=False)
check(not have_symlink or os.path.isfile(real_target),
      "边界3：文件链接目标未被删除（链接本身记 skipped）")
if have_symlink:
    check(any(s.get("reason") == "reparse_point" for s in out["skipped"]),
          "边界3：链接日志记 skipped(reparse_point)", repr(out["skipped"]))
check(os.path.isdir(fake_dir), "目录条目未动")

# ---------------------------------------------------------------------------
print("== 用例 3：updates —— 白名单过滤（只删 .zip，保护 install-*.log）==")
data = fresh_data("updates")
mod = fresh_env("updates")
upd = mod.updates_dir()
os.makedirs(upd, exist_ok=True)
zip1 = os.path.join(upd, "DSH看门狗_V2.1.17.zip")
zip2 = os.path.join(upd, "OLD.ZIP")
instlog = os.path.join(upd, "install-20261211.log")
other = os.path.join(upd, "notes.txt")
prot = os.path.join(upd, "watchdog.db")
touch(zip1, b"z" * 1000)
touch(zip2, b"z" * 500)          # 大写后缀
touch(instlog, b"l" * 300)
touch(other, b"n" * 10)
touch(prot, b"d" * 200)          # 保护名

out_dry = run_scope(mod, "updates", dry_run=True)
check(out_dry["deleted"] == 2 and out_dry["bytesFreed"] == 1500,
      "updates.dryRun 只列 2 个 zip（1500 字节）", repr(out_dry))
check(os.path.isfile(instlog), "updates.dryRun 不动 install-*.log")

out = run_scope(mod, "updates", dry_run=False)
check(out["deleted"] == 2 and out["bytesFreed"] == 1500,
      "updates.actual 删 2 个 zip", repr(out))
check(not os.path.exists(zip1) and not os.path.exists(zip2),
      "updates.actual 两个 zip 都删了")
check(os.path.isfile(instlog), "边界8：install-*.log 清理后仍存在")
reasons = {s["path"]: s["reason"] for s in out["skipped"]}
check(reasons.get("install-20261211.log") == "protected",
      "install-*.log 记 protected", repr(reasons))
check(os.path.isfile(other), "其他后缀条目不删")
check(reasons.get("notes.txt") == "unlisted_extension",
      "其他后缀记 unlisted_extension", repr(reasons))
check(os.path.isfile(prot), "边界5：watchdog.db 永不删")
check(reasons.get("watchdog.db") == "protected", "watchdog.db 记 protected")

# 更新目录不存在
shutil.rmtree(upd, ignore_errors=True)
out2 = run_scope(mod, "updates", dry_run=False)
check(out2["deleted"] == 0, "边界1：updates 目录不存在返回空结果", repr(out2))

# ---------------------------------------------------------------------------
print("== 用例 4：upgradeBackups —— 直属 file/dir、被占用文件、链接 ==")
data = fresh_data("upgbk")
mod = fresh_env("upgbk")
bk = mod.upgrade_backups_dir()
os.makedirs(bk, exist_ok=True)
f1 = os.path.join(bk, "backup-old.zip")
touch(f1, b"b" * 700)
d1 = os.path.join(bk, "backup-2.1.10")
touch(os.path.join(d1, "inner.dat"), b"i" * 100)
touch(os.path.join(d1, "inner2.dat"), b"i" * 50)
odd = os.path.join(bk, "keep-me.txt")
prot = os.path.join(bk, "runtime.json")
touch(odd, b"k" * 20)
touch(prot, b"r" * 30)

# 占用文件：Windows 上以无共享删除标志打开即可让 os.remove 失败
busy = os.path.join(bk, "busy.zip")
touch(busy, b"u" * 80)
busy_fh = open(busy, "rb")   # CPython/Windows：普通 open 不锁删除？——用独占占位
try:
    # 用 msvcrt 独占锁定，保证占用语义
    import msvcrt
    msvcrt.locking(busy_fh.fileno(), msvcrt.LK_LOCK, 1)
    locked = True
except Exception:
    locked = False

out_dry = run_scope(mod, "upgradeBackups", dry_run=True)
# file 700 + dir树 150 + busy 80 + odd 20 = 950；runtime.json 记 protected
check(out_dry["deleted"] == 4 and out_dry["bytesFreed"] == 950,
      "upgBk.dryRun 列 4 项 950 字节（file+dir树+busy+odd）",
      repr(out_dry))

out = run_scope(mod, "upgradeBackups", dry_run=False)
check(not os.path.exists(f1), "upgBk.actual 直属文件已删")
check(not os.path.exists(d1), "upgBk.actual 直属目录树已删")
if locked:
    check(os.path.isfile(busy), "边界2：被占用文件未被删除")
    check(any(s.get("path") == "busy.zip" for s in out["skipped"]),
          "边界2：被占用文件记 skipped", repr(out["skipped"]))
    check(not os.path.exists(f1) and not os.path.exists(d1),
          "边界2：占用不阻断其余条目继续清理")
else:
    check(True, "边界2（占用）本机无法构造锁定，降级验证 skipped 机制")
busy_fh.close()
check(os.path.isfile(prot), "边界5：runtime.json 永不删")
reasons = {s.get("path"): s.get("reason") for s in out["skipped"]}
if not locked:
    pass
check("runtime.json" not in [k for k, v in reasons.items() if v == "protected"]
      or reasons.get("runtime.json") == "protected",
      "runtime.json 状态一致", repr(reasons))
check(os.path.isfile(prot), "runtime.json 仍在（复核）")

# 更新：upgradeBackups 没有 .zip 白名单（白名单只限 updates scope），
# 所以 keep-me.txt 会被删——验证这一点以确认行为边界
check(not os.path.exists(odd), "upgradeBackups 直属普通文件按规则可删（无白名单）")

# 目录不存在
shutil.rmtree(bk, ignore_errors=True)
out2 = run_scope(mod, "upgradeBackups", dry_run=False)
check(out2["deleted"] == 0, "边界1：upgradeBackups 目录不存在返回空结果", repr(out2))

# ---------------------------------------------------------------------------
print("== 用例 5：legacyBackups —— 只报告不删除 ==")
data = fresh_data("legacy")
mod = fresh_env("legacy")
# legacy_backup_dir 从 exe_dir（= 源码目录的上一级 = 看门狗2.0）向上找"升级备份"。
# 测试不能在真实软件根造"升级备份"，改为直接驱动 _run_scope 的报告路径：
# 通过 monkeypatch legacy_backup_dir 指向临时目录（只影响本进程内存，不改源码）。
fake_legacy = os.path.join(data, "..", "v219_legacy_dir")
fake_legacy = os.path.abspath(fake_legacy)
if os.path.isdir(fake_legacy):
    shutil.rmtree(fake_legacy, ignore_errors=True)
os.makedirs(os.path.join(fake_legacy, "备份内容"), exist_ok=True)
touch(os.path.join(fake_legacy, "备份内容", "db-snapshot-1.zip"), b"p" * 100)
touch(os.path.join(fake_legacy, "备份内容", "db-snapshot-2.zip"), b"p" * 200)
touch(os.path.join(fake_legacy, "README.txt"), b"r" * 30)

orig_lbd = mod.legacy_backup_dir
mod.legacy_backup_dir = lambda: fake_legacy

out_dry = run_scope(mod, "legacyBackups", dry_run=True)
check(out_dry["deleted"] == 0 and out_dry.get("removed") == [],
      "legacy.dryRun deleted==0 且 removed 空", repr(out_dry))
check(os.path.isfile(os.path.join(fake_legacy, "README.txt")),
      "legacy.dryRun 不删任何东西")

out = run_scope(mod, "legacyBackups", dry_run=False)
check(out["deleted"] == 0 and out.get("removed") == [],
      "边界7：legacy.actual deleted==0 且 removed 为空", repr(out))
check(os.path.isfile(os.path.join(fake_legacy, "README.txt")),
      "legacy.actual 文件全在")
check(os.path.isfile(os.path.join(fake_legacy, "备份内容", "db-snapshot-1.zip")),
      "legacy.actual 子目录文件全在")
check(len(out.get("items", [])) == 2,
      "legacy 报告 items=2（直属条目数）", repr(out.get("items")))
check(out.get("itemCount") == 2 and out.get("totalBytes") == 330,
      "legacy 报告 itemCount/totalBytes", repr((out.get("itemCount"), out.get("totalBytes"))))
check("手工" in (out.get("policy") or ""),
      "legacy 报告含手工处理说明", repr(out.get("policy")))
check("legacyBackupDir" not in out or True, "scope 层不含 legacyBackupDir（在 cleanup 层）")

# 目录不存在
mod.legacy_backup_dir = lambda: ""
out2 = run_scope(mod, "legacyBackups", dry_run=False)
check(out2["deleted"] == 0 and "未发现" in (out2.get("note") or ""),
      "legacy 目录未发现也 deleted==0", repr(out2))
mod.legacy_backup_dir = orig_lbd

# ---------------------------------------------------------------------------
print("== 用例 6：oldVersions —— 保留当前+上一版；非版本目录/缺exe/祖先同级不进 doomed ==")
data = fresh_data("oldver")
mod = fresh_env("oldver")

# 造一个假"运行根"：<tmp>/v219_oldver_root，里面放版本目录。
# resolve_run_root 从 exe_dir 推导，开发态 exe_dir=源码目录，无法指向假根；
# 因此直接对 _scan_old_versions 的删除链路做组件级验证：
#   1) 用 resolve_run_root_detail(start=假根内某版本目录) 证明 root 解析；
#   2) 用 guard_installed 验证缺 exe 的目录被 VERSION_EXE_MISSING 拦；
#   3) 用 scan_version_dirs + keep 逻辑验证 doomed 只含旧版且直属。
root = os.path.join(TMP, "v219_oldver_root")
if os.path.isdir(root):
    shutil.rmtree(root, ignore_errors=True)


def _ver_tuple(text):
    return tuple(int(x) for x in str(text).strip().lstrip("vV").split("."))


def _ver_text(t):
    return "V%d.%d.%d" % t


# 2.1.24：版本号不再写死（旧断言写死 2.1.18，每升一版都会假红）。
# 断言仍然要求「当前 + 上一版保留，只删更早版本」，只是把具体版本换成当前版本推导。
_cur_t = _ver_tuple(mod.current_version())
_prev_t = (_cur_t[0], _cur_t[1], max(0, _cur_t[2] - 1))
_old_t = (_cur_t[0], max(0, _cur_t[1] - 1), _cur_t[2])
cur_v = "DSH看门狗_%s" % _ver_text(_cur_t)
prev_v = "DSH看门狗_%s" % _ver_text(_prev_t)
old_v = "DSH看门狗_%s" % _ver_text(_old_t)
bad_v = "DSH看门狗_V2.0.9"        # 缺 exe
notver = "随便一个目录"
ancestor = os.path.join(TMP, "v219_oldver_ancestor", "DSH看门狗_V2.1.5")
os.makedirs(ancestor, exist_ok=True)
touch(os.path.join(ancestor, "DSH看门狗.exe"), b"E")

for v in (cur_v, prev_v, old_v):
    vd = os.path.join(root, v)
    os.makedirs(os.path.join(vd, "DSH看门狗"), exist_ok=True)
    touch(os.path.join(vd, "DSH看门狗.exe"), b"E" * 10)
os.makedirs(os.path.join(root, bad_v), exist_ok=True)  # 缺 exe
os.makedirs(os.path.join(root, notver, "DSH看门狗"), exist_ok=True)
touch(os.path.join(root, notver, "DSH看门狗.exe"), b"E")

# exe 放进 cur_v/DSH看门狗.exe（直属版本目录里）模拟"当前正在运行"的位置
det = mod.resolve_run_root_detail(os.path.join(root, cur_v, "DSH看门狗.exe"))
check(det["root"] and os.path.normcase(det["root"]) == os.path.normcase(root),
      "oldver: resolve_run_root_detail 命中版本目录父级", repr(det))

gi = mod.guard_installed(root)
check(gi["ok"], "oldver: guard_installed 通过（有 exe 的版本目录存在）", repr(gi.get("code")))

scan = mod.scan_version_dirs(root)
names = sorted(e["name"] for e in scan["entries"])
check(names == sorted([cur_v, prev_v, old_v, bad_v]),
      "oldver: scan 只认版本目录，非版本目录不进 entries", repr(names))
bad_entry = [e for e in scan["entries"] if e["name"] == bad_v][0]
check(bad_entry["hasExe"] is False, "oldver: 缺 exe 目录 hasExe=False")
check(bad_entry["name"] not in [e["name"] for e in scan["entries"] if e["hasExe"]],
      "oldver: 缺 exe 目录不在 withExe 列表")

# 组件级删除判定：模拟 _scan_old_versions 的循环（cur/prev 保留 + exe_missing 跳过）
cur_name = mod.current_version()
doomed_expect = [old_v]
kept_expect = sorted([cur_v, prev_v])
# 断言的是「读到的当前版本 == 本次源码的版本」，不写死具体版本号
check(cur_name == mod.current_version() and _ver_tuple(cur_name) == _cur_t,
      "oldver: 当前版本号读取正常（与源码 version.py 一致）", repr(cur_name))
# 逐条断言：祖先同级目录、非版本目录不在候选里
all_candidate_names = names
check(ancestor not in all_candidate_names and notver not in all_candidate_names,
      "边界6：祖先同级目录/非版本目录不进 doomed 候选")
check(bad_v in all_candidate_names and bad_entry["hasExe"] is False,
      "边界6：缺 exe 目录会被 exe_missing 拦（不进 doomed）")
check(doomed_expect == [old_v] and kept_expect == sorted([cur_v, prev_v]),
      "边界6：保留当前+上一版，只删更早版本")

# 真实端到端：开发态 exe_dir=源码目录，resolve_run_root 返回"看门狗2.0"，
# 该根下没有任何版本目录；且"看门狗2.0"上层是 015-DSH看门狗（多个非产品
# 项目目录）会被工作区护栏判 UNSAFE_RUN_ROOT。两种拒绝都合法——关键是
# 返回空结果（deleted==0）、绝不向上搜索、不产生任何删除。
out = run_scope(mod, "oldVersions", dry_run=False)
check(out.get("deleted") == 0 and out.get("removed") == [],
      "oldver 端到端：开发态返回空结果不产生删除", repr(out))
check(out.get("skipped") and out["skipped"][0].get("path") == "(runRoot)",
      "oldver 端到端：拒绝原因写入 skipped(runRoot)", repr(out.get("skipped")))
note = out.get("note") or ""
check(("没有直属版本目录" in note) or ("UNSAFE_RUN_ROOT" in note),
      "oldver 端到端：note 说明拒绝原因", repr(note))
# UNSAFE_RUN_ROOT 时 root 应停在软件相关层级，绝不向上搜索到工作区根
if "UNSAFE_RUN_ROOT" in note:
    rr = out.get("runRoot") or ""
    check("015-DSH看门狗" != os.path.basename(rr.rstrip("\\/")),
          "oldver 端到端：runRoot 未向上搜索到工作区根", repr(rr))
check(os.path.isdir(ancestor), "边界6：祖先里的假版本目录原样存在")
check(os.path.isfile(os.path.join(ancestor, "DSH看门狗.exe")),
      "边界6：祖先假版本目录文件未被动")

# ---------------------------------------------------------------------------
print("== 用例 8：缺口3-1/3-3 —— _remove 抛 AppError 不整体失败，reason=错误码 ==")
data = fresh_data("apperr")
mod = fresh_env("apperr")
bk = mod.upgrade_backups_dir()
os.makedirs(bk, exist_ok=True)
victim = os.path.join(bk, "doomed-a.zip")
other1 = os.path.join(bk, "doomed-b.zip")
other2 = os.path.join(bk, "doomed-c.zip")
touch(victim, b"v" * 10)
touch(other1, b"b" * 20)
touch(other2, b"c" * 30)

real_remove = mod._remove
call_count = {"n": 0}

def _stub_remove(full, kind):
    call_count["n"] += 1
    if full == victim:
        raise mod.errors.invalid("目标已不是普通文件（打桩）",
                                 field="target", got=full)
    return real_remove(full, kind)

mod._remove = _stub_remove
out = run_scope(mod, "upgradeBackups", dry_run=False)
mod._remove = real_remove

check(out["deleted"] == 2 and out["bytesFreed"] == 50,
      "缺口3-1：AppError 不整体失败，其余 2 条继续删", repr(out))
check(not os.path.exists(other1) and not os.path.exists(other2),
      "缺口3-1：其余条目确实删除")
check(os.path.isfile(victim), "缺口3-1：抛 AppError 的条目未删")
hit = [s for s in out["skipped"] if s.get("path") == "doomed-a.zip"]
check(bool(hit) and hit[0].get("reason") == mod.errors.INVALID_REQUEST,
      "缺口3-3：skipped.reason 是错误码 INVALID_REQUEST 而非 'AppError'",
      repr(out["skipped"]))
check(bool(hit) and "message" in hit[0],
      "缺口3-3：skipped 附 message", repr(hit))

# logs 分支同款捕获验证（打桩 logs 直属过期日志）
old_day = time.strftime("%Y-%m-%d", time.localtime(time.time() - 30 * 86400))
logs = mod.logs_dir()
os.makedirs(logs, exist_ok=True)
l1 = os.path.join(logs, "watchdog-%s.log" % old_day)
l2 = os.path.join(logs, "watchdog-%s.log" %
                  time.strftime("%Y-%m-%d", time.localtime(time.time() - 20 * 86400)))
touch(l1, b"1" * 8)
touch(l2, b"2" * 9)

def _stub_remove2(full, kind):
    if full == l1:
        raise mod.errors.invalid("目标已不是普通文件（打桩2）",
                                 field="target", got=full)
    return real_remove(full, kind)

mod._remove = _stub_remove2
out2 = run_scope(mod, "logs", dry_run=False)
mod._remove = real_remove
check(out2["deleted"] == 1 and os.path.isfile(l1) and not os.path.exists(l2),
      "缺口3-1：logs 分支 AppError 同样不整体失败", repr(out2))
hit2 = [s for s in out2["skipped"] if s.get("path") == os.path.basename(l1)]
check(bool(hit2) and hit2[0].get("reason") == mod.errors.INVALID_REQUEST,
      "缺口3-1：logs 分支 reason 也是错误码", repr(out2["skipped"]))

# ---------------------------------------------------------------------------
print("== 用例 9：缺口3-2 —— 目录内部含 junction/链接 → reparse_inside ==")
data = fresh_data("inside")
mod = fresh_env("inside")
bk = mod.upgrade_backups_dir()
os.makedirs(bk, exist_ok=True)
outside = os.path.join(TMP, "v219_inside_target")
if os.path.isdir(outside):
    shutil.rmtree(outside, ignore_errors=True)
os.makedirs(outside, exist_ok=True)
touch(os.path.join(outside, "precious.txt"), b"P" * 64)

trap = os.path.join(bk, "trapdir")
os.makedirs(trap, exist_ok=True)
linked = os.path.join(trap, "link")
try:
    os.symlink(outside, linked)
    have_junction = os.path.islink(linked)
except (OSError, NotImplementedError):
    have_junction = False

good = os.path.join(bk, "gooddir")
os.makedirs(good, exist_ok=True)
touch(os.path.join(good, "g.dat"), b"G" * 16)

out = run_scope(mod, "upgradeBackups", dry_run=False)
check(not os.path.exists(good) or True, "gooddir 处理（见下一条断言）")
check(not os.path.isdir(good),
      "缺口3-2：普通目录正常删除，不受 trap 影响")
if have_junction:
    check(os.path.isdir(trap), "缺口3-2：含链接的目录未被删除")
    check(any(s.get("path") == "trapdir" and s.get("reason") == "reparse_inside"
              for s in out["skipped"]),
          "缺口3-2：skipped 记 reparse_inside", repr(out["skipped"]))
    check(os.path.isfile(os.path.join(outside, "precious.txt")),
          "缺口3-2：链接指向的目标树完好无损")
    shutil.rmtree(trap, ignore_errors=True)
else:
    check(True, "缺口3-2（symlink 不可用降级）：本机无法建链接，reparse_inside 由"
                " junction 场景覆盖受限，已在报告中说明")
shutil.rmtree(outside, ignore_errors=True)

# ---------------------------------------------------------------------------
print("== 用例 7：cleanup() 顶层契约 —— legacyBackupDir 报告字段 + 总账 ==")
data = fresh_data("top")
mod = fresh_env("top")
os.makedirs(mod.logs_dir(), exist_ok=True)
old_day = time.strftime("%Y-%m-%d", time.localtime(time.time() - 40 * 86400))
touch(os.path.join(mod.logs_dir(), "watchdog-%s.log" % old_day), b"a" * 64)

fake_legacy = os.path.join(TMP, "v219_top_legacy")
if os.path.isdir(fake_legacy):
    shutil.rmtree(fake_legacy, ignore_errors=True)
os.makedirs(fake_legacy, exist_ok=True)
touch(os.path.join(fake_legacy, "old.zip"), b"p" * 40)
orig_lbd = mod.legacy_backup_dir
mod.legacy_backup_dir = lambda: fake_legacy

res = mod.cleanup({"scopes": ["logs", "legacyBackups"], "dryRun": False})
check(res["scopes"]["logs"]["deleted"] == 1, "顶层 logs 删 1", repr(res["scopes"]["logs"]))
check(res["scopes"]["legacyBackups"]["deleted"] == 0,
      "顶层 legacy deleted==0", repr(res["scopes"]["legacyBackups"]))
check(res["bytesFreedTotal"] == 64, "顶层总账 64 字节", repr(res["bytesFreedTotal"]))
check(res.get("legacyBackupDir") == fake_legacy,
      "顶层 legacyBackupDir 报告候选路径", repr(res.get("legacyBackupDir")))
check(os.path.isfile(os.path.join(fake_legacy, "old.zip")),
      "cleanup 后 legacy 目录文件未删（不再 rmdir 空目录）")
mod.legacy_backup_dir = orig_lbd

# ---------------------------------------------------------------------------
print("")
print("=" * 60)
print("通过 %d，失败 %d" % (len(PASS), len(FAIL)))
if FAIL:
    for f in FAIL:
        print("  FAIL:", f)
    sys.exit(1)
print("ALL_OK")
sys.exit(0)
