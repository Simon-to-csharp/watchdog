# -*- coding: utf-8 -*-
# 管什么：一条命令重打出与交付一致的 zip —— 版本一致性校验、PyInstaller 打包、随包文档拷贝、
#         统一父目录压缩、zip 结构自检。
# 不管什么：不跑接口回归（tests/m3_api.py 单独跑）、不改版本号、不删历史 zip。
"""DSH 看门狗打包脚本（可复现）。

用法：
  python build.py                          # 完整重打：校验版本 → PyInstaller → 拷文档 → 打 zip → 自检
  python build.py --skip-build             # 复用现有 dist（只重拷文档、重写构建元数据 + 重打 zip）
  python build.py --out out/wd.zip         # 指定 zip 输出位置

产物结构（zip 内统一父目录，解压不会把 1000 个文件倒进下载目录）：
  DSH看门狗/DSH看门狗.exe
  DSH看门狗/_internal/...
  DSH看门狗/使用说明.md        <- 源 文档/README-给使用者.md
  DSH看门狗/VERSION.txt        <- 源 VERSION.txt（内容与文件名版本一致）
  DSH看门狗/新机部署验收.md    <- 源 文档/新机部署验收.md
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile

ROOT = os.path.dirname(os.path.abspath(__file__))
UPPER = os.path.dirname(ROOT)                  # 看门狗2.0（版本根目录）
LIBS = os.path.join(ROOT, "libs")              # 依赖随源码走（1.0/2.0 各一份）
DOCS = os.path.join(UPPER, "文档")             # 文档层在版本根下
APP_NAME = "DSH看门狗"
EXE_NAME = APP_NAME + ".exe"
SPEC = os.path.join(ROOT, "DSH看门狗.spec")
TEMP_BUILD = os.path.join(UPPER, "临时", "构建")   # 中间产物不许落 源码\（五层整洁）
DIST = os.path.join(TEMP_BUILD, "dist")
WORK = os.path.join(TEMP_BUILD, "build")
DIST_APP = os.path.join(DIST, APP_NAME)
VERSION_FILE = os.path.join(ROOT, "VERSION.txt")

# 2.1.6：随包注入的升级脚本二件套来自**软件根**（UPPER 的上一级），不是源码目录里的副本。
# build.py 必须按这份真实来源算摘要，否则登记值与包内文件对不上——2.1.4 就是这么坏的。
UPDATER_SRC_DIR = os.path.dirname(UPPER)
UPDATER_PS1 = os.path.join(UPDATER_SRC_DIR, "升级看门狗.ps1")
UPDATER_BAT = os.path.join(UPDATER_SRC_DIR, "升级看门狗.bat")
TRUST_FILE = os.path.join(ROOT, "assets", "trusted_updater.json")

# (源文件, zip 内文件名)。WorkBuddy 验收要求前三个必须随包。
# 2.0.12 提示词收敛：prompt 接口按 kind 各读一份独立正文，随包拷这两份。
# 旧的 `看门狗2.0-上手提示词.md` 不再随包，也不再是必需条目（仓库里保留为历史归档）。
PROMPT_DOCS = ["文档/提示词-DSH.md", "文档/提示词-WorkBuddy.md"]
DOC_MAP = [
    (os.path.join(DOCS, "README-给使用者.md"), "使用说明.md"),
    (VERSION_FILE, "VERSION.txt"),
    (os.path.join(DOCS, "新机部署验收.md"), "新机部署验收.md"),
] + [(os.path.join(DOCS, rel.split("/")[-1]), rel) for rel in PROMPT_DOCS] + [
    # 2.1.6：升级脚本二件套也进构建流程（此前靠手工注入，导致登记与包内文件对不上）
    (UPDATER_PS1, "升级看门狗.ps1"),
    (UPDATER_BAT, "升级看门狗.bat"),
]
REQUIRED_ENTRIES = [
    APP_NAME + "/" + EXE_NAME,
    APP_NAME + "/使用说明.md",
    APP_NAME + "/VERSION.txt",
    APP_NAME + "/新机部署验收.md",
] + [APP_NAME + "/" + rel for rel in PROMPT_DOCS] + [
    APP_NAME + "/_internal/assets/openapi.json",
    APP_NAME + "/_internal/assets/buildinfo.json",
    APP_NAME + "/升级看门狗.ps1",
    APP_NAME + "/升级看门狗.bat",
    APP_NAME + "/_internal/assets/trusted_updater.json",
]


def read_version() -> str:
    with open(VERSION_FILE, "r", encoding="utf-8") as fh:
        ver = fh.read().strip()
    if not re.fullmatch(r"V\d+\.\d+\.\d+", ver):
        raise SystemExit("VERSION.txt 内容不是 Vx.y.z 形式：%r" % ver)
    return ver


def check_app_version(ver: str) -> None:
    """版本唯一来源是 src/version.py；必须与 VERSION.txt 一致，否则包名和 /status 会对不上。"""
    path = os.path.join(ROOT, "src", "version.py")
    if not os.path.isfile(path):
        path = os.path.join(ROOT, "app.py")
    with open(path, "r", encoding="utf-8") as fh:
        text = fh.read()
    m = re.search(r'VERSION\s*=\s*"([^"]+)"', text) or \
        re.search(r'APP_VERSION\s*=\s*"([^"]+)"', text)
    if not m:
        raise SystemExit("src/version.py 里找不到 VERSION 常量")
    if "V" + m.group(1) != ver:
        raise SystemExit("版本不一致：src/version.py VERSION=%s，VERSION.txt=%s" % (m.group(1), ver))


def write_contract(ver: str) -> None:
    """打包前重生成 assets/openapi.json：契约必须与本版 ROUTE_SPECS 完全一致。

    运行期 contract.document() 只读这份静态文件并与注册比对，所以每次改路由都必须重生成，
    否则 /openapi.json 会 503 CONTRACT_UNAVAILABLE（2.0.7 就是靠手工生成，2.0.8 起进构建流程）。
    """
    sys.path.insert(0, ROOT)
    from src import contract
    path = os.path.join(ROOT, "assets", "openapi.json")
    contract.write_document(path, ver[1:] if ver.startswith("V") else ver)
    with open(path, "r", encoding="utf-8") as fh:
        doc = json.load(fh)
    print("[0/4] 契约已重生成：assets/openapi.json（paths=%d，version=%s）"
          % (len(doc.get("paths") or {}), (doc.get("info") or {}).get("version")))


def run_pyinstaller() -> None:
    if not os.path.isdir(LIBS):
        raise SystemExit("依赖目录不存在：%s（PyInstaller/pystray 在其中）" % LIBS)
    if not os.path.isfile(SPEC):
        raise SystemExit("spec 不存在：%s" % SPEC)
    os.makedirs(TEMP_BUILD, exist_ok=True)
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join([LIBS, ROOT])
    env["PYTHONIOENCODING"] = "utf-8"
    cmd = [sys.executable, "-m", "PyInstaller", SPEC, "--noconfirm",
           "--distpath", DIST, "--workpath", WORK]
    print("[1/4] PyInstaller: " + " ".join(cmd))
    t0 = time.time()
    proc = subprocess.run(cmd, cwd=ROOT, env=env)
    if proc.returncode != 0:
        raise SystemExit("PyInstaller 失败，退出码 %d（中间日志在 ..\\临时\\构建\\build\\）" % proc.returncode)
    print("      ok，耗时 %.1fs" % (time.time() - t0))


def _sha256_file(path: str) -> str:
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def write_trust_manifest(ver: str) -> str:
    """按**将被注入包内**的那份升级脚本重算摘要，写 assets/trusted_updater.json。

    为什么要重算：客户端只执行摘要与登记值一致的升级脚本。登记滞后一版，那一版的
    "更新"按钮就永久装不上（503 updater_digest_mismatch），只能手动跑脚本。
    2.1.4 的包就是这么坏的：包内脚本 4f582e32、登记 5972914b。
    """
    for path in (UPDATER_PS1, UPDATER_BAT):
        if not os.path.isfile(path):
            raise SystemExit("找不到升级脚本：%s（随包二件套必须存在于软件根）" % path)
    ps1_sha = _sha256_file(UPDATER_PS1)
    bat_sha = _sha256_file(UPDATER_BAT)
    doc = {
        "sha256": ps1_sha,
        "batSha256": bat_sha,
        "version": ver,
        "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "note": "本包内升级脚本的登记摘要。客户端只执行摘要匹配的这份；"
                "下载包内的同名单脚本不作为本次安装入口。",
        "source": "build.py 打包时按软件根的 升级看门狗.ps1 计算",
    }
    os.makedirs(os.path.dirname(TRUST_FILE), exist_ok=True)
    tmp = TRUST_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(doc, fh, ensure_ascii=False, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, TRUST_FILE)
    print("      trusted_updater.json <- %s（sha256=%s… version=%s）"
          % (os.path.relpath(UPDATER_PS1, UPDATER_SRC_DIR), ps1_sha[:16], ver))
    return ps1_sha


def stage_docs(ver: str) -> None:
    if not os.path.isfile(os.path.join(DIST_APP, EXE_NAME)):
        raise SystemExit("dist 里没有 %s，先跑一次完整打包（去掉 --skip-build）" % EXE_NAME)
    print("[2/4] 拷随包文档到 dist\\%s\\" % APP_NAME)
    for src, name in DOC_MAP:
        if not os.path.isfile(src):
            raise SystemExit("缺文档：%s" % src)
        dst = os.path.join(DIST_APP, name)
        parent = os.path.dirname(dst)
        if parent:
            os.makedirs(parent, exist_ok=True)
        if name == "VERSION.txt":
            with open(dst, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(ver + "\n")
        else:
            shutil.copyfile(src, dst)
        print("      %s -> %s" % (os.path.relpath(src, ROOT), name))
    write_buildinfo(ver)


def stage_tools() -> None:
    """2.1.22：派活工具随包——提示词 5.1 节引用的是包内 `_tools\\dispatch.py`。

    只带 dispatch.py；`派活台账.md` 和 `.results\\` 是运行时产物，不进包。
    缺文件直接失败：漏了它就出现「提示词指向包内不存在的工具」。
    """
    src = os.path.join(UPPER, "_tools", "dispatch.py")
    if not os.path.isfile(src):
        raise SystemExit("缺派活工具：%s（提示词 5.1 节会引用它，不能漏）" % src)
    dst_dir = os.path.join(DIST_APP, "_tools")
    os.makedirs(dst_dir, exist_ok=True)
    dst = os.path.join(dst_dir, "dispatch.py")
    shutil.copyfile(src, dst)
    print("      _tools\\dispatch.py -> _tools/dispatch.py")


def write_buildinfo(ver: str) -> None:
    """写包内构建元数据：/v2/meta 的 buildTimeUtc/buildId/sourceBuild 全靠它。

    onedir 包把 assets 目录放进 _internal/assets，所以写这里（与 openapi.json 同目录）。
    """
    assets = os.path.join(DIST_APP, "_internal", "assets")
    if not os.path.isdir(assets):
        raise SystemExit("dist 里没有 _internal\\assets\\，包结构异常：%s" % assets)
    info = {
        "version": ver[1:] if ver.startswith("V") else ver,
        "buildId": time.strftime("%Y%m%d%H%M%S", time.gmtime()) + "-" + ("%06x" % (int(time.time() * 1000) & 0xFFFFFF)),
        "buildTimeUtc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    path = os.path.join(assets, "buildinfo.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(info, fh, ensure_ascii=False, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)
    print("      buildinfo.json -> _internal/assets/buildinfo.json（version=%s buildId=%s）"
          % (info["version"], info["buildId"]))


def make_zip(zip_path: str) -> int:
    print("[3/4] 打 zip：%s" % zip_path)
    if os.path.exists(zip_path):
        os.remove(zip_path)
    count = 0
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for dirpath, dirnames, filenames in os.walk(DIST_APP):
            dirnames.sort()
            filenames.sort()
            for fn in filenames:
                full = os.path.join(dirpath, fn)
                rel = os.path.relpath(full, DIST_APP).replace(os.sep, "/")
                zf.write(full, APP_NAME + "/" + rel)
                count += 1
    return count


def verify_zip(zip_path: str, ver: str) -> None:
    print("[4/4] 结构自检")
    with zipfile.ZipFile(zip_path) as zf:
        names = zf.namelist()
        missing = [n for n in REQUIRED_ENTRIES if n not in names]
        internal = [n for n in names if n.startswith(APP_NAME + "/_internal/")]
        stray = [n for n in names if "/" not in n]
        ver_txt = zf.read(APP_NAME + "/VERSION.txt").decode("utf-8").strip()
    print("      条目数=%d  体积=%.1f MB" % (len(names), os.path.getsize(zip_path) / 1048576.0))
    print("      namelist 前 10 条：")
    for n in names[:10]:
        print("        " + n)
    print("      _internal 条目=%d  顶层散落文件=%d" % (len(internal), len(stray)))
    print("      包内 VERSION.txt=%s（期望 %s）" % (ver_txt, ver))
    # 2.1.6：回读包内升级脚本，重新算摘要，必须与包内登记的 trusted_updater.json 一致。
    # 这一条是硬门禁：不一致就直接让 build 失败，绝不产出"更新按钮装不上"的包。
    trust_line = ""
    try:
        with zipfile.ZipFile(zip_path) as zf:
            ps1_bytes = zf.read(APP_NAME + "/升级看门狗.ps1")
            trust_raw = zf.read(APP_NAME + "/_internal/assets/trusted_updater.json")
        import hashlib
        actual = hashlib.sha256(ps1_bytes).hexdigest()
        trust = json.loads(trust_raw.decode("utf-8"))
        registered = (trust.get("sha256") or "").strip().lower()
        if not registered:
            trust_line = "缺 sha256 字段"
        elif actual != registered:
            trust_line = "登记=%s… 包内=%s…" % (registered[:16], actual[:16])
        else:
            trust_line = ""
            print("      [信任摘要] PASS：登记 = 包内脚本 = %s…（64 位全等）" % actual[:16])
    except KeyError as exc:
        trust_line = "包内缺文件 %s" % exc
    except Exception as exc:  # noqa: BLE001 解析失败也算失败
        trust_line = "%s: %s" % (type(exc).__name__, exc)

    legacy = [n for n in names if n.endswith("/文档/看门狗2.0-上手提示词.md")]
    bad = []
    if trust_line:
        bad.append("信任摘要不一致（%s）——该包的\"更新\"按钮会装不上" % trust_line)
    if legacy:
        bad.append("旧教材仍被打进包（2.0.12 起不再随包）：%s" % ", ".join(legacy))
    if missing:
        bad.append("缺必需条目：%s" % ", ".join(missing))
    if stray:
        bad.append("顶层有散落文件（应全部在 %s\\ 下）：%s" % (APP_NAME, ", ".join(stray)))
    if not internal:
        bad.append("没有 _internal\\，包不完整")
    if ver_txt != ver:
        bad.append("包内 VERSION.txt 与版本号不一致")
    if bad:
        raise SystemExit("自检失败：" + "；".join(bad))
    print("      PASS：统一父目录 + 随包文档（含两份角色提示词）+ VERSION 一致")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="DSH 看门狗可复现打包脚本")
    ap.add_argument("--skip-build", action="store_true", help="跳过 PyInstaller，复用 ..\\临时\\构建\\dist\\（需先完整打过一次）")
    ap.add_argument("--out", default=None, help="zip 输出路径（默认 ..\\发布包\\DSH看门狗_<版本>.zip）")
    ap.add_argument("--no-trust-rewrite", action="store_true",
                    help="只用现有 assets/trusted_updater.json，不重新生成（自检用：验门禁真会拦错）")
    args = ap.parse_args(list(sys.argv[1:] if argv is None else argv))

    ver = read_version()
    check_app_version(ver)
    zip_path = args.out or os.path.join(UPPER, "发布包", "DSH看门狗_%s.zip" % ver)
    print("版本 %s，zip -> %s" % (ver, zip_path))

    write_contract(ver)
    # 必须在 PyInstaller 之前写：assets/ 会被 spec 原样打进 _internal/assets
    if args.no_trust_rewrite:
        print("[0.5/4] 跳过信任登记生成（--no-trust-rewrite，只用现有登记）")
    else:
        print("[0.5/4] 生成升级脚本信任登记")
        write_trust_manifest(ver)
    if not args.skip_build:
        run_pyinstaller()
    stage_docs(ver)
    stage_tools()
    count = make_zip(zip_path)
    print("[3/4] ok，写入 %d 个条目" % count)
    verify_zip(zip_path, ver)
    print("完成：%s" % zip_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
