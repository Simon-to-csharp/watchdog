# -*- coding: utf-8 -*-
# 管什么：把更新包流式下载到用户独占缓存，边写边算 SHA-256，校验大小与摘要后原子改名。
#         失败/取消清掉半包；不发安装、不起进程。
# 不管什么：不执行任何脚本（安装由已登记的 升级看门狗.ps1 负责）、不解压、不改安装目录。
"""更新包下载与校验（方案 §4「三个用户动作」第二步）。

要点：
- 只从清单给的 URL 下载（清单本身已过 update_check 校验）；
- 流式写 <name>.part，边写边算摘要，内存里不攒整包；
- 实际字节数必须 == 清单 size，SHA-256 必须 == 清单 sha256；
- 校验通过后 os.replace 原子改名，界面上才变成"待安装"；
- 取消或校验失败删除半包，不留可误用文件；
- 同一个 URL 的并发下载共用一次任务（按 path 加锁），不重复拉。
"""

from __future__ import annotations

import hashlib
import os
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import errors, logx
from . import update_check as uc

# 同一目标的下载互斥：重复点击"下载并校验"不会起两个流
_locks: dict = {}
_locks_guard = threading.Lock()
_progress: dict = {}


def _lock_for(key: str) -> threading.Lock:
    with _locks_guard:
        lk = _locks.get(key)
        if lk is None:
            lk = _locks[key] = threading.Lock()
        return lk


def progress(key: str) -> dict:
    with _locks_guard:
        return dict(_progress.get(key) or {})


def _set_progress(key: str, **kw) -> None:
    with _locks_guard:
        cur = _progress.setdefault(key, {})
        cur.update(kw)
        cur["updatedAt"] = int(time.time() * 1000)


def _ssl_context():
    ctx = ssl.create_default_context()
    try:
        ctx.load_default_certs()
    except Exception:  # noqa: BLE001
        pass
    return ctx


def target_path(version: str) -> str:
    """下载落点：<数据目录>/updates/DSH看门狗_V<version>.zip（缓存，不入库）。"""
    root = uc.cache_dir()
    os.makedirs(root, exist_ok=True)
    return os.path.join(root, "DSH看门狗_V%s.zip" % version)


def download(version: str, url: str, sha256: str, size: int,
             job_key: str | None = None, cancel: threading.Event | None = None) -> dict:
    """下载并校验。返回 {path, bytes, sha256, verified}。

    已有同版本且校验通过的文件直接复用（不重复拉）。
    任何失败清理 .part 并抛错；错误码沿用更新语义（502 内容不符 / 503 网络）。
    """
    key = job_key or ("%s|%s" % (version, url))
    final = target_path(version)
    expect_sha = (sha256 or "").strip().lower()
    expect_size = int(size or 0)

    # 已存在且已验过：直接复用
    if os.path.isfile(final):
        got = _file_digest(final)
        if got == expect_sha and os.path.getsize(final) == expect_size:
            _set_progress(key, state="ready", bytes=expect_size, total=expect_size)
            return {"path": final, "bytes": expect_size, "sha256": got, "verified": True,
                    "reused": True}

    lk = _lock_for(key)
    if not lk.acquire(blocking=False):
        # 已在下载：等它结束（不让界面卡住，最多等到超时）
        lk.acquire()
        lk.release()
        return download(version, url, sha256, size, job_key=key, cancel=cancel)

    part = final + ".part"
    try:
        uc.check_url(url, allow_asset=True)
        _set_progress(key, state="downloading", bytes=0, total=expect_size)
        digest = hashlib.sha256()
        written = 0
        # 同 update_check：opener.open 不接收 context=，SSLContext 要挂 HTTPSHandler
        opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=_ssl_context()),
            uc._RedirectGuard(allow_asset=True))
        # 中文文件名必须百分号编码：urllib 内部对 URL 做 ascii 编码，
        # 我们的包名是「DSH看门狗_Vx.y.z.zip」，不编码会抛 UnicodeEncodeError。
        url = urllib.parse.quote(url, safe=":/?#[]@!$&'()*+,;=%~")
        req = urllib.request.Request(url, headers={
            "User-Agent": "DSH-Watchdog/%s (+local update download)" % uc.CURRENT_VERSION,
            "Accept": "application/octet-stream",
        })
        try:
            with opener.open(req, timeout=uc.TIMEOUT_SEC) as resp:
                uc.check_url(resp.geturl(), allow_asset=True)
                with open(part, "wb") as fh:
                    while True:
                        if cancel is not None and cancel.is_set():
                            raise _cancelled()
                        chunk = resp.read(64 * 1024)
                        if not chunk:
                            break
                        written += len(chunk)
                        if expect_size and written > expect_size:
                            # 超过清单声明大小：立即中止，不写满磁盘
                            raise uc._invalid("size_exceeded", expected=expect_size)
                        fh.write(chunk)
                        digest.update(chunk)
                        _set_progress(key, state="downloading", bytes=written, total=expect_size)
        except urllib.error.HTTPError as exc:
            raise uc._unavailable("download_http_%d" % exc.code)
        except ssl.SSLError as exc:
            raise uc._unavailable("download_tls", reason=type(exc).__name__)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if isinstance(exc, _Cancelled):
                raise
            raise uc._unavailable("download_network", reason=type(exc).__name__)

        # 校验：大小与摘要都要对上，任何一项不符都不许改名
        if expect_size and written != expect_size:
            raise uc._invalid("size_mismatch", expected=expect_size, actual=written)
        got_sha = digest.hexdigest()
        if expect_sha and got_sha != expect_sha:
            raise uc._invalid("sha256_mismatch", expected=expect_sha[:16] + "…",
                              actual=got_sha[:16] + "…")
        # 结构自检：单一顶层目录、exe、_internal、VERSION 同版
        _verify_zip_structure(part, version)
        os.replace(part, final)
        _set_progress(key, state="ready", bytes=written, total=expect_size)
        logx.log("update.download", "更新包已下载并校验", version=version, bytes=written,
                 sha256=got_sha[:16])
        return {"path": final, "bytes": written, "sha256": got_sha, "verified": True,
                "reused": False}
    except BaseException:
        _cleanup(part)
        _set_progress(key, state="failed")
        raise
    finally:
        lk.release()


