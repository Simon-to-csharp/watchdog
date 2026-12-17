# -*- coding: utf-8 -*-
"""下载并校验更新包（2.1.3 加镜像回退）。

下载顺序（2.1.3 定稿）：代理 → 直连 → 镜像。
- 代理来源按 update_proxy.discover() 的优先级：环境变量 → 系统代理 → 本机 7897/7890；
  只接受本机回环代理，且代理只影响出站连接，不参与任何校验；
- 代理/直连 20 秒快速失败（原来会拖到 200 秒以上）；
- 镜像单次 180 秒；
- 一次下载动作总预算 300 秒，超了就不再起新的尝试；
- 每条路都在进度与错误 details 里标 via=env|system|local|mirror|direct。

安全底线（无论直连还是镜像都一样，不因走镜像而放宽）：
- 必须 https、host 在白名单、不许 IP 字面量、不许用户信息；
- 镜像地址由清单 URL 前缀 + 硬编码白名单拼出，**不接受清单自带镜像**；
- 字节数必须 == 清单 size，SHA-256 必须 == 清单 sha256，不一致立即失败并删半包；
- 每个来源单独写自己的 .part，失败即清理，成功才原子改名。
"""
from __future__ import annotations

import hashlib
import os
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import errors, logx
from . import update_check as uc
from . import update_proxy as up

# 2.1.21：总耗时硬上限兜底（秒）。极慢但不断流的下载最多拖到这里，
# 超限判 download_*_too_slow（可换源），防止把下载拖到天荒地老。
DOWNLOAD_HARD_CAP_SEC = 30 * 60.0

# 同一目标的下载互斥：重复点击"下载并校验"不会起两个流
_locks: dict = {}
_locks_guard = threading.Lock()
_progress: dict = {}
# 等锁上限（2.1.24 §1.2）：等锁有界，超时明确失败，不把界面卡成永久忙态。
LOCK_WAIT_SEC = uc.DOWNLOAD_TOTAL_BUDGET_SEC + 60.0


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


