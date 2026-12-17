# -*- coding: utf-8 -*-
"""2.1.18 验收：审查修复三项（句柄泄漏 / usage 并发事务 / 提示词进包）。

纪律：
  - 临时实例 188xx 端口、独立夹具数据目录；
  - 夹具数据目录**预写 runtime.json 指定测试端口**（硬约束：防止端口沿用逻辑误撞现网 7790）；
  - 同时用 --port 显式指定，双保险；结束（含异常）必杀子进程。

三组证据：
  T. 事务：并发 observe 同一会话（同集合重复观测=真实并发拉取模型）计数不丢；
           并发独立会话互不干扰；单线程顺序增量回归；重复 seq 去重回归
  P. 提示词进包：GET /v2/prompts/workbuddy 返回含 "三种取法"
  H. 句柄：install 日志句柄 Popen 成功后立即释放（代码位 + 行为级 + 反证）
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # 源码\
TMP = os.path.join(os.path.dirname(SRC), "临时", "v218check")
PORT = 18818
BASE = "http://127.0.0.1:%d" % PORT
WB = "wb-218-a"
LOG: list[str] = []
RESULTS: list[tuple] = []

sys.path.insert(0, SRC)
from src import store as st, usage as usagex  # noqa: E402


def out(line: str = "") -> None:
    print(line)
    LOG.append(line)


def check(name: str, cond: bool, extra: str = "") -> None:
    RESULTS.append((name, bool(cond)))
    out(("  PASS " if cond else "  FAIL ") + name + (("  " + str(extra)) if extra else ""))


def call(method: str, path: str, body=None, headers=None, timeout=60.0):
    url = BASE + path
    data = None
    hdrs = dict(headers or {})
    hdrs.setdefault("X-Wb-Session-Id", WB)
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8", "replace"))
        except ValueError:
            return e.code, {}


def wait_up(seconds: float = 25.0) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            status, _ = call("GET", "/status", timeout=3)
            if status == 200:
                return
        except Exception:  # noqa: BLE001
            time.sleep(0.3)
    raise SystemExit("临时实例没有在 %ss 内起来" % seconds)


def runtime_port_guard(data_dir: str, port: int) -> None:
    """夹具数据目录预写 runtime.json，钉死测试端口（硬约束）。"""
    os.makedirs(data_dir, exist_ok=True)
    rt = os.path.join(data_dir, "runtime.json")
    with open(rt, "w", encoding="utf-8") as fh:
        json.dump({"port": int(port), "note": "v218 acceptance fixture",
                   "apiVersion": "1", "protocolVersion": "2"}, fh)
    out("夹具 runtime.json 已预写 port=%d：%s" % (port, rt))


def probe_log_locked(log_path: str) -> bool:
    """Windows 语义检测：文件被写句柄持有时 os.replace(改名) 会失败。
    返回 True=句柄已释放（改名成功）。"""
    probe = log_path + ".probe"
    try:
        os.replace(log_path, probe)
        os.replace(probe, log_path)
        return True
    except OSError:
        return False


def main() -> int:
    if os.path.isdir(TMP):
        shutil.rmtree(TMP, ignore_errors=True)
    os.makedirs(TMP, exist_ok=True)
    data_dir = os.path.join(TMP, "data")
    runtime_port_guard(data_dir, PORT)
    out("# 实测 2.1.18 审查修复 · %s" % time.strftime("%Y-%m-%d %H:%M:%S"))

    proc = None
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        # ===== T. 事务：并发 observe 不丢更新 =====
        out("\n## T. usage.observe 并发事务")
        db = os.path.join(data_dir, "watchdog.db")
        store = st.Store(path=db)
        N_THREADS, N_PER = 4, 50

        # 场景A（真实并发模型）：4 线程 observe **同一**事件集合——对应真实世界里
        # 两个 observe=1 请求同时拉同一会话的上游（events 内容相同）。
        shared = [{"seq": i + 1, "type": "message", "time": 0,
                   "data": {"k": "v%d" % i}} for i in range(N_PER)]
        errs: list[str] = []
        barrier = threading.Barrier(N_THREADS)

        def worker_same(tag: int) -> None:
            try:
                barrier.wait(timeout=10)
                for _ in range(3):          # 每线程重复观测 3 遍同一集合
                    usagex.observe(store, "inst-a", "sess-a", shared, "complete")
            except Exception as e:  # noqa: BLE001
                errs.append("A-%s:%s" % (tag, type(e).__name__))

        ts = [threading.Thread(target=worker_same, args=(t,)) for t in range(N_THREADS)]
        t0 = time.time()
        [t.start() for t in ts]
        [t.join() for t in ts]
        rowA = store.usage_get("inst-a", "sess-a")
        check("T1 并发 4 线程×3 遍同集合 observe：计数=集合大小且不重复",
              not errs and rowA["observed_event_count"] == N_PER,
              "实得=%s 期望=%d 错误=%s 耗时=%.1fs"
              % (rowA["observed_event_count"], N_PER, errs[:3], time.time() - t0))

        # 场景B（并发隔离回归）：4 线程并发观测**各自不同会话**——事务串行化不跨会话误伤。
        iso_errs: list[str] = []
        iso_barrier = threading.Barrier(N_THREADS)

        def worker_iso(tag: int) -> None:
            try:
                iso_barrier.wait(timeout=10)
                for i in range(N_PER):
                    usagex.observe(store, "inst-b", "sess-b%d" % tag,
                                   [{"seq": i + 1, "type": "message",
                                     "time": 0, "data": {}}], "complete")
            except Exception as e:  # noqa: BLE001
                iso_errs.append("B-%s:%s" % (tag, type(e).__name__))

        ts = [threading.Thread(target=worker_iso, args=(t,)) for t in range(N_THREADS)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        ok_iso = all(store.usage_get("inst-b", "sess-b%d" % t)["observed_event_count"] == N_PER
                     for t in range(N_THREADS))
        check("T2 并发 4 线程各观测独立会话：计数互不干扰（各=%d）" % N_PER,
              not iso_errs and ok_iso, "错误=%s" % iso_errs[:3])

        # 场景C（顺序增量单线程回归）
        for i in range(200):
            usagex.observe(store, "inst-c", "sess-c",
                           [{"seq": i + 1, "type": "message", "time": 0,
                             "data": {}}], "complete")
        rowC = store.usage_get("inst-c", "sess-c")
        check("T3 顺序增量 200 条：计数与 through 均推进到 200",
              rowC["observed_event_count"] == 200 and rowC["observed_through_seq"] == 200,
              "count=%s through=%s" % (rowC["observed_event_count"],
                                        rowC["observed_through_seq"]))
        # 回归：重复 seq 去重仍有效
        usagex.observe(store, "inst-c", "sess-c",
                       [{"seq": 1, "type": "message", "time": 0, "data": {}}], "complete")
        check("T4 事务化后重复 seq 仍去重",
              store.usage_get("inst-c", "sess-c")["observed_event_count"] == 200)
        store.close()

        # ===== 起实例（P 契约）=====
        proc = subprocess.Popen(
            [sys.executable, os.path.join(SRC, "app.py"),
             "--port", str(PORT), "--data-dir", data_dir, "--no-tray"],
            cwd=SRC, env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        wait_up()

        # ===== P. 提示词进包 =====
        out("\n## P. 提示词「三种取法」进包")
        st_, wb = call("GET", "/v2/prompts/workbuddy")
        content = (wb.get("data") or {}).get("content") or ""
        check("P1 GET /v2/prompts/workbuddy 含「三种取法」",
              st_ == 200 and "三种取法" in content,
              "chars=%d 命中=%s" % (len(content), "三种取法" in content))
        st_, ds = call("GET", "/v2/prompts/dsh")
        check("P2 DSH 侧提示词同样含「三种取法」",
              st_ == 200 and "三种取法" in ((ds.get("data") or {}).get("content") or ""))

        # ===== H. 句柄释放 =====
        out("\n## H. install 日志句柄释放")
        src = open(os.path.join(SRC, "src", "update_install.py"), encoding="utf-8").read()
        check("H1 Popen 成功后立即 close（代码位）",
              "try:\n        out_fh.close()" in src)
        check("H2 全档失败分支 close（代码位）",
              "全档失败也要关掉父进程侧日志句柄" in src)
        # 行为级：模拟 install 的"打开→Popen→close"序列，连续 3 轮后文件可改名
        for n in range(3):
            lp = os.path.join(data_dir, "updates", "install-h%02d.log" % n)
            os.makedirs(os.path.dirname(lp), exist_ok=True)
            fh = open(lp, "ab", buffering=0)
            p = subprocess.Popen(["cmd", "/c", "echo hi"], stdout=fh,
                                 stderr=subprocess.STDOUT, close_fds=True)
            p.wait(timeout=10)
            fh.close()                      # 复刻修复后的顺序：Popen 成功 → close
            check("H%d 第%d轮：Popen+close 后日志文件可改名（父进程不再持柄）" % (n + 3, n + 1),
                  probe_log_locked(lp))
        # 反证：句柄未关时改名失败（检测方法有效性）
        lp = os.path.join(data_dir, "updates", "install-held.log")
        fh = open(lp, "ab", buffering=0)
        subprocess.Popen(["cmd", "/c", "echo hi"], stdout=fh, stderr=subprocess.STDOUT,
                         close_fds=True).wait(timeout=10)
        held = not probe_log_locked(lp)
        fh.close()
        check("H7 反证：句柄持有中改名失败（检测方法有效性）", held)

    except Exception as e:  # noqa: BLE001
        out("EXCEPTION: %s" % e)
        import traceback
        out(traceback.format_exc())
    finally:
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=10)
            except Exception:  # noqa: BLE001
                proc.kill()

    out("\n===== 结果 =====")
    passed = sum(1 for _, ok in RESULTS if ok)
    for name, ok in RESULTS:
        out(("PASS " if ok else "FAIL ") + name)
    out("合计：%d/%d 通过" % (passed, len(RESULTS)))
    log_path = os.path.join(os.path.dirname(SRC), "临时", "v218-accept.log")
    with open(log_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(LOG))
    out("日志：%s" % log_path)
    return 0 if passed == len(RESULTS) and RESULTS else 1


if __name__ == "__main__":
    sys.exit(main())