class _Cancelled(Exception):
    pass


def _cancelled():
    return _Cancelled("download cancelled")


def _cleanup(path: str) -> None:
    for p in (path, path + ".part"):
        try:
            if os.path.isfile(p):
                os.remove(p)
        except OSError:
            pass


def _file_digest(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _verify_zip_structure(path: str, version: str) -> None:
    """方案 §4「传输与内容验证」的包结构门禁。

    拒绝：路径穿越、盘符、链接、大小写重名、异常展开量；
    要求：单一顶层 DSH看门狗/、exe、非空 _internal/、VERSION.txt 与清单同版、两份教材、脚本二件套。
    """
    import zipfile
    max_total = 2 * 1024 * 1024 * 1024
    try:
        zf = zipfile.ZipFile(path)
    except zipfile.BadZipFile:
        raise uc._invalid("zip_bad")
    with zf:
        names = zf.namelist()
        if not names:
            raise uc._invalid("zip_empty")
        total = 0
        seen_lower = {}
        for info in zf.infolist():
            n = info.filename
            if n.startswith("/") or ".." in n.replace("\\", "/").split("/"):
                raise uc._invalid("zip_path_traversal", entry=n[:120])
            if re_drive(n):
                raise uc._invalid("zip_drive_letter", entry=n[:120])
            low = n.lower()
            if low in seen_lower and seen_lower[low] != n:
                raise uc._invalid("zip_case_conflict", entry=n[:120])
            seen_lower[low] = n
            total += int(info.file_size or 0)
            if total > max_total:
                raise uc._invalid("zip_expansion", limit=max_total)
            mode = (info.external_attr >> 16) & 0o170000
            if mode == 0o120000:
                raise uc._invalid("zip_symlink", entry=n[:120])
        tops = {n.split("/")[0] for n in names if n}
        if tops != {"DSH看门狗"}:
            raise uc._invalid("zip_top_level", got=sorted(tops)[:5])
        need = ["DSH看门狗/DSH看门狗.exe", "DSH看门狗/VERSION.txt",
                "DSH看门狗/文档/提示词-DSH.md", "DSH看门狗/文档/提示词-WorkBuddy.md",
                "DSH看门狗/升级看门狗.ps1", "DSH看门狗/升级看门狗.bat"]
        missing = [n for n in need if n not in names]
        if missing:
            raise uc._invalid("zip_missing", missing=missing[:6])
        if not any(n.startswith("DSH看门狗/_internal/") for n in names):
            raise uc._invalid("zip_no_internal")
        got_ver = zf.read("DSH看门狗/VERSION.txt").decode("utf-8", "replace").strip()
        if got_ver.lstrip("vV") != str(version).strip():
            raise uc._invalid("zip_version", expected=version, actual=got_ver)


def re_drive(name: str) -> bool:
    r"""条目里出现盘符（任意位置，形如 <字母>:/ 或 <字母>:\\，含嵌在中间的）即拒绝。

    只看首字符会漏掉嵌在中间的盘符，所以逐段检查每一段。
    """
    segs = name.replace("\\", "/").split("/")
    return any(len(seg) >= 2 and seg[1] == ":" and seg[0].isalpha() for seg in segs)