def _attempt(source: str, url: str, part: str, expect_size: int, key: str,
             cancel: threading.Event | None, timeout: float,
             proxy: str | None = None) -> dict:
    """从单个来源下载到 part，边写边算摘要。返回 {bytes, sha256}。

    网络类失败抛 _unavailable（可换下一个来源）；内容类失败抛 _invalid（换来源也没用，
    但按需求仍会继续尝试，由外层决定是否继续——见 download() 的说明）。
    """
    _set_progress(key, state="downloading", bytes=0, total=expect_size,
                  source=source, via=source)
    digest = hashlib.sha256()
    written = 0
    # 代理只改出站路由；HTTPSHandler 仍带完整校验上下文（证书链 + 主机名）
    opener = urllib.request.build_opener(
        up.apply_to_opener(proxy),
        urllib.request.HTTPSHandler(context=_ssl_context()),
        uc._RedirectGuard(allow_asset=True))
    # 中文文件名必须百分号编码：urllib 内部对 URL 做 ascii 编码，
    # 我们的包名是「DSH看门狗_Vx.y.z.zip」，不编码会抛 UnicodeEncodeError。
    quoted = urllib.parse.quote(url, safe=":/?#[]@!$&'()*+,;=%~")
    req = urllib.request.Request(quoted, headers={
        "User-Agent": "DSH-Watchdog/%s (+local update download)" % uc.CURRENT_VERSION,
        "Accept": "application/octet-stream",
    })
    # 2.1.21 超时语义：从「总耗时上限」改为「无数据停滞超时」——
    # 只要还在收到数据就不算超时；连续 timeout 秒没收到任何字节才判失败。
    # （旧实现是整体 deadline，32MB/60s 需要稳定 546KB/s，慢网必失败：
    #  现网 2.1.20 连续两次 download_mirror_timeout，而 2.1.19 用 2 分 41 秒成功。）
    idle_timeout = float(timeout)
    hard_deadline = time.monotonic() + DOWNLOAD_HARD_CAP_SEC

    def too_slow() -> bool:
        return time.monotonic() > hard_deadline

    def _hard_cap_error():
        return uc._unavailable("download_%s_too_slow" % source,
                               hardCapSec=DOWNLOAD_HARD_CAP_SEC, source=source)

    try:
        # 连接/首字节阶段仍受 opener.open 的 timeout 约束（等首响应）。
        with opener.open(req, timeout=max(0.5, idle_timeout)) as resp:
            # 重定向落点同样要过白名单（镜像时不额外放行未知主机）
            uc.check_url(resp.geturl(), allow_asset=True)
            # 2.1.21：不再把剩余总预算压到 socket 上（旧逻辑会让单次 read
            # 被硬卡）；timeout 只作为单次读的上限即可。
            # 服务端声明的长度若与清单不符，立刻放弃：镜像经常"200 但只给几 KB"，
            # 傻等它慢慢吐到超时纯属浪费用户时间。
            declared = resp.headers.get("Content-Length")
            if declared and expect_size:
                try:
                    if int(declared) != int(expect_size):
                        raise uc._invalid("download_%s_length_mismatch" % source,
                                          declared=int(declared), expected=expect_size,
                                          source=source)
                except ValueError:
                    pass
            with open(part, "wb") as fh:
                # 每收到一次 chunk 就重置「下一次允许的最晚时间」；
                # 到点还没收到数据才判停滞超时。
                next_deadline = time.monotonic() + idle_timeout
                while True:
                    if cancel is not None and cancel.is_set():
                        raise _cancelled()
                    if too_slow():
                        raise _hard_cap_error()
                    if time.monotonic() > next_deadline:
                        raise uc._unavailable("download_%s_timeout" % source,
                                              timeoutSec=idle_timeout, source=source)
                    # 小块立即返回即算有进展（不要把"填满 64 KiB"当成有进展的判据）
                    chunk = (resp.read1(64 * 1024) if hasattr(resp, "read1")
                             else resp.read(64 * 1024))
                    if not chunk:
                        break
                    next_deadline = time.monotonic() + idle_timeout
                    written += len(chunk)
                    if expect_size and written > expect_size:
                        raise uc._invalid("size_exceeded_" + source, expected=expect_size)
                    fh.write(chunk)
                    digest.update(chunk)
                    _set_progress(key, state="downloading", bytes=written,
                                  total=expect_size, source=source)
    except urllib.error.HTTPError as exc:
        raise uc._unavailable("download_%s_http_%d" % (source, exc.code), source=source)
    except ssl.SSLError as exc:
        raise uc._unavailable("download_%s_tls" % source, reason=type(exc).__name__,
                              source=source)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        if isinstance(exc, _Cancelled):
            raise
        # 2.1.21：单次 read 的 socket 超时（停滞超时）在这里落地为
        # download_%s_timeout——服务端超过 timeout 秒没吐任何字节，read 会抛
        # socket.timeout，与旧语义同名同 details 结构；其余网络异常仍按 network 报。
        if isinstance(exc, socket.timeout):
            raise uc._unavailable("download_%s_timeout" % source,
                                  timeoutSec=idle_timeout, source=source)
        raise uc._unavailable("download_%s_network" % source,
                              reason=type(exc).__name__, source=source)
    return {"bytes": written, "sha256": digest.hexdigest()}


def _verify(part: str, version: str, expect_sha: str, expect_size: int, source: str) -> str:
    """校验大小 / 摘要 / 包结构。任何不符抛 _invalid，details.stage 带来源标识。"""
    got_size = os.path.getsize(part)
    if expect_size and got_size != expect_size:
        raise uc._invalid("download_%s_size_mismatch" % source,
                          expected=expect_size, actual=got_size, source=source)
    got_sha = _file_digest(part)
    if expect_sha and got_sha != expect_sha:
        raise uc._invalid("download_%s_hash_mismatch" % source,
                          expected=expect_sha[:16] + "…",
                          actual=got_sha[:16] + "…", source=source)
    _verify_zip_structure(part, version)
    return got_sha


