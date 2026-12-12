# -*- coding: utf-8 -*-
"""2.1.20 验收单测（脚本式，直接 python tests/v220_accept.py，在 源码\\ 目录下运行）。

覆盖（对应 评估-2.1.20范围-20261212.md）：
  A  —— update_install._watch 两阶段等待：日志增长后 rc 仍为 None 时不得进终态；
        真实 rc=0 → done；rc≠0 → failed 且记录真实退出码；全程无 "%d format" TypeError。
  A' —— 30 秒无日志无退出 → spawn_failed 分支仍可用（打桩时间加速）。
  ④  —— GET /v2/prompts/{dsh,workbuddy} 的 onboarding 含 required/reason/action/promptUrl，
        promptUrl 分别指向自己的 kind；contract.PromptData 引用 Onboarding schema。
  ⑤  —— OpenAPI 里 /v2/session/events 的 413 响应含 EVENT_TOO_LARGE 与 details 字段。
  提示词 —— 两份 md 可 grep 到「尾部窗口」「beforeSeq」「truncatedBy」「fields 不作用于 records」。

一律打桩：不真起进程、不连 7790、不读写真实数据目录。
"""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile

RESULTS = []


def check(name, cond, extra=""):
    RESULTS.append((name, bool(cond)))
    print(("  PASS " if cond else "  FAIL ") + name + (("   " + extra) if extra else ""))


SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SRC)

from src import contract, prompts, update_install as ui  # noqa: E402

REAL_POPEN = ui.subprocess.Popen
REAL_THREAD = ui.threading.Thread
REAL_LOGX = ui.logx.log
REAL_VERIFY = ui.verify_updater
REAL_TIME = ui.time.time
REAL_GETSIZE = ui.os.path.getsize
REAL_DATA_DIR = ui.paths.data_dir

# 隔离数据目录：install() 会往 data_dir()/updates 写 install-*.log，
# 打桩到临时目录，绝不碰真实数据目录。
_TMP_DATA = tempfile.mkdtemp(prefix="v220-test-data-")
ui.paths.data_dir = lambda: _TMP_DATA


class FakeProc:
    """wait 行为可编排的假进程：按预设序列逐次响应 wait(timeout)。"""

    def __init__(self, wait_script):
        self._script = list(wait_script)
        self.pid = 424242

    def wait(self, timeout=None):
        if self._script:
            item = self._script.pop(0)
        else:
            item = 0
        if item == "TO":
            raise ui.subprocess.TimeoutExpired(cmd="fake", timeout=timeout)
        return item


class SyncThread:
    """同步执行 target（不真开线程），便于 install() 返回后直接断言终态。"""

    def __init__(self, *a, **kw):
        self._target = kw.get("target")

    def start(self):
        if self._target is not None:
            self._target()


def _fake_zip():
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_v219_fake.zip")
    if not os.path.isfile(p):
        with open(p, "wb") as f:
            f.write(b"PK\x05\x06")
    return p


def patch(wait_script=None, sizes=None, fake_time=None):
    """统一打桩：Popen→FakeProc，线程→同步执行，日志静音，信任校验通过。

    sizes: ui.os.path.getsize 对日志路径的返回序列（耗尽后恒 0）。
    fake_time: ui.time.time 的替换（固定值或返回值序列，耗尽后停在最后一个）。
    """
    def popen(argv, **kw):
        return FakeProc(wait_script or ["TO", 0])

    ui.subprocess.Popen = popen
    ui.threading.Thread = SyncThread
    ui.logx.log = lambda *a, **kw: None
    ui.verify_updater = lambda: {"ok": True, "path": "fake", "sha256": "0" * 64, "reason": ""}

    seq = {"sizes": list(sizes or []), "i": 0}

    def getsize(path):
        if seq["i"] < len(seq["sizes"]):
            v = seq["sizes"][seq["i"]]
            seq["i"] += 1
            return v
        return 0

    ui.os.path.getsize = getsize

    if fake_time is not None:
        vals = list(fake_time) if isinstance(fake_time, (list, tuple)) else None
        tseq = {"vals": vals, "i": 0,
                "fixed": None if isinstance(fake_time, (list, tuple)) else fake_time}

        def ftime():
            if tseq["vals"] is not None:
                if tseq["i"] < len(tseq["vals"]):
                    v = tseq["vals"][tseq["i"]]
                    tseq["i"] += 1
                    return v
                return tseq["vals"][-1]
            return tseq["fixed"]

        ui.time.time = ftime