def verify_cached(version: str, sha256: str, size: int) -> dict:
    """**只验本地已下载的包**，绝不发起任何网络动作（2.1.24 §1.3）。

    为什么需要：旧 `h_update_install` 为了"再核验一次"调用 `download()`。那函数在
    文件被替换或缓存缺失时会**悄悄重新下载**——用户点了"安装"，实际又跑了一遍网络下载，
    既慢又让"安装失败"的现场变得难以判断。2.1.24 起安装只认已确认的本地文件：

    - 文件不存在 → 400 INVALID_REQUEST（提示先下载）；
    - 大小/摘要/ZIP 结构不符 → 502 UPDATE_MANIFEST_INVALID（提示重新检查或重新下载）。

    返回 {path, bytes, sha256, verified, reused}，字段与 download 成功回包保持同形。
    """
    expect_sha = (sha256 or "").strip().lower()
    expect_size = int(size or 0)
    path = target_path(version)
    if not os.path.isfile(path):
        raise errors.AppError(400, errors.INVALID_REQUEST,
                              "本地没有已下载并校验的包，请先下载",
                              {"version": version, "nextAction": "download_first"})
    got_size = os.path.getsize(path)
    if expect_size and got_size != expect_size:
        raise uc._invalid("cached_size_mismatch", expected=expect_size, actual=got_size,
                          nextAction="recheck_and_download")
    digest = _file_digest(path)
    if expect_sha and digest != expect_sha:
        raise uc._invalid("cached_hash_mismatch",
                          expected=expect_sha[:16] + "…", actual=digest[:16] + "…",
                          nextAction="recheck_and_download")
    _verify_zip_structure(path, version)
    return {"path": path, "bytes": got_size, "sha256": digest,
            "verified": True, "reused": True, "source": "cache"}


def download(version: str, url: str, sha256: str, size: int,
             job_key: str | None = None, cancel: threading.Event | None = None) -> dict:
    """下载并校验，直连失败自动转镜像。返回 {path, bytes, sha256, verified, source}。

    已有同版本且校验通过的文件直接复用（不重复拉）。
    任何最终失败都清理 .part；错误码沿用更新语义（502 内容不符 / 503 网络）。
    """
    key = job_key or ("%s|%s" % (version, url))
    final = target_path(version)
    expect_sha = (sha256 or "").strip().lower()
    expect_size = int(size or 0)

    # 已存在且已验过：直接复用
    if os.path.isfile(final):
        got = _file_digest(final)
        if got == expect_sha and os.path.getsize(final) == expect_size:
            _set_progress(key, state="ready", bytes=expect_size, total=expect_size,
                          source="cache")
            return {"path": final, "bytes": expect_size, "sha256": got, "verified": True,
                    "reused": True, "source": "cache"}

    lk = _lock_for(key)
    if not lk.acquire(blocking=False):
        # 已在下载：有界等待它结束（不让界面卡死，也不无限期挂住）
        if not lk.acquire(timeout=LOCK_WAIT_SEC):
            raise uc._unavailable("download_lock_timeout", waitSec=LOCK_WAIT_SEC)
        lk.release()
        # 等锁期间对方可能已完成：复验缓存而不是盲目重下（持锁后复验）
        if os.path.isfile(final):
            got = _file_digest(final)
            if got == expect_sha and os.path.getsize(final) == expect_size:
                _set_progress(key, state="ready", bytes=expect_size, total=expect_size,
                              source="cache")
                return {"path": final, "bytes": expect_size, "sha256": got,
                        "verified": True, "reused": True, "source": "cache"}
        return download(version, url, sha256, size, job_key=key, cancel=cancel)

    part = final + ".part"
    begun = time.monotonic()

    def remaining() -> float:
        return uc.DOWNLOAD_TOTAL_BUDGET_SEC - (time.monotonic() - begun)

    try:
        # 直连地址先过白名单
        uc.check_url(url, allow_asset=True)
        # 统一候选（2.1.24 §1.1）：与查单共用 `update_check.outbound_candidates`，
        # 顺序 = 代理（有合规回环代理才加入）→ 显式直连 → ghfast.top → gh-proxy.com。
        # 整轮只 discover 一次；直连/镜像禁用隐式环境代理（proxy=None 走空 ProxyHandler）。
        # 代理优先是因为本机 FastGithub 把 github.com 劫持到 127.0.0.1，而 Clash 走真实出口。
        sources = [(c["via"], c["source"], c["url"], c["proxy"])
                   for c in uc.outbound_candidates(url)]

        last_net_error = None
        last_invalid = None
        for index, (via, source, source_url, proxy) in enumerate(sources):
            budget = remaining()
            if budget <= 5:
                break
            if cancel is not None and cancel.is_set():
                raise _cancelled()
            # 只有镜像给 60 秒；代理与直连都是 20 秒快速失败（代理不该慢，
            # 慢就换下一条路，用户等不起）
            is_mirror = (via == "mirror")
            timeout = min(
                uc.MIRROR_TIMEOUT_SEC if is_mirror else uc.DIRECT_TIMEOUT_SEC,
                budget,
            )
            _set_progress(key, state="downloading", bytes=0, total=expect_size,
                          source=source, via=via, attempt=index + 1,
                          attempts=len(sources))
            # stage 里用短标识，不要把带冒号斜杠的代理地址塞进 stage
            tag = via
            try:
                got = _attempt(tag, source_url, part, expect_size, key, cancel,
                               timeout, proxy=proxy)
                checked = _verify(part, version, expect_sha, expect_size, tag)
            except _Cancelled:
                raise
            except errors.AppError as exc:
                stage = (exc.details or {}).get("stage") or ""
                # 网络类（503）：换下一个来源
                if exc.http == 503:
                    last_net_error = exc
                    logx.log("update.download", "来源失败，转下一个",
                             source=source, stage=stage)
                    _cleanup(part)
                    continue
                # 内容类（502）分两种：
                #   1) 哈希/大小不符 —— 清单里的 sha256 是唯一真值，换来源再下一次
                #      大概率还是不符，只会白白多花几分钟。直接停，报这个错。
                #   2) 其余（zip 结构、长度声明不符）—— 该来源确实坏了，值得换下一个。
                content_fatal = any(k in stage for k in ("hash_mismatch", "size_mismatch"))
                if content_fatal:
                    _cleanup(part)
                    raise
                last_invalid = exc
                logx.log("update.download", "来源内容不合格，转下一个",
                         source=source, stage=stage)
                _cleanup(part)
                continue

            # 成功：原子改名
            os.replace(part, final)
            _set_progress(key, state="ready", bytes=got["bytes"], total=expect_size,
                          source=source, via=via)
            logx.log("update.download", "更新包已下载并校验", version=version,
                     bytes=got["bytes"], sha256=checked[:16], source=source, via=via,
                     proxy=bool(proxy))
            return {"path": final, "bytes": got["bytes"], "sha256": checked,
                    "verified": True, "reused": False, "source": source, "via": via}

        # 全部来源失败：内容错误优先（它更具体），否则报网络
        if last_invalid is not None:
            raise last_invalid
        if last_net_error is not None:
            # 追加"已尝试全部来源"的信息，便于界面提示手动下载
            details = dict(last_net_error.details or {})
            details["attempted"] = [src for _v, src, _u, _p in sources]
            details["via"] = "none"
            raise errors.AppError(last_net_error.http, last_net_error.code,
                                  last_net_error.message, details)
        raise uc._unavailable("download_no_source",
                              attempted=[src for _v, src, _u, _p in sources], via="none")
    except BaseException:
        _cleanup(part)
        _set_progress(key, state="failed")
        raise
    finally:
        lk.release()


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