def unpatch():
    ui.subprocess.Popen = REAL_POPEN
    ui.threading.Thread = REAL_THREAD
    ui.logx.log = REAL_LOGX
    ui.verify_updater = REAL_VERIFY
    ui.os.path.getsize = REAL_GETSIZE
    ui.time.time = REAL_TIME
    ui.paths.data_dir = REAL_DATA_DIR


def cleanup_tmp():
    """清掉临时数据目录里的 install 日志（隔离目录，用完即弃）。"""
    import shutil
    shutil.rmtree(_TMP_DATA, ignore_errors=True)


def reset_state():
    ui._state.update({"state": "idle", "version": "", "path": "", "startedAt": None,
                      "finishedAt": None, "rc": None, "message": "", "spawn": ""})
    ui._proc = None


def run_install(**pk):
    """打桩后同步执行 install()（watch 线程同步跑完），返回捕获的异常列表。"""
    reset_state()
    zip_path = _fake_zip()
    patch(**pk)
    caught = []
    try:
        ui.install(zip_path, "9.9.9")
    except BaseException as exc:
        caught.append(exc)
    return caught


def state():
    return dict(ui._state)


try:
    # ============ A：两阶段等待 ============
    print("[A] 两阶段等待")

    # A1：阶段1日志增长（开工）→ 阶段2 若干次 TimeoutExpired → rc=0 → done，无异常
    caught = run_install(wait_script=["TO", "TO", "TO", 0], sizes=[0, 500])
    st = state()
    check("A1 开工后 rc=0 → state=done", st.get("state") == "done", repr(st.get("state")))
    check("A1 无线程异常（无 TypeError）", not caught, repr(caught))
    check("A1 rc 记录真实值 0", st.get("rc") == 0, repr(st.get("rc")))

    # A2：同样场景 rc=7 → failed 且记录真实退出码
    caught = run_install(wait_script=["TO", "TO", 7], sizes=[0, 500])
    st = state()
    check("A2 开工后 rc=7 → state=failed", st.get("state") == "failed", repr(st.get("state")))
    check("A2 记录真实退出码 7", st.get("rc") == 7, repr(st.get("rc")))
    check("A2 无线程异常", not caught, repr(caught))
    check("A2 failed 文案含退出码 7", "7" in (st.get("message") or ""), repr(st.get("message")))

    # A3：全程无日志无退出直到阶段1超时（打桩时间加速）→ spawn_failed。
    #     时间序列说明：install() 里的 startedAt 会先消耗一次 time.time()，
    #     之后 _watch 的 poll_end 基准与循环判断再消耗；给足够长的高值序列，
    #     让第一次 wait TO 后就越过 30 秒上限。
    caught = run_install(wait_script=["TO"] * 200, sizes=None,
                         fake_time=[1000.0] * 4 + [2000.0] * 200)
    st = state()
    check("A3 30秒无输出无退出 → spawn_failed(failed)", st.get("state") == "failed",
          repr(st.get("state")))
    check("A3 文案含 spawn_failed", "spawn_failed" in (st.get("message") or ""),
          repr(st.get("message")))
    check("A3 rc 保持 None", st.get("rc") is None, repr(st.get("rc")))
    check("A3 无线程异常", not caught, repr(caught))

    # A4：源码级断言——两阶段结构与兜底文案就位
    src = io.open(os.path.join(SRC, "src", "update_install.py"),
                  "r", encoding="utf-8").read()
    check("A4 源码含两阶段 started 标志", "started = False" in src and "started = True" in src)
    check("A4 源码含 30 分钟兜底", "hard_end" in src and "30 * 60" in src)
    # 兜底分支（hard_end 超时 → return）内不许出现 %d：rc 为 None 时 %d 会崩。
    # 注释里的「不用 %d」字样先剥掉，只查实际格式化串。
    phase2_guard = src.split("hard_end = time.time()")[1].split("return")[0]
    phase2_code = phase2_guard.replace("不用 %d", "")
    check("A4 兜底分支无 %d（rc=None 路径只用 %s）", "%d" not in phase2_code)
    # 终态 failed 分支的 %d 只在 rc 已确认非 None 的路径可达（A2 已验证行为正确）。
    check("A4 终态 %d 位于 rc 确认之后",
          src.index("hard_end") < src.index('升级脚本退出码 %d'))

    # A5：阶段2 兜底超时（时间跳过硬顶）→ failed、rc=None、文案成功格式化（无 TypeError）
    big_jump = [0.0] + [1900.0 + i * 60.0 for i in range(40)]  # 1900s ≈ 31.7 分钟 > 30 分钟
    caught = run_install(wait_script=["TO"] * 200, sizes=[100] + [200] * 200,
                         fake_time=big_jump)
    st = state()
    check("A5 阶段2 超30分钟未退出 → failed", st.get("state") == "failed",
          repr(st.get("state")))
    check("A5 文案含「超30分钟未退出」", "超30分钟未退出" in (st.get("message") or ""),
          repr(st.get("message")))
    check("A5 rc=None 但文案成功格式化（无 TypeError）", not caught, repr(caught))
    check("A5 rc 记录 None", st.get("rc") is None, repr(st.get("rc")))

    # ============ ④ prompts onboarding ============
    print("[4] prompts onboarding")
    for kind, expect_url in (("dsh", "/v2/prompts/dsh"),
                             ("workbuddy", "/v2/prompts/workbuddy")):
        data = prompts.render(kind, version="2.1.20-test", protocol_version="2",
                              port=7790, instance_id="inst-test", dsh_connected=True)
        ob = data.get("onboarding") or {}
        check("4.%s onboarding 四字段齐全" % kind,
              all(k in ob for k in ("required", "reason", "action", "promptUrl")),
              json.dumps(ob, ensure_ascii=False)[:120])
        check("4.%s promptUrl 指向自身 kind" % kind, ob.get("promptUrl") == expect_url,
              repr(ob.get("promptUrl")))
        check("4.%s action 指向自身 kind" % kind, ob.get("action") == "GET " + expect_url,
              repr(ob.get("action")))
        check("4.%s required=True 保留" % kind, ob.get("required") is True)
        check("4.%s reason 与建会话引导同语义" % kind,
              ob.get("reason") == "prompt_required", repr(ob.get("reason")))
        check("4.%s role 保留为 None" % kind, ob.get("role", "missing") is None)

    ob_schema = contract.SCHEMAS["Onboarding"]
    req = ob_schema.get("required") or []
    check("4.contract Onboarding required 含四字段",
          all(k in req for k in ("required", "reason", "action", "promptUrl")), str(req))
    pd = contract.SCHEMAS["PromptData"]
    pd_props = pd.get("properties") or {}
    check("4.contract PromptData.onboarding 引用 Onboarding",
          pd_props.get("onboarding") == {"$ref": "#/components/schemas/Onboarding"},
          json.dumps(pd_props.get("onboarding")))

    # ============ ⑤ events 413 契约 ============
    print("[5] events 413 契约")
    doc = contract.build("2.1.20-test")
    op = doc["paths"]["/v2/session/events"]["get"]
    resp413 = op["responses"].get("413")
    check("5 OpenAPI 有 413 响应", resp413 is not None)
    if resp413:
        content = (resp413.get("content") or {}).get("application/json") or {}
        err = ((content.get("example") or {}).get("error") or {})
        check("5 413 示例 code=EVENT_TOO_LARGE", err.get("code") == "EVENT_TOO_LARGE",
              repr(err.get("code")))
        details = err.get("details") or {}
        check("5 413 details 含 seq/maxBytes/nextAction",
              all(k in details for k in ("seq", "maxBytes", "nextAction")),
              json.dumps(details, ensure_ascii=False))
        check("5 413 响应引用 ErrorEnvelope",
              (content.get("schema") or {}).get("$ref") == "#/components/schemas/ErrorEnvelope")
    check("5 运行行为不变：events.py 仍抛 413 EVENT_TOO_LARGE",
          "EVENT_TOO_LARGE" in io.open(os.path.join(SRC, "src", "events.py"),
                                       "r", encoding="utf-8").read())

    # ============ 提示词双份 ============
    print("[P] 提示词两份")
    docdir = os.path.join(SRC, "..", "文档")
    for name in ("提示词-WorkBuddy.md", "提示词-DSH.md"):
        text = io.open(os.path.join(docdir, name), "r", encoding="utf-8").read()
        for k in ("尾部窗口", "beforeSeq", "truncatedBy", "fields"):
            check("P %s 含「%s」" % (name, k), k in text)
        check("P %s 含 fields 静默忽略 records 说明" % name,
              "静默忽略" in text and "records" in text)
        check("P %s 含「正常现象」说明" % name, "正常现象" in text)
        check("P %s 五个占位符完好" % name,
              all(t in text for t in ("{port}", "{instanceId}", "{version}",
                                      "{dshConnected}", "{protocolVersion}")))
        check("P %s 无残留旧说法（看到 truncated 再翻）" % name,
              "看到 `truncated` 再翻" not in text)

finally:
    unpatch()
    reset_state()
    cleanup_tmp()

print()
failed = [n for n, ok in RESULTS if not ok]
print("==== 单测结果：%d 过 / %d 败 ====" % (len(RESULTS) - len(failed), len(failed)))
if failed:
    print("失败项：" + ", ".join(failed))
    sys.exit(1)
sys.exit(0)
