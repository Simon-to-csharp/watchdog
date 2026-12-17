# -*- coding: utf-8 -*-
# 管什么：v2.0 主窗口（单列 540px）—— 连接、状态栏、默认设置、握手中、两个提示词复制按钮、手动投递；
#         数据全部来自本机 /v2 API；关窗缩到托盘。
# 不管什么：不读 DSH、不判断任务完成、不写库、不实现协议细节。
"""主窗口：所有业务都走本地 HTTP API，这里只显示和转发用户动作。"""

from __future__ import annotations

import json
import os
import queue
import re
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

from . import logx
from . import paths
from . import ui_tray
from .prompts import PLACEHOLDERS as PLACEHOLDER_KEYS
from .ui_api import UiApi, UiApiError

from .version import VERSION as _VERSION

APP_TITLE_FALLBACK = "DSH 看门狗 v%s" % _VERSION
CONTENT_W = 540
POLL_MS = 2000
FONT = ("Microsoft YaHei UI", 10)
FONT_SM = ("Microsoft YaHei UI", 9)
FONT_TITLE = ("Microsoft YaHei UI", 13, "bold")
FONT_BIG = ("Microsoft YaHei UI", 9, "bold")

# 2.0.12 提示词收敛：界面不再持有任何提示词正文常量。两个按钮的正文一律来自
# GET /v2/prompts/{dsh|workbuddy}，这里只留角色名、按钮文案与来源标签。
PROMPT_KINDS = ("dsh", "workbuddy")
PROMPT_ROLE_LABEL = {"dsh": "DSH", "workbuddy": "WorkBuddy"}
PROMPT_BUTTON_TEXT = {"dsh": "复制 DSH 提示词", "workbuddy": "复制 WorkBuddy 提示词"}
PROMPT_SOURCE_LABEL = "正文来自 文档/提示词-DSH.md 与 文档/提示词-WorkBuddy.md"


_STATE_CN = {
    "connected": "已连接", "ok": "已连接",
    "auth_required": "未连接", "auth-required": "未连接", "unauthorized": "鉴权失效",
    "auth-failed": "鉴权失效", "no-credential": "未连接",
    "unreachable": "连不上", "connect-failed": "连不上", "offline": "连不上",
    "unknown": "未知",
}


def _screen_scale(root: tk.Misc) -> float:
    """物理像素 / 逻辑像素。Tk 的 winfo_fpixels('1i') 恒为 96，不能用来判断缩放。"""
    try:
        from PIL import ImageGrab
        phys = int(ImageGrab.grab().size[0])
        logical = int(root.winfo_screenwidth())
        if phys > 0 and logical > 0:
            return phys / float(logical)
    except Exception:  # noqa: BLE001
        pass
    return 1.0


def _short(text: str, n: int = 8) -> str:
    text = text or ""
    return text[-n:] if len(text) > n else text


# 2.1.24 §4：角色显示标题的识别规则——「三个角色键之一 + 恰好 14 位数字」。
# 命中就整串显示（不截断），因为它本身就是给人看的可读串（例 testing20261217132900）。
_DISPLAY_TITLE_RE = re.compile(r"^(thinking|coding|testing)\d{14}$")
# 旧租约的 short_name 可能是随机别名（不具语义），显示成这个占位更好读。
UNNAMED_SESSION = "未命名会话"


def is_display_title(text: str) -> bool:
    return bool(_DISPLAY_TITLE_RE.match((text or "").strip()))


def handshake_short_name(item: dict) -> str:
    """决定一条握手左侧显示什么。

    优先级（2.1.24 §4）：
      1. shortName 是「角色键 + 14 位数字」→ 整串（冻结标题，改名失败也用它）；
      2. shortName 有值（旧租约原值）→ **原值可读展示**，不截断语义、不迁移不回填；
      3. 没有 shortName → 沿用 WB 原有回退（wbSessionId 尾码）；
      4. 旧的无语义随机别名（通用随机串）→ 「未命名会话」占位。
    """
    short = (item.get("shortName") or "").strip()
    if short and is_display_title(short):
        return short
    if short and _looks_random_alias(short):
        return UNNAMED_SESSION
    if short:
        return short
    return _short(item.get("wbSessionId") or "", 6)


def handshake_tooltip(it: dict) -> str:
    """握手行的悬浮详情（2.1.24 §4）。

    保留完整 WB / instance / DSH / lease / generation / workspace，并加 shortName；
    实际 DSH ID 只在详情里（列表行只显示尾码）。
    """
    return ("wb=%s\ninstance=%s\ndsh=%s\nlease=%s\ngen=%s\nworkspace=%s\nshortName=%s"
            % (it.get("wbSessionId"), it.get("instanceId"), it.get("dshSessionId"),
               it.get("leaseId"), it.get("generation"), it.get("workspaceId"),
               (it.get("shortName") or "").strip() or UNNAMED_SESSION))


def _looks_random_alias(text: str) -> bool:
    """判断是不是旧版本那种无语义随机别名。

    旧 fallback 是 `<dshSessionId 最后 8 位>`（含连字符/十六进制尾巴），既不是角色名、
    也不是人给的名字。判定只用"看起来像 ID 尾巴"这一条，绝不猜测真实语义。
    """
    t = (text or "").strip()
    if not t or len(t) > 24:
        return False
    if is_display_title(t) or t in ROLE_KEYS:
        return False
    # 只有十六进制/连字符/下划线、且没有可读片段 → 视为随机别名
    return bool(re.fullmatch(r"[0-9a-fA-F\-_]+", t))


def handshake_line(it: dict, now_ms: int) -> dict:
    """把一条握手渲染成列表行文本（纯函数，便于无 GUI 断言）。

    返回 {left, oneLine, twoLine, useTwoLine, tooltip, longTitle}。
    - 左端是「角色键+14 位数字」时整串显示，不两端各截 6 位；
    - 窄窗（粗估字符宽度）把时长移到次行，松手按钮保宽。
    """
    held = max(0, int(now_ms) - int(it.get("createdAt") or now_ms))
    left_ms = it.get("remainingMs")
    left_text = handshake_short_name(it)
    dur_text = "已握 %s · 剩 %s" % (
        _fmt_dur(held),
        ("%d分" % max(1, int(left_ms) // 60000)) if left_ms is not None else "--")
    tail = _short(it.get("dshSessionId"), 6)
    one_line = "%s ↔ %s · %s" % (left_text, tail, dur_text)
    two_line = "%s ↔ %s\n%s" % (left_text, tail, dur_text)
    long_title = is_display_title((it.get("shortName") or "").strip())
    # 粗估宽度：整串标题 + 会话尾码 + 时长在 540 宽度下大约 46 列；
    # 宁可早换行，也不让松手按钮被挤出可视区。
    return {"left": left_text, "oneLine": one_line, "twoLine": two_line,
            "useTwoLine": bool(long_title and len(one_line) > 46),
            "tooltip": handshake_tooltip(it), "longTitle": long_title,
            "duration": dur_text}


def _fmt_dur(ms: int) -> str:
    ms = max(0, int(ms))
    total = ms // 1000
    h, m, s = total // 3600, (total % 3600) // 60, total % 60
    if h:
        return "%d时%d分" % (h, m)
    if m:
        return "%d分%02d秒" % (m, s)
    return "%d秒" % s


ROLE_KEYS = ("thinking", "coding", "testing")
ROLE_LABELS = {"thinking": "思考会话", "coding": "编码会话", "testing": "测试"}
EFFORT_DEFAULT_LABEL = "使用模型默认"
NO_EFFORT_LABEL = "该模型无思考档位"

class Tooltip:
    """悬浮显示完整 ID（不依赖第三方库）。"""

    def __init__(self, root: tk.Misc):
        self.root = root
        self.win: tk.Toplevel | None = None
        self.label: tk.Label | None = None

    def show(self, text: str, x: int, y: int) -> None:
        self.hide()
        self.win = tk.Toplevel(self.root)
        self.win.wm_overrideredirect(True)
        self.win.wm_geometry("+%d+%d" % (x + 12, y + 16))
        self.label = tk.Label(self.win, text=text, justify="left", bg="#ffffe0",
                              relief="solid", borderwidth=1, font=FONT_SM, padx=6, pady=4)
        self.label.pack()

    def hide(self) -> None:
        if self.win is not None:
            try:
                self.win.destroy()
            except Exception:  # noqa: BLE001
                pass
            self.win = None


class Window:
    def __init__(self, root: tk.Tk, api_port: int, base_dir: str, tray_enabled: bool = True,
                 version: str | None = None):
        self.root = root
        self.port = int(api_port)
        self.base_dir = base_dir
        # 2.0.9 / 规格 §3.6：标题与日志的版本必须来自启动时传入的真实版本，不再写死 v2.0
        self.version = (version or _VERSION or "").strip() or _VERSION
        self.app_title = "DSH 看门狗 v%s" % self.version
        self.api = UiApi(self.port)
        self.w: dict[str, tk.Widget] = {}
        self.actions: "queue.Queue" = queue.Queue()
        self.snapshot_q: "queue.Queue" = queue.Queue()
        self.tip = Tooltip(root)
        self.tray = None
        self.tray_enabled = tray_enabled
        self.alive = True
        self._stop = threading.Event()
        self._workspaces: list[dict] = []
        self._ws_label_to_id: dict[str, str] = {}
        self._ws_loaded_for: str | None = None
        self._cfg_revision: int | None = None
        self._hs_rows: list[tk.Widget] = []
        self._busy = False
        self._busy_prompt = False
        self._prompt_kind = "dsh"
        # 更新流程状态（2.1.0）：只记本界面自己的进度，不持久化
        self._busy_update = False
        self._update_data: dict = {}
        self._update_pkg: dict = {}
        # 2.1.24 §1.3：更新与清理互斥（界面层锁）。从「更新动作开始」到「更新动作结束」、
        # 从「清理统计」到「清理确认结束」都锁住另一入口，防连点与并发点击。
        # 注意：只有界面锁挡不住并发 API，服务端另有进程级维护门（409 忙）。
        self._update_lock_until: str = ""      # "" | "check" | "download" | "install"
        self._cleanup_lock_until: str = ""     # "" | "preview" | "run"
        # 一键清理（2.1.5）
        self._busy_cleanup = False
        # 会话角色面板（2.0.8）：目录缓存 + 标签表 + 加载代次（过期响应丢弃）
        self._catalog: dict | None = None
        self._catalog_gen = 0
        self._cat_ok = False
        self._roles_expanded = False
        self._role_box = None
        self._prov_list: list[str] = []
        self._prov_labels: dict[str, str] = {}
        # 2.1.23 #3：三个角色（thinking/coding/testing）。字典按 ROLE_KEYS 生成，
        # 以后再加角色只需改顶部常量，不会漏桶。
        self._model_labels: dict[str, dict[str, str]] = {k: {} for k in ROLE_KEYS}
        self._effort_labels: dict[str, dict[str, str | None]] = {k: {} for k in ROLE_KEYS}
        # 2.1.23 UI-4：记住每个角色上次载入的选型，主保存只提交**实际变更**的角色，
        # 避免「testing 默认选型不可用」把 thinking/coding 的保存一起阻塞。
        # （C-O1：不再维护 _role_persisted —— 从有效映射里推不出「库里有没有该键」）
        self._role_saved: dict[str, dict | None] = {k: None for k in ROLE_KEYS}

        root.title(self.app_title)
        root.geometry("620x900")
        root.minsize(600, 720)
        icon = ui_tray.default_icon_path(base_dir)
        logx.log("ui.icon", "图标解析", path=icon or "(未找到)")
        try:
            if icon:
                root.iconbitmap(default=icon)
        except Exception as exc:  # noqa: BLE001
            logx.log("ui.icon", "窗口图标设置失败", err=str(exc))
        root.protocol("WM_DELETE_WINDOW", self.hide_to_tray)
        self._build()
        if tray_enabled:
            self._start_tray()
        self._start_poller()
        root.after(300, self._drain)
        root.after(200, self.do_refresh)

    # ---------- 布局 ----------

    def _scroll_host(self) -> tk.Frame:
        host = tk.Frame(self.root)
        host.pack(fill="both", expand=True)
        canvas = tk.Canvas(host, width=CONTENT_W, highlightthickness=0, bd=0)
        bar = ttk.Scrollbar(host, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        inner = tk.Frame(canvas, width=CONTENT_W)
        win_id = canvas.create_window((10, 10), window=inner, anchor="nw", width=CONTENT_W)
        self.w["_canvas"] = canvas

        def _on_conf(e):
            canvas.itemconfigure(win_id, width=max(CONTENT_W, e.width - 20))
            canvas.configure(scrollregion=canvas.bbox("all"))

        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        host.bind("<Configure>", _on_conf)

        def _wheel(e):
            canvas.yview_scroll(int(-1 * (e.delta / 120)), "units")

        canvas.bind_all("<MouseWheel>", _wheel)
        return inner

    def _sec(self, parent: tk.Frame, title: str) -> tk.Frame:
        box = tk.LabelFrame(parent, text=" " + title + " ", font=FONT_BIG, padx=10, pady=8)
        box.pack(fill="x", padx=6, pady=(0, 8))
        return box

    def _build(self) -> None:
        body = self._scroll_host()
        # 标题行：版本号 + 「检查更新」（2.1.0 / 方案 §4「三个用户动作」）
        headrow = tk.Frame(body)
        headrow.pack(fill="x", padx=6, pady=(0, 6))
        head = tk.Label(headrow, text=self.app_title, font=FONT_TITLE, anchor="w")
        head.pack(side="left")
        self.w["title"] = head
        self.w["update_btn"] = ttk.Button(headrow, text="检查更新", width=10,
                                          command=self.do_update_check)
        self.w["update_btn"].pack(side="right")
        box = self._sec(body, "更新")
        self.w["update_label"] = tk.Label(box, text="未检查", font=FONT_SM, fg="#555", anchor="w")
        self.w["update_label"].pack(fill="x")
        urow = tk.Frame(box)
        urow.pack(fill="x", pady=(4, 0))
        dl = ttk.Button(urow, text="下载并校验", width=12, state="disabled",
                        command=self.do_update_download)
        dl.pack(side="left")
        self.w["update_download"] = dl
        ins = ttk.Button(urow, text="更新", width=8, state="disabled",
                         command=self.do_update_install)
        ins.pack(side="left", padx=(6, 0))
        self.w["update_install"] = ins
        self.w["update_hint"] = tk.Label(box, text="", font=FONT_SM, fg="#555", anchor="w")
        self.w["update_hint"].pack(fill="x", pady=(4, 0))

        # 1) 连接区
        conn = self._sec(body, "DSH 连接")
        row = tk.Frame(conn)
        row.pack(fill="x")
        lab = tk.Label(row, text="未连接，需要粘 token", font=FONT_BIG, fg="#b00020", anchor="w")
        lab.pack(fill="x")
        self.w["conn_label"] = lab
        entry = tk.Entry(row, show="\u2022", font=FONT_SM)
        entry.pack(fill="x", pady=(6, 4))
        self.w["conn_entry"] = entry
        brow = tk.Frame(row)
        brow.pack(fill="x")
        btn = ttk.Button(brow, text="连接", width=10, command=self.do_connect)
        btn.pack(side="left")
        self.w["conn_btn"] = btn
        hint = tk.Label(brow, text="从 DSH 设置齿轮 →「浏览器访问」复制带 token 的链接", font=FONT_SM,
                        fg="#555", anchor="w")
        hint.pack(side="left", padx=8)
        self.w["conn_hint"] = hint

        # 2) 状态栏
        st = self._sec(body, "状态")
        sb = tk.Label(st, text="端口 -- · 连接状态 -- · 待领取 -- · 处理中 --", font=FONT_SM, anchor="w")
        sb.pack(fill="x")
        self.w["status_bar"] = sb
        srow = tk.Frame(st)
        srow.pack(fill="x", pady=(4, 0))
        rb = ttk.Button(srow, text="刷新", width=8, command=self.do_refresh)
        rb.pack(side="left")
        self.w["status_refresh"] = rb
        dbg = tk.Label(srow, text="", font=FONT_SM, fg="#555", anchor="w")
        dbg.pack(side="left", padx=8)
        self.w["status_extra"] = dbg

        # 3) 默认设置区
        cfg = self._sec(body, "默认设置")
        r1 = tk.Frame(cfg)
        r1.pack(fill="x")
        tk.Label(r1, text="默认工作区（必选）", font=FONT_SM, width=20, anchor="w").pack(side="left")
        combo = ttk.Combobox(r1, state="readonly", values=[], font=FONT_SM)
        combo.pack(side="left", fill="x", expand=True)
        combo.bind("<<ComboboxSelected>>", lambda e: self._on_ws_pick())
        self.w["ws_combo"] = combo
        self.w["ws_hint"] = tk.Label(cfg, text="未选默认工作区 → 发送按钮禁用", font=FONT_SM,
                                     fg="#b00020", anchor="w")
        self.w["ws_hint"].pack(fill="x", pady=(2, 0))

        r2 = tk.Frame(cfg)
        r2.pack(fill="x", pady=(6, 0))
        tk.Label(r2, text="默认会话", font=FONT_SM, width=20, anchor="w").pack(side="left")
        sid = tk.Entry(r2, font=FONT_SM)
        sid.pack(side="left", fill="x", expand=True)
        self.w["sid_entry"] = sid
        clr = ttk.Button(r2, text="清空", width=6, command=self.do_clear_sid)
        clr.pack(side="left", padx=(6, 0))
        self.w["sid_clear"] = clr

        r3 = tk.Frame(cfg)
        r3.pack(fill="x", pady=(6, 0))
        tk.Label(r3, text="松手超时（分钟）", font=FONT_SM, width=20, anchor="w").pack(side="left")
        idle = tk.Entry(r3, font=FONT_SM, width=6)
        idle.pack(side="left")
        idle.insert(0, "10")
        self.w["idle_entry"] = idle
        save = ttk.Button(r3, text="保存设置", width=10, command=self.do_save_cfg)
        save.pack(side="left", padx=(10, 0))
        self.w["cfg_save"] = save
        self.w["cfg_hint"] = tk.Label(cfg, text="", font=FONT_SM, fg="#555", anchor="w")
        self.w["cfg_hint"].pack(fill="x", pady=(4, 0))

        # 3.5) 会话角色（2.0.8）：摘要恒显示，展开才给三联动下拉
        rl = self._sec(body, "会话角色（建会话用）")
        for role in ROLE_KEYS:
            lab = tk.Label(rl, text="%s：未配置" % ROLE_LABELS[role], font=FONT_SM, fg="#b06000", anchor="w")
            lab.pack(fill="x")
            self.w["role_sum_%s" % role] = lab

        trow = tk.Frame(rl)
        trow.pack(fill="x", pady=(6, 0))
        tog = ttk.Button(trow, text="展开角色配置", width=14, command=self.toggle_roles)
        tog.pack(side="left")
        self.w["roles_toggle"] = tog
        hint = tk.Label(trow, text="展开可配置供应商 / 模型 / 思考档位", font=FONT_SM, fg="#555", anchor="w")
        hint.pack(side="left", padx=8, fill="x", expand=True)
        self.w["roles_hint"] = hint

        box = tk.Frame(rl)
        self._role_box = box
        for role in ROLE_KEYS:
            grp = tk.LabelFrame(box, text=" " + ROLE_LABELS[role] + " ", font=FONT_SM, padx=8, pady=6)
            grp.pack(fill="x", pady=(6, 0))
            for idx, (slot, caption) in enumerate((("provider", "供应商"), ("model", "模型"), ("effort", "思考档位"))):
                row = tk.Frame(grp)
                row.pack(fill="x", pady=(0 if idx == 0 else 4, 0))
                tk.Label(row, text=caption, font=FONT_SM, width=8, anchor="w").pack(side="left")
                cb = ttk.Combobox(row, state="readonly", values=[], font=FONT_SM)
                cb.pack(side="left", fill="x", expand=True)
                self.w["role_%s_%s" % (slot, role)] = cb
            self.w["role_provider_%s" % role].bind("<<ComboboxSelected>>", lambda e, r=role: self._on_provider_pick(r))
            self.w["role_model_%s" % role].bind("<<ComboboxSelected>>", lambda e, r=role: self._on_model_pick(r))

        brow = tk.Frame(box)
        brow.pack(fill="x", pady=(8, 0))
        save = ttk.Button(brow, text="保存角色", width=10, command=self.do_save_roles)
        save.pack(side="left")
        self.w["roles_save"] = save
        rel = ttk.Button(brow, text="重新载入", width=10, command=self.do_reload_roles)
        rel.pack(side="left", padx=(6, 0))
        self.w["roles_reload"] = rel
        # 2.1.23 UI-5：把「测试」的当前默认显式写盘（缺键时它只在内存里，重启后仍会补默认，
        # 但不会出现在 roles_json；点这个按钮就真正落盘，之后 `testing:null` 才等于清空）。
        sd = ttk.Button(brow, text="保存测试默认", width=12, command=self.do_save_testing_default)
        sd.pack(side="left", padx=(6, 0))
        self.w["roles_save_default"] = sd

        dh = tk.Label(box, text="派活建会话会覆盖 DSH 当前默认模型（DSH 侧一起改）", font=FONT_SM,
                      fg="#b06000", anchor="w", justify="left")
        dh.pack(fill="x", pady=(8, 0))
        self.w["roles_default_hint"] = dh

        # 4) 握手中
        hs = self._sec(body, "握手中")
        self.w["hs_count"] = tk.Label(hs, text="握手中（0）", font=FONT_SM, anchor="w")
        self.w["hs_count"].pack(fill="x")
        inner = tk.Frame(hs)
        inner.pack(fill="x", pady=(4, 0))
        self.w["hs_inner"] = inner
        self.w["hs_empty"] = tk.Label(inner, text="暂无握手", font=FONT_SM, fg="#555", anchor="w")
        self.w["hs_empty"].pack(fill="x")

        # 4.5) 会话用量（2.1.17）：事件数 / 观测字节 / 轮次 / 最近观测时间 + 覆盖标记。
        #      只软提醒：阈值跨越弹一次 toast（阶段持久化在库，轮询不重复）；部分观测不显示总量。
        us = self._sec(body, "会话用量（观测值，非模型上下文）")
        self.w["usage_text"] = tk.Label(us, text="尚无观测记录", font=FONT_SM,
                                        fg="#555", anchor="w", justify="left")
        self.w["usage_text"].pack(fill="x")
        urow = tk.Frame(us)
        urow.pack(fill="x", pady=(4, 0))
        ub = ttk.Button(urow, text="刷新用量", width=10, command=self.do_refresh_usage)
        ub.pack(side="left")
        self.w["usage_refresh"] = ub
        self.w["usage_hint"] = tk.Label(urow, text="观测值与模型 token / 上下文窗口无等价关系",
                                        font=FONT_SM, fg="#555", anchor="w")
        self.w["usage_hint"].pack(side="left", padx=8)

        # 5) 两个提示词复制按钮（独立成块）：正文一律来自 /v2/prompts/{dsh|workbuddy}
        cp = self._sec(body, "提示词（复制即用）")
        grid = tk.Frame(cp)
        grid.pack(fill="x")
        for i, kind in enumerate(PROMPT_KINDS):
            b = ttk.Button(grid, text=PROMPT_BUTTON_TEXT[kind],
                           command=lambda k=kind: self.do_copy_prompt(k))
            b.grid(row=0, column=i, sticky="ew", padx=3, pady=3)
            grid.columnconfigure(i, weight=1)
            self.w["copy_" + kind] = b
        self.w["copy_src"] = tk.Label(cp, text=PROMPT_SOURCE_LABEL,
                                      font=FONT_SM, fg="#555", anchor="w")
        self.w["copy_src"].pack(fill="x", pady=(0, 2))
        self.w["copy_hint"] = tk.Label(cp, text="", font=FONT_SM, fg="#555", anchor="w")
        self.w["copy_hint"].pack(fill="x", pady=(4, 0))

        # 6.5) 数据与清理（2.1.5）：一键清理旧日志 / 下载缓存 / 升级备份
        mc = self._sec(body, "数据与清理")
        self.w["data_note"] = tk.Label(
            mc, text="清理只动可重建内容；数据库、登录凭据、runtime.json 一律不碰。",
            font=FONT_SM, fg="#555", anchor="w", justify="left")
        self.w["data_note"].pack(fill="x")
        mrow = tk.Frame(mc)
        mrow.pack(fill="x", pady=(4, 0))
        cb = ttk.Button(mrow, text="清理", width=10, command=self.do_cleanup)
        cb.pack(side="left")
        self.w["cleanup_btn"] = cb
        self.w["cleanup_hint"] = tk.Label(mrow, text="", font=FONT_SM, fg="#555", anchor="w")
        self.w["cleanup_hint"].pack(side="left", padx=8)
        # 兼容旧键名（自检与历史代码可能引用 data_cleanup）
        self.w["data_cleanup"] = cb

        # 6) 手动投递（不显示历史，避免变成聊天区）
        sd = self._sec(body, "手动投递一条输入")
        box = tk.Text(sd, height=3, font=FONT_SM, wrap="word")
        box.pack(fill="x")
        self.w["send_text"] = box
        srow2 = tk.Frame(sd)
        srow2.pack(fill="x", pady=(4, 0))
        sbtn = ttk.Button(srow2, text="发送", width=10, command=self.do_send, state="disabled")
        sbtn.pack(side="left")
        self.w["send_btn"] = sbtn
        self.w["send_result"] = tk.Label(srow2, text="未选默认工作区时不可发送", font=FONT_SM,
                                         fg="#555", anchor="w")
        self.w["send_result"].pack(side="left", padx=8)

        # 7) 页脚
        foot = tk.Frame(body)
        foot.pack(fill="x", padx=6, pady=(0, 14))
        self.w["foot"] = tk.Label(
            foot, text="日志：%s\n端口文件：%s" % (paths.logs_dir(), paths.runtime_json_path()),
            font=FONT_SM, fg="#666", anchor="w", justify="left")
        self.w["foot"].pack(fill="x")

    # ---------- 会话角色（2.0.8） ----------

    def toggle_roles(self) -> None:
        """展开/收起角色配置区：只改可见性，不增减控件键。"""
        self._roles_expanded = not self._roles_expanded
        if self._roles_expanded:
            self._role_box.pack(fill="x", pady=(2, 0))
            self.w["roles_toggle"].configure(text="收起角色配置")
            if not self._cat_ok:
                self.do_reload_roles()
        else:
            self._role_box.pack_forget()
            self.w["roles_toggle"].configure(text="展开角色配置")

    def ui_sample(self) -> dict:
        """HTTP /v2/selftest 的 ui 检查项：按 REQUIRED_WIDGETS（2.0.12 为 40 键）逐键探活。"""
        missing = []
        for key in REQUIRED_WIDGETS:
            widget = self.w.get(key)
            ok = widget is not None
            if ok:
                try:
                    ok = bool(widget.winfo_exists())
                except Exception:
                    ok = False
            if not ok:
                missing.append(key)
        return {"expected": len(REQUIRED_WIDGETS), "observed": len(REQUIRED_WIDGETS) - len(missing),
                "missingKeys": missing}

    def _cat_groups(self) -> list:
        return ((self._catalog or {}).get("groups") or [])

    def _models_for(self, provider) -> list:
        if not provider:
            return []
        for group in self._cat_groups():
            if group.get("id") == provider:
                return group.get("models") or []
        return []

    def _efforts_for(self, provider, model) -> list:
        if not (provider and model):
            return []
        for entry in self._models_for(provider):
            if entry.get("id") == model:
                return ((entry.get("reasoning") or {}).get("efforts") or [])
        return []

    def _label_of(self, mapping, value) -> str:
        if not value:
            return ""
        for label, ident in mapping.items():
            if ident == value:
                return label
        return ""

    def _render_role_summary(self, roles_cfg) -> None:
        """收起状态下的两行当前绑定。"""
        for role in ROLE_KEYS:
            sel = (roles_cfg or {}).get(role)
            if isinstance(sel, dict) and sel.get("provider") and sel.get("model"):
                text = "%s：%s / %s%s" % (
                    ROLE_LABELS[role], sel.get("provider"), sel.get("model"),
                    (" / %s" % sel["reasoningEffort"]) if sel.get("reasoningEffort") else "")
                fg = "#0a6b2f"
            else:
                text = "%s：未配置（用它会 409 ROLE_UNCONFIGURED）" % ROLE_LABELS[role]
                fg = "#b06000"
            self.w["role_sum_%s" % role].configure(text=text, fg=fg)

    def _set_roles_enabled(self, ok: bool) -> None:
        state = "readonly" if ok else "disabled"
        for role in ROLE_KEYS:
            self.w["role_provider_%s" % role].configure(state=state)
            self.w["role_model_%s" % role].configure(state=state)
            if not ok:
                self.w["role_effort_%s" % role].configure(state="disabled")
        self.w["roles_save"].configure(state="normal" if ok else "disabled")

    def _fill_effort(self, role, provider, model, chosen) -> None:
        combo = self.w["role_effort_%s" % role]
        efforts = self._efforts_for(provider, model)
        if not efforts:
            self._effort_labels[role] = {}
            combo.configure(values=[NO_EFFORT_LABEL], state="disabled")
            combo.set(NO_EFFORT_LABEL)
            return
        labels = {EFFORT_DEFAULT_LABEL: None}
        values = [EFFORT_DEFAULT_LABEL]
        for entry in efforts:
            ident = entry.get("id")
            if not ident:
                continue
            label = entry.get("name") or ident
            if label in labels:
                label = "%s · %s" % (label, _short(ident, 6))
            labels[label] = ident
            values.append(label)
        self._effort_labels[role] = labels
        combo.configure(values=values, state="readonly" if self._cat_ok else "disabled")
        combo.set(self._label_of(labels, chosen) or EFFORT_DEFAULT_LABEL)

    def _fill_role(self, role, sel) -> None:
        """按一条 selection（可为 None）把供应商/模型/档位三个下拉摆好。"""
        sel = sel if isinstance(sel, dict) else {}
        provider = sel.get("provider")
        self.w["role_provider_%s" % role].set(self._label_of(self._prov_labels, provider))
        labels = {}
        values = []
        for entry in self._models_for(provider):
            ident = entry.get("id")
            if not ident:
                continue
            label = entry.get("name") or ident
            if label in labels:
                label = "%s · %s" % (label, _short(ident, 6))
            labels[label] = ident
            values.append(label)
        self._model_labels[role] = labels
        combo = self.w["role_model_%s" % role]
        combo.configure(values=values)
        combo.set(self._label_of(labels, sel.get("model")))
        self._fill_effort(role, provider, sel.get("model"), sel.get("reasoningEffort"))

    def _apply_roles(self, cfg, cat, quiet: bool = False) -> None:
        self._catalog = cat or {}
        groups = self._cat_groups()
        self._cat_ok = bool(groups)
        if cfg:
            self._cfg_revision = cfg.get("revision")
        roles_cfg = (cfg or {}).get("roles") or {}
        self._prov_list = []
        self._prov_labels = {}
        for group in groups:
            ident = group.get("id")
            if not ident:
                continue
            label = group.get("name") or ident
            if label in self._prov_labels:
                label = "%s · %s" % (label, _short(ident, 6))
            self._prov_list.append(label)
            self._prov_labels[label] = ident
        for role in ROLE_KEYS:
            self.w["role_provider_%s" % role].configure(values=self._prov_list)
            self._fill_role(role, roles_cfg.get(role))
            # UI-4/UI-5：记住「上次载入的选型」与「库里是否真的存了这个键」。
            # 只记住「上次载入的选型」，用于判断用户有没有改动（主保存按钮据此提交）。
            # C-O1：这里**不再**推导「库里有没有这个键」——`roles_cfg` 来自 GET 的**有效映射**，
            # testing 缺键时默认值也会出现在这里，所以按「非空」推「已落盘」永远推不准。
            # 「显式保存当前默认」改由独立的「保存测试默认」按钮承担（do_save_testing_default）。
            sel = roles_cfg.get(role)
            self._role_saved[role] = (
                {"provider": sel.get("provider"), "model": sel.get("model"),
                 **({"reasoningEffort": sel["reasoningEffort"]}
                    if sel.get("reasoningEffort") else {})}
                if isinstance(sel, dict) and sel.get("provider") and sel.get("model")
                else None)
        self._render_role_summary(roles_cfg)
        self._set_roles_enabled(self._cat_ok)

        default = (self._catalog.get("default") or {})
        if self._cat_ok and default:
            dtxt = "DSH 当前默认模型：%s / %s%s" % (
                default.get("provider") or "-", default.get("model") or "-",
                (" / %s" % default["reasoningEffort"]) if default.get("reasoningEffort") else "")
        elif self._cat_ok:
            dtxt = "DSH 当前默认模型：目录未给出"
        else:
            dtxt = "没读到模型目录，暂时无法选择供应商"
        self.w["roles_default_hint"].configure(
            text=dtxt + "\n派活建会话会覆盖它（DSH 侧一起改），不会自动改回", fg="#b06000")
        if quiet:
            return
        if self._cat_ok:
            failures = self._catalog.get("failures") or []
            hint = "模型目录：%d 个供应商可读" % len(groups)
            if failures:
                names = ", ".join(str(item.get("providerId")) for item in failures[:3])
                hint += "，%d 个读不到（%s）" % (len(failures), names)
            self.w["roles_hint"].configure(text=hint, fg="#555")
        else:
            self.w["roles_hint"].configure(text="未连 DSH：先在上方粘 token 点连接，再回来配角色", fg="#b00020")

    def _on_provider_pick(self, role) -> None:
        provider = self._prov_labels.get(self.w["role_provider_%s" % role].get().strip())
        self._fill_role(role, {"provider": provider} if provider else None)
        self._set_roles_enabled(self._cat_ok)

    def _on_model_pick(self, role) -> None:
        provider = self._prov_labels.get(self.w["role_provider_%s" % role].get().strip())
        model = (self._model_labels.get(role) or {}).get(self.w["role_model_%s" % role].get().strip())
        self._fill_effort(role, provider, model, None)

    def _current_selection(self, role):
        """把三个下拉读成一条 selection；两个都空视为清空。"""
        provider = self._prov_labels.get(self.w["role_provider_%s" % role].get().strip())
        model = (self._model_labels.get(role) or {}).get(self.w["role_model_%s" % role].get().strip())
        if not provider and not model:
            return None
        if not provider or not model:
            raise ValueError("%s：供应商和模型必须都选" % ROLE_LABELS[role])
        sel = {"provider": provider, "model": model}
        effort = (self._effort_labels.get(role) or {}).get(self.w["role_effort_%s" % role].get().strip())
        if effort:
            sel["reasoningEffort"] = effort
        return sel

    def do_reload_roles(self) -> None:
        """重新读 config + 模型目录；过期响应按加载代次丢弃。"""
        self._catalog_gen += 1
        gen = self._catalog_gen
        self.w["roles_hint"].configure(text="正在读取模型目录…", fg="#333")

        def work():
            cfg = None
            cat = None
            err = None
            try:
                cfg = self.api.config()
                inst = None
                try:
                    status = self.api.status() or {}
                    inst = status.get("instanceId") or ((status.get("dsh") or {}).get("instanceId"))
                except UiApiError:
                    inst = None
                cat = self.api.models(inst)
            except UiApiError as exc:
                err = exc

            def done():
                if gen != self._catalog_gen:
                    return
                if err is not None:
                    self._cat_ok = False
                    self.w["roles_hint"].configure(
                        text="模型目录读取失败：%s — %s" % (err.code, err.message), fg="#b00020")
                    self._set_roles_enabled(False)
                    self.w["roles_default_hint"].configure(
                        text="目录读不到时不能保存角色；修好连接后点「重新载入」", fg="#b06000")
                    return
                self._apply_roles(cfg, cat)

            self.root.after(0, done)

        threading.Thread(target=work, name="ui-roles", daemon=True).start()

    def do_save_roles(self) -> None:
        """2.1.23 UI-4：主保存——**只提交用户实际改动过的角色**。

        C-O1 修正：不再尝试用 `_role_persisted` 判断「库里有没有该键」（那件事从 GET 的
        有效映射里推不出来）。主保存只按 `cur != prev` 提交；「把 testing 的内存默认真正写盘」
        由独立的「保存测试默认」按钮负责（`do_save_testing_default`，即 UI-5）。

        这样即使 testing 的默认选型在目录里不可用，也不会拖住 thinking/coding 的保存。
        """
        if not self._cat_ok:
            self.w["roles_hint"].configure(text="未连 DSH：先粘 token 连上，再保存角色", fg="#b00020")
            return
        if self._cfg_revision is None:
            self.w["roles_hint"].configure(text="还没拿到配置 revision，先点「重新载入」", fg="#b06000")
            return
        roles = {}
        try:
            for role in ROLE_KEYS:
                cur = self._current_selection(role)
                prev = self._role_saved.get(role)
                if cur != prev:
                    roles[role] = cur
        except ValueError as exc:
            self.w["roles_hint"].configure(text=str(exc), fg="#b00020")
            return
        if not roles:
            self.w["roles_hint"].configure(text="没有变更，无需保存", fg="#333")
            return
        body = {"revision": self._cfg_revision, "roles": roles}
        self.w["roles_save"].configure(state="disabled")
        self.w["roles_hint"].configure(
            text="正在保存（%s）…" % "、".join(ROLE_LABELS.get(k, k) for k in roles), fg="#333")

        def work():
            cfg = None
            err = None
            message = ("角色已保存", "#0a6b2f")
            try:
                cfg = self.api.config_patch(body)
                message = ("角色已保存（revision %s；本次提交 %s）"
                           % (cfg.get("revision"),
                              "、".join(ROLE_LABELS.get(k, k) for k in roles)), "#0a6b2f")
            except UiApiError as exc:
                err = exc
                if exc.code == "CONFIG_CONFLICT":
                    message = ("配置已被别处改动，正在重新载入最新（%s）" % exc.message, "#b06000")
                else:
                    message = ("保存失败：%s — %s" % (exc.code, exc.message), "#b00020")

            def done():
                self.w["roles_save"].configure(state="normal" if self._cat_ok else "disabled")
                self.w["roles_hint"].configure(text=message[0], fg=message[1])
                if cfg is not None:
                    self._apply_roles(cfg, self._catalog or {}, quiet=True)
                elif err is not None and err.code == "CONFIG_CONFLICT":
                    self.do_reload_roles()

            self.root.after(0, done)

        threading.Thread(target=work, name="ui-rolessave", daemon=True).start()

    def do_save_testing_default(self) -> None:
        """2.1.23 UI-5：把「测试」角色的当前选型**显式落盘**。

        为什么单列一个按钮：testing 缺键时服务端在内存补默认（不落库），所以界面上看到的
        「magpie / workbuddy-ai/hy4flash-free」其实不在 roles_json 里。点这个按钮才真正写盘。
        写盘之后再 `testing:null` 才是「用户显式清空」，重启不会被补回默认。
        """
        if not self._cat_ok:
            self.w["roles_hint"].configure(text="未连 DSH：先粘 token 连上，再保存", fg="#b00020")
            return
        if self._cfg_revision is None:
            self.w["roles_hint"].configure(text="还没拿到配置 revision，先点「重新载入」", fg="#b06000")
            return
        try:
            sel = self._current_selection("testing")
        except ValueError as exc:
            self.w["roles_hint"].configure(text=str(exc), fg="#b00020")
            return
        if not sel:
            self.w["roles_hint"].configure(
                text="「测试」当前没有选型可保存：请先在展开区选供应商与模型", fg="#b06000")
            return
        body = {"revision": self._cfg_revision, "roles": {"testing": sel}}
        self.w["roles_save_default"].configure(state="disabled")
        self.w["roles_hint"].configure(text="正在把「测试」当前选型写入配置…", fg="#333")

        def work():
            cfg = None
            err = None
            message = ("「测试」默认已写入配置", "#0a6b2f")
            try:
                cfg = self.api.config_patch(body)
                message = ("「测试」默认已写入（revision %s；%s / %s）"
                           % (cfg.get("revision"), sel.get("provider"), sel.get("model")),
                           "#0a6b2f")
            except UiApiError as exc:
                err = exc
                if exc.code == "CONFIG_CONFLICT":
                    message = ("配置已被别处改动，正在重新载入最新（%s）" % exc.message, "#b06000")
                else:
                    message = ("保存失败：%s — %s" % (exc.code, exc.message), "#b00020")

            def done():
                self.w["roles_save_default"].configure(
                    state="normal" if self._cat_ok else "disabled")
                self.w["roles_hint"].configure(text=message[0], fg=message[1])
                if cfg is not None:
                    self._apply_roles(cfg, self._catalog or {}, quiet=True)
                elif err is not None and err.code == "CONFIG_CONFLICT":
                    self.do_reload_roles()

            self.root.after(0, done)

        threading.Thread(target=work, name="ui-roles-savedefault", daemon=True).start()

    # ---------- 托盘 ----------

    def _start_tray(self) -> None:
        try:
            self.tray = ui_tray.TrayController(self.app_title, ui_tray.default_icon_path(self.base_dir),
                                               self.actions)
            ok = self.tray.start()
            if not ok:
                logx.log("ui.tray", "托盘不可用，关窗只最小化", err=self.tray.err)
        except Exception as e:  # noqa: BLE001
            logx.log("ui.tray", "托盘初始化失败", err="%s: %s" % (type(e).__name__, e))

    def hide_to_tray(self) -> None:
        if self.tray is not None and getattr(self.tray, "ok", False):
            self.root.withdraw()
            logx.log("ui.hide", "窗口已缩到托盘")
        else:
            self.root.iconify()

    def show_window(self) -> None:
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def quit_app(self) -> None:
        self.alive = False
        self._stop.set()
        if self.tray is not None:
            self.tray.stop()
        try:
            self.root.destroy()
        except Exception:  # noqa: BLE001
            pass

    def _drain(self) -> None:
        try:
            while True:
                action, payload = self.actions.get_nowait()
                if action == "show":
                    self.show_window()
                elif action == "refresh":
                    self.do_refresh()
                elif action == "quit":
                    self.quit_app()
                    return
                elif action == "prompt_ok":
                    self._on_prompt("prompt_ok", payload)
                elif action == "prompt_err":
                    self._on_prompt("prompt_err", payload)
                elif action in ("update_ok", "update_err"):
                    self._on_update(action, payload)
                elif action in ("update_dl_ok", "update_dl_err"):
                    self._on_update_download(action, payload)
                elif action in ("update_ins_ok", "update_ins_err"):
                    self._on_update_install(action, payload)
                elif action == "cleanup_preview":
                    self._on_cleanup_preview(payload)
                elif action == "cleanup_done":
                    self._on_cleanup_done(payload)
                elif action == "cleanup_err":
                    self._on_cleanup_err(payload)
        except queue.Empty:
            pass
        try:
            while True:
                snap = self.snapshot_q.get_nowait()
                self._apply_snapshot(snap)
        except queue.Empty:
            pass
        if self.alive:
            self.root.after(150, self._drain)

    # ---------- 轮询 ----------

    def _start_poller(self) -> None:
        def loop():
            while not self._stop.wait(POLL_MS / 1000.0):
                snap = {"at": time.time(), "err": None}
                try:
                    snap["status"] = self.api.status()
                    snap["state"] = self.api.state()
                    snap["handshakes"] = (self.api.handshakes() or {}).get("items", [])
                    snap["config"] = self.api.config()
                    # 2.1.17：轮询只读库内用量摘要（observe=0，不触发上游拉取）
                    snap["usage"] = self.api.session_usage(observe=False)
                    st_ = snap["status"] or {}
                    inst = st_.get("instanceId") or ((st_.get("dsh") or {}).get("instanceId"))
                    if not inst:
                        # 不能静默跳过：把 /status 原文落日志，界面另给提示（M5 复核 §4）
                        # 但只在"状态变化"时记一条——否则未连接时每 2 秒刷一行，一天四万行（V2.0.4 修）
                        warn_key = (st_.get("instanceId"), (st_.get("dsh") or {}).get("state"),
                                    bool(st_.get("hasCredential")))
                        if warn_key != getattr(self, "_ws_warn_key", None):
                            self._ws_warn_key = warn_key
                            logx.log("ui.ws", "未取到实例 ID，工作区列表不加载", status=_short(json.dumps(
                                {"instanceId": st_.get("instanceId"),
                                 "dsh": st_.get("dsh")}, ensure_ascii=False), 400))
                    else:
                        self._ws_warn_key = None
                        if inst != self._ws_loaded_for:
                            snap["workspaces"] = (self.api.workspaces(inst) or {}).get("items", [])
                except UiApiError as e:
                    snap["err"] = e
                self.snapshot_q.put(snap)

        threading.Thread(target=loop, name="ui-poller", daemon=True).start()

    def _apply_snapshot(self, snap: dict) -> None:
        err = snap.get("err")
        status = snap.get("status") or {}
        state = snap.get("state") or {}
        inst = status.get("instanceId")
        dsh = (status.get("dsh") or {})
        dsh_state = dsh.get("state") or "unknown"
        avail = int((state.get("inbox") or {}).get("available") or 0)
        claimed = int((state.get("inbox") or {}).get("claimed") or 0)
        self.w["status_bar"].configure(
            text="端口 %d · 连接 %s · 待领取 %d · 处理中 %d" % (
                self.port, _STATE_CN.get(dsh_state, dsh_state), avail, claimed))
        if inst:
            self.w["status_extra"].configure(
                text="实例 %s · 凭据 %s" % (_short(inst, 8), "有" if status.get("hasCredential") else "无"))
        else:
            # 取不到实例 ID 时必须说出来，否则用户只看到空下拉框、不知道哪里坏了
            self.w["status_extra"].configure(
                text="未取到实例 ID（%s）· 凭据 %s" % (
                    _STATE_CN.get(dsh_state, dsh_state), "有" if status.get("hasCredential") else "无"))

        if err is not None:
            self._set_conn_text("看门狗自身接口异常（%s）" % err.code, "#b00020")
        elif not status.get("hasCredential"):
            self._set_conn_text("未连接，需要粘 token", "#b00020")
        elif dsh_state == "connected":
            self._set_conn_text("已连接 · %s" % _short(inst or "-", 8), "#0a6b2f")
        elif dsh_state in ("unauthorized", "auth-failed"):
            self._set_conn_text("鉴权失效：token 过期，请重新粘链接", "#b00020")
        elif dsh_state in ("unreachable", "connect-failed", "offline"):
            self._set_conn_text("连不上 DSH：检查 DSH 是否在运行 / 端口是否对", "#b06000")
        else:
            self._set_conn_text("已保存凭据但 DSH 状态未知（%s）" % dsh_state, "#b06000")

        cfg = snap.get("config") or state.get("config") or {}
        if cfg:
            self._cfg_revision = cfg.get("revision")
            if self.w["sid_entry"].get().strip() == "" and cfg.get("defaultSessionId"):
                self.w["sid_entry"].insert(0, cfg["defaultSessionId"])
            if not self.w["idle_entry"].get().strip():
                self.w["idle_entry"].insert(0, str(cfg.get("idleTimeoutMinutes") or 10))
            self._set_ws_from_cfg(cfg.get("defaultWorkspaceId"))
            self._render_role_summary(cfg.get("roles") or {})

        if "workspaces" in snap:
            self._workspaces = snap["workspaces"] or []
            self._ws_loaded_for = inst
            self._fill_ws_combo()

        self._render_handshakes(snap.get("handshakes") or [])
        if "usage" in snap:
            try:
                self._render_usage(snap.get("usage"))
            except Exception as e:  # noqa: BLE001 - 用量展示失败不阻塞轮询
                logx.log("ui.usage.render", "用量渲染失败", err=str(e))

    def _set_conn_text(self, text: str, color: str) -> None:
        self.w["conn_label"].configure(text=text, fg=color)

    def _set_ws_from_cfg(self, wid: str | None) -> None:
        if not wid or not self._ws_label_to_id:
            return
        for label, value in self._ws_label_to_id.items():
            if value == wid:
                if self.w["ws_combo"].get() != label:
                    self.w["ws_combo"].set(label)
                self._apply_ws_state()
                return

    def _fill_ws_combo(self) -> None:
        labels = []
        self._ws_label_to_id = {}
        for it in self._workspaces:
            title = it.get("title") or "(未命名)"
            wid = it.get("workspaceId") or ""
            label = "%s · %s" % (title, _short(wid, 6))
            labels.append(label)
            self._ws_label_to_id[label] = wid
        self.w["ws_combo"].configure(values=labels)
        self.w["ws_hint"].configure(
            text=("共 %d 个工作区；未选则发送禁用" % len(labels)) if labels else "读不到工作区（DSH 未连接？）")
        self._apply_ws_state()

    def _on_ws_pick(self) -> None:
        self._apply_ws_state()
        self.do_save_cfg()

    def _apply_ws_state(self) -> None:
        has = bool(self.w["ws_combo"].get().strip())
        self.w["send_btn"].configure(state="normal" if has else "disabled")
        if has:
            self.w["send_result"].configure(text="就绪", fg="#0a6b2f")
        else:
            self.w["send_result"].configure(text="未选默认工作区时不可发送", fg="#555")

    def _render_handshakes(self, items: list[dict]) -> None:
        for row in self._hs_rows:
            try:
                row.destroy()
            except Exception:  # noqa: BLE001
                pass
        self._hs_rows = []
        self.w["hs_count"].configure(text="握手中（%d）" % len(items))
        if items:
            self.w["hs_empty"].pack_forget()
        else:
            if not self.w["hs_empty"].winfo_ismapped():
                self.w["hs_empty"].pack(fill="x")
        now = int(time.time() * 1000)
        for it in items:
            row = tk.Frame(self.w["hs_inner"])
            row.pack(fill="x", pady=1)
            # 2.1.24 §4：文本渲染统一走 handshake_line（无 GUI 也能断言同一份口径）：
            # 角色冻结标题整串显示、时长窄窗次行、tooltip 完整 ID + shortName。
            line = handshake_line(it, now)
            lab = tk.Label(row, text=(line["twoLine"] if line["useTwoLine"] else line["oneLine"]),
                           font=FONT_SM, anchor="w", justify="left")
            lab.pack(side="left", fill="x", expand=True)
            lab.bind("<Enter>", lambda e, t=line["tooltip"]: self.tip.show(t, e.x_root, e.y_root))
            lab.bind("<Leave>", lambda e: self.tip.hide())
            btn = ttk.Button(row, text="松手", width=6,
                             command=lambda i=it: self.do_release(i.get("leaseId"),
                                                                  i.get("generation")))
            btn.pack(side="right")
            self._hs_rows.append(row)

    # ---------- 会话用量（2.1.17） ----------

    @staticmethod
    def _fmt_bytes(n) -> str:
        try:
            n = int(n or 0)
        except (TypeError, ValueError):
            n = 0
        if n >= 1024 * 1024:
            return "%.1f MiB" % (n / (1024 * 1024.0))
        if n >= 1024:
            return "%.1f KiB" % (n / 1024.0)
        return "%d B" % n

    def _usage_line(self, u: dict) -> str:
        """单条 usage → 一行展示。coverage=partial 标「部分观测」。"""
        if not u or not u.get("dshSessionId"):
            return ""
        sid = _short(str(u.get("dshSessionId")), 10)
        cov = " [部分观测]" if u.get("coverage") == "partial" else ""
        stage = u.get("warningStage") or 0
        stage_txt = {1: " · 阶段1提醒", 2: " · 阶段2提醒"}.get(stage, "")
        last_obs = u.get("lastObservedAt")
        last_txt = ""
        if last_obs:
            try:
                last_txt = time.strftime("%m-%d %H:%M", time.localtime(int(last_obs) / 1000))
            except (TypeError, ValueError, OSError):
                last_txt = "--"
        return ("会话 %s · 事件 %s · 观测 %s · 轮次 %s · 最近观测 %s%s%s"
                % (sid, u.get("observedEventCount") or 0,
                   self._fmt_bytes(u.get("observedPayloadBytes")),
                   u.get("observedTurnCount") or 0,
                   last_txt, stage_txt, cov))

    def _render_usage(self, data: dict | None) -> None:
        items = (data or {}).get("items") or []
        lines = [self._usage_line(u) for u in items]
        lines = [ln for ln in lines if ln]
        if lines:
            self.w["usage_text"].configure(text="\n".join(lines[:6]), fg="#333")
        else:
            self.w["usage_text"].configure(text="尚无观测记录", fg="#555")

    def _usage_toast(self, u: dict) -> None:
        """阶段跨越弹一次 toast（阶段已在库内持久化，重复轮询不会重复弹）。"""
        stage = u.get("warningStage") or 0
        text_tpl = {1: "会话已积累较多记录（事件 {n}，观测 {size}）；新议题可另开会话。\n"
                       "这是观测提醒，不代表模型上下文已满。",
                    2: "会话记录已较多（事件 {n}，观测 {size}）。\n"
                       "这是观测提醒，不代表模型上下文已满；新议题可另开会话，"
                       "另开会话不会清除旧会话上下文。"}.get(stage)
        if not text_tpl:
            return
        msg = text_tpl.format(n=u.get("observedEventCount") or 0,
                              size=self._fmt_bytes(u.get("observedPayloadBytes")))
        if u.get("coverage") == "partial":
            msg += "\n当前为部分观测"
        try:
            toast = tk.Toplevel(self.root)
            toast.title("会话用量提醒")
            toast.attributes("-topmost", True)
            tk.Label(toast, text=msg, font=FONT_SM, justify="left",
                     padx=12, pady=10).pack()
            ttk.Button(toast, text="知道了", width=10,
                       command=toast.destroy).pack(pady=(0, 10))
            toast.update_idletasks()
            w, h = toast.winfo_reqwidth(), toast.winfo_reqheight()
            x = self.root.winfo_x() + (self.root.winfo_width() - w) // 2
            y = self.root.winfo_y() + max(0, (self.root.winfo_height() - h) // 3)
            toast.geometry("+%d+%d" % (x, y))
            self.root.after(8000, toast.destroy)
        except Exception as e:  # noqa: BLE001 - toast 失败不阻塞主流程
            logx.log("ui.usage.toast", "toast 弹出失败", err=str(e))

    def do_refresh_usage(self) -> None:
        """手动刷新：observe=1，触发一次上游增量观测（阶段跨越只在此弹 toast）。"""
        self.w["usage_refresh"].configure(state="disabled")
        self.w["usage_hint"].configure(text="正在观测…", fg="#b06000")

        def work():
            out, err = None, None
            try:
                out = self.api.session_usage(observe=True)
            except UiApiError as e:
                err = e
            self.root.after(0, lambda: self._on_usage(out, err))

        threading.Thread(target=work, name="ui-usage", daemon=True).start()

    def _on_usage(self, out, err) -> None:
        self.w["usage_refresh"].configure(state="normal")
        if err is not None:
            self.w["usage_hint"].configure(text="用量读取失败：%s" % err.code, fg="#b00020")
            return
        self.w["usage_hint"].configure(text="观测值与模型 token / 上下文窗口无等价关系",
                                       fg="#555")
        self._render_usage(out)
        # 每会话每阶段只弹一次：本地记录已弹过的最高阶段，与库内 warning_stage 双保险。
        prev = getattr(self, "_usage_stage_seen", {})
        seen = dict(prev)
        for u in ((out or {}).get("items") or []):
            key = (u.get("instanceId"), u.get("dshSessionId"))
            stage = u.get("warningStage") or 0
            if stage > prev.get(key, 0):
                self._usage_toast(u)
            seen[key] = max(stage, prev.get(key, 0))
        self._usage_stage_seen = seen

    # ---------- 动作 ----------

    def do_refresh(self) -> None:
        try:
            status = self.api.status()
        except UiApiError as e:
            self.w["status_extra"].configure(text="刷新失败：%s" % e.code)
            return
        inst = status.get("instanceId")
        if inst:
            try:
                self._workspaces = (self.api.workspaces(inst) or {}).get("items", [])
                self._ws_loaded_for = inst
                self._fill_ws_combo()
            except UiApiError as e:
                self.w["ws_hint"].configure(text="工作区读取失败：%s" % e.code)

    def do_connect(self) -> None:
        raw = self.w["conn_entry"].get().strip()
        if not raw:
            self._set_conn_text("请先粘带 token 的链接或 cookie", "#b00020")
            return
        self.w["conn_btn"].configure(state="disabled")
        self._set_conn_text("正在连接…", "#333")

        def work():
            try:
                out = self.api.connect(raw)
                msg = ("已连接 · %s" % _short(out.get("instanceId"), 8), "#0a6b2f")
                logx.log("ui.connect", "连接成功", instance=out.get("instanceId"))
                self.w["conn_entry"].delete(0, "end")
            except UiApiError as e:
                msg = ("连接失败：%s — %s" % (e.code, e.message), "#b00020")
                logx.log("ui.connect", "连接失败", code=e.code, msg=e.message)
            self.root.after(0, lambda: (self._set_conn_text(*msg),
                                        self.w["conn_btn"].configure(state="normal"),
                                        self.do_refresh()))

        threading.Thread(target=work, name="ui-connect", daemon=True).start()

    def do_clear_sid(self) -> None:
        self.w["sid_entry"].delete(0, "end")
        self.do_save_cfg(clear_sid=True)

    def do_save_cfg(self, clear_sid: bool = False) -> None:
        if self._cfg_revision is None:
            self.w["cfg_hint"].configure(text="还没拿到配置 revision，稍后再存（或先点刷新）", fg="#b06000")
            return
        body = {"revision": self._cfg_revision}
        wid = self._ws_label_to_id.get(self.w["ws_combo"].get().strip())
        if wid:
            body["defaultWorkspaceId"] = wid
        sid = self.w["sid_entry"].get().strip()
        body["defaultSessionId"] = None if (clear_sid or not sid) else sid
        raw_idle = self.w["idle_entry"].get().strip()
        if raw_idle.isdigit():
            body["idleTimeoutMinutes"] = int(raw_idle)
        elif raw_idle:
            self.w["cfg_hint"].configure(text="松手超时必须填数字（分钟）", fg="#b00020")
            return

        def work():
            try:
                cfg = self.api.config_patch(body)
                msg = ("设置已保存（revision %s）" % cfg.get("revision"), "#0a6b2f")
            except UiApiError as e:
                msg = ("保存失败：%s — %s" % (e.code, e.message), "#b00020")
            self.root.after(0, lambda: self.w["cfg_hint"].configure(text=msg[0], fg=msg[1]))

        threading.Thread(target=work, name="ui-savecfg", daemon=True).start()

    def do_release(self, lease_id: str, generation) -> None:
        if not lease_id:
            return

        def work():
            try:
                self.api.release(lease_id, int(generation))
                logx.log("ui.release", "已松手", lease=lease_id, gen=generation)
                self.root.after(0, self.do_refresh)
            except UiApiError as e:
                self.root.after(0, lambda: self.w["status_extra"].configure(
                    text="松手失败：%s — %s" % (e.code, e.message)))

        threading.Thread(target=work, name="ui-release", daemon=True).start()

    # ---------- 提示词复制（2.0.12） ----------

    def _clipboard_put(self, text: str) -> bool:
        """把正文放进剪贴板；失败返回 False（绝不回落到旧文本）。"""
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self.root.update()
            return True
        except Exception as exc:  # noqa: BLE001 剪贴板被别的进程锁住要报出来
            logx.log("ui.copy", "写剪贴板失败", err="%s: %s" % (type(exc).__name__, exc))
            return False

    def _prompt_buttons(self, state: str) -> None:
        for kind in PROMPT_KINDS:
            widget = self.w.get("copy_" + kind)
            if widget is not None:
                widget.configure(state=state)

    def copy_prompt_sync(self, kind: str) -> dict:
        """同步取一份正文并复制（给界面自检用；界面按钮走线程版）。"""
        role = PROMPT_ROLE_LABEL.get(kind, kind)
        try:
            data = self.api.prompt(kind) or {}
        except UiApiError as exc:
            self.w["copy_hint"].configure(
                text="读取 %s 提示词失败：%s — %s" % (role, exc.code, exc.message), fg="#b00020")
            return {"ok": False, "code": exc.code, "message": exc.message}
        content = (data.get("content") or "")
        if not content.strip():
            self.w["copy_hint"].configure(text="读取提示词失败：正文为空", fg="#b00020")
            return {"ok": False, "code": "EMPTY", "message": "正文为空"}
        if not self._clipboard_put(content):
            self.w["copy_hint"].configure(text="读取 %s 提示词失败：剪贴板不可写" % role, fg="#b00020")
            return {"ok": False, "code": "CLIPBOARD", "message": "剪贴板不可写"}
        self.w["copy_hint"].configure(
            text="已复制 %s 提示词（%d 字）" % (role, len(content)), fg="#0a6b2d")
        return {"ok": True, "content": content, "chars": len(content),
                "source": data.get("source") or "", "sections": data.get("sections") or []}

    # ---------- 更新（2.1.0 / 方案 §4） ----------

    def _update_state(self, label: str, hint: str = "", *, dl: str = "disabled",
                      ins: str = "disabled", fg: str = "#555") -> None:
        self.w["update_label"].configure(text=label, fg=fg)
        self.w["update_hint"].configure(text=hint, fg="#b00020" if fg == "#b00020" else "#555")
        self.w["update_download"].configure(state=dl)
        self.w["update_install"].configure(state=ins)

    # ---------- 更新/清理互斥（2.1.24 §1.3） ----------

    def _cleanup_busy_for_update(self) -> bool:
        return bool(self._cleanup_lock_until) or self._busy_cleanup

    def _update_busy_for_cleanup(self) -> bool:
        return bool(self._update_lock_until) or self._busy_update

    def _sync_update_buttons(self) -> None:
        """按当前锁状态刷新更新区按钮：被清理占用时一律禁点（含检查按钮）。"""
        blocked = self._cleanup_busy_for_update()
        try:
            self.w["update_btn"].configure(state="disabled" if blocked else "normal")
            if blocked:
                self.w["update_download"].configure(state="disabled")
                self.w["update_install"].configure(state="disabled")
        except Exception:  # noqa: BLE001
            pass

    def _sync_cleanup_button(self) -> None:
        """按当前锁状态刷新清理按钮：更新动作进行中一律禁点。"""
        blocked = self._update_busy_for_cleanup()
        try:
            self.w["cleanup_btn"].configure(state="disabled" if blocked else "normal")
        except Exception:  # noqa: BLE001
            pass

    def do_update_check(self) -> None:
        """只读检查。失败绝不显示成「已是最新」。"""
        if self._busy_update or self._cleanup_busy_for_update():
            return
        self._busy_update = True
        self._update_lock_until = "check"
        self.w["update_btn"].configure(state="disabled")
        self._sync_cleanup_button()
        self._update_state("检查中…", "正在读取清单")

        def work():
            try:
                data = self.api.update_check() or {}
                self.actions.put(("update_ok", data))
            except UiApiError as exc:
                self.actions.put(("update_err", exc))

        threading.Thread(target=work, name="update-check", daemon=True).start()

    def _on_update(self, action: str, payload) -> None:
        self._busy_update = False
        self._update_lock_until = ""
        self.w["update_btn"].configure(state="normal")
        self._sync_cleanup_button()
        if action == "update_err":
            code = getattr(payload, "code", "UI_ERROR")
            message = getattr(payload, "message", "") or ""
            # 重查失败要清空旧包态：否则上一次的「已验包」还会让安装按钮可点，
            # 用户以为装的是这次的包（2.1.24 §1.3 UI 顺序）。
            self._update_data = {}
            self._update_pkg = {}
            self._update_state("检查更新失败", "读取更新清单失败：%s — %s" % (code, message),
                               fg="#b00020")
            logx.log("ui.update", "检查更新失败", code=code)
            return
        data = payload or {}
        self._update_data = data
        # 每次重查都清空旧包态：清单可能已变化，旧的 path/sha 不再代表这次的包
        self._update_pkg = {}
        cur = data.get("currentVersion") or self.version
        latest = data.get("latestVersion") or "?"
        if not data.get("hasUpdate"):
            self._update_state("已是最新（%s）" % cur, "当前 %s，远端 %s" % (cur, latest),
                               fg="#0a6b2d")
            return
        if not data.get("eligible"):
            self._update_state(
                "有新版 %s，但不能直接升级" % latest,
                "当前 %s 低于最低直升版本 %s，请分段升级：先升到 %s"
                % (cur, data.get("minVersion") or "?", data.get("minVersion") or "?"),
                fg="#b06000")
            return
        size_mb = (int(data.get("size") or 0)) / 1048576.0
        self._update_state("有新版 %s（当前 %s）" % (latest, cur),
                           "大小 %.1f MB。点「下载并校验」后才会下载。" % size_mb,
                           dl="normal", fg="#0a6b2d")

    def do_update_download(self) -> None:
        """下载并校验。完成后才允许点「更新」。"""
        data = self._update_data or {}
        if not data.get("hasUpdate") or not data.get("eligible"):
            return
        if self._busy_update or self._cleanup_busy_for_update():
            return
        self._busy_update = True
        self._update_lock_until = "download"
        self.w["update_btn"].configure(state="disabled")
        self.w["update_download"].configure(state="disabled")
        self._sync_cleanup_button()
        self._update_state("下载中…", "正在下载 %s" % (data.get("latestVersion") or ""))
        expected = self.api.expected_value(data)

        def work():
            try:
                out = self.api.update_download(expected)
                self.actions.put(("update_dl_ok", out))
            except UiApiError as exc:
                self.actions.put(("update_dl_err", exc))

        threading.Thread(target=work, name="update-dl", daemon=True).start()

    def _on_update_download(self, action: str, payload) -> None:
        self._busy_update = False
        self._update_lock_until = ""
        self.w["update_btn"].configure(state="normal")
        self._sync_cleanup_button()
        if action == "update_dl_err":
            code = getattr(payload, "code", "UI_ERROR")
            message = getattr(payload, "message", "") or ""
            # 失败恢复检查入口（§1.3）：清空包态，允许重新检查/下载
            self._update_pkg = {}
            self._update_state("下载失败", "下载并校验失败：%s — %s" % (code, message),
                               fg="#b00020")
            logx.log("ui.update", "下载失败", code=code)
            return
        out = payload or {}
        self._update_pkg = out
        self._update_state(
            "已下载并校验（%s）" % (out.get("version") or ""),
            "校验通过，可以点「更新」。安装会重启看门狗。",
            dl="disabled", ins="normal", fg="#0a6b2d")

    def do_update_install(self) -> None:
        """安装：先让用户确认，再调用本机已登记的升级脚本。"""
        pkg = self._update_pkg or {}
        if not pkg.get("path"):
            return
        if self._busy_update or self._cleanup_busy_for_update():
            return
        # 2.1.24 §1.3：下载成功回包必须 verified=true 且三项齐全，才允许进入安装。
        if not pkg.get("verified") or not pkg.get("sha256") or not int(pkg.get("bytes") or 0):
            self._update_state("包状态不完整", "请重新「下载并校验」后再安装。",
                               dl="disabled", ins="disabled", fg="#b00020")
            self._update_pkg = {}
            return
        old = (self._update_data or {}).get("currentVersion") or self.version
        new = pkg.get("version") or "?"
        ok = messagebox.askyesno(
            "确认更新",
            "将把看门狗从 %s 更新到 %s。\n\n安装过程会关闭并重新启动看门狗，"
            "期间界面不可用；数据目录会先做一致性备份。\n\n继续？" % (old, new),
            parent=self.root)
        if not ok:
            # 取消安装：**保留已验包**（用户随时可以再点一次更新，不必重新下载）
            self._update_state("已取消安装", "包已下载并校验，未做任何改动。",
                               dl="disabled", ins="normal", fg="#b06000")
            return
        self._busy_update = True
        self._update_lock_until = "install"
        self.w["update_install"].configure(state="disabled")
        self.w["update_btn"].configure(state="disabled")
        self._sync_cleanup_button()
        self._update_state("安装中…", "正在调用本机升级脚本")
        expected = self.api.expected_value(self._update_data or {})

        def work():
            try:
                out = self.api.update_install(expected)
                self.actions.put(("update_ins_ok", out))
            except UiApiError as exc:
                self.actions.put(("update_ins_err", exc))

        threading.Thread(target=work, name="update-ins", daemon=True).start()

    def _on_update_install(self, action: str, payload) -> None:
        self._busy_update = False
        self._update_lock_until = ""
        self._sync_cleanup_button()
        if action == "update_ins_err":
            code = getattr(payload, "code", "UI_ERROR")
            message = getattr(payload, "message", "") or ""
            # 失败恢复检查入口（§1.3）：包态保留，用户可重查后重试；
            # 若错误明确指向"包没了/不符"，则清空包态并要求重新下载。
            if code in ("UPDATE_MANIFEST_INVALID", "INVALID_REQUEST", "MAINTENANCE_BUSY"):
                self._update_pkg = {}
                self.w["update_btn"].configure(state="normal")
                self._update_state("安装未启动", "%s — %s（请重新检查更新或重新下载）"
                                   % (code, message), fg="#b00020")
            else:
                self._update_state("安装未启动", "%s — %s" % (code, message),
                                   dl="disabled", ins="normal" if self._update_pkg else "disabled",
                                   fg="#b00020")
            logx.log("ui.update", "安装未启动", code=code)
            return
        # 安装已启动 ≠ 升级成功（§1.3）：文案只说"已启动"，最终状态要查 /v2/update/status
        self._update_state("安装已启动",
                           "升级脚本已作为独立进程运行；看门狗会被关闭并重启，请稍候。",
                           fg="#0a6b2d")

    def do_copy_prompt(self, kind: str) -> None:
        """两个按钮的共用实现：从 /v2/prompts/<kind> 取正文再复制，界面不持有正文。"""
        if kind not in PROMPT_KINDS or self._busy_prompt:
            return
        self._busy_prompt = True
        self._prompt_kind = kind
        self._prompt_buttons("disabled")
        self.w["copy_hint"].configure(text="正在读取 %s 提示词…" % PROMPT_ROLE_LABEL[kind], fg="#333")

        def work():
            try:
                data = self.api.prompt(kind) or {}
                self.actions.put(("prompt_ok", (kind, data)))
            except UiApiError as exc:
                self.actions.put(("prompt_err", (kind, exc)))

        threading.Thread(target=work, name="copy-prompt", daemon=True).start()

    def _on_prompt(self, action: str, payload) -> None:
        """队列回调：payload 是 (kind, data|UiApiError)。"""
        kind, payload = payload if isinstance(payload, tuple) and len(payload) == 2 \
            else (self._prompt_kind, payload)
        self._busy_prompt = False
        self._prompt_buttons("normal")
        role = PROMPT_ROLE_LABEL.get(kind, kind)
        if action == "prompt_err":
            code = getattr(payload, "code", "UI_ERROR")
            message = getattr(payload, "message", "") or "未知错误"
            # 失败只报错，剪贴板保持原样（不许把旧文本静默放进去）
            self.w["copy_hint"].configure(
                text="读取 %s 提示词失败：%s — %s" % (role, code, message), fg="#b00020")
            logx.log("ui.copy_prompt", "读取提示词失败", kind=role, code=code)
            return
        content = (payload or {}).get("content") or ""
        if not content.strip():
            self.w["copy_hint"].configure(text="读取提示词失败：正文为空", fg="#b00020")
            logx.log("ui.copy_prompt", "提示词正文为空", kind=role)
            return
        if not self._clipboard_put(content):
            self.w["copy_hint"].configure(
                text="读取 %s 提示词失败：剪贴板不可写" % role, fg="#b00020")
            return
        self.w["copy_hint"].configure(
            text="已复制 %s 提示词（%d 字）" % (role, len(content)), fg="#0a6b2d")
        logx.log("ui.copy_prompt", "已复制提示词", kind=role, chars=len(content),
                 source=(payload or {}).get("source"),
                 sections=len((payload or {}).get("sections") or []))

    # ---------- 一键清理（2.1.5） ----------

    def _fmt_mb(self, n) -> str:
        try:
            return "%.2f MB" % (float(n) / 1048576.0)
        except (TypeError, ValueError):
            return "0 MB"

    def do_cleanup(self) -> None:
        """先 dryRun 取数，弹二次确认，确认后才真删。"""
        if self._busy_cleanup:
            return
        # 2.1.24 §1.3：更新动作进行中不许点清理（界面锁；服务端另有维护门 409）
        if self._update_busy_for_cleanup():
            self.w["cleanup_hint"].configure(
                text="更新操作进行中，请等它结束后再清理", fg="#b06000")
            return
        self._busy_cleanup = True
        # 从「统计」到「确认结束」全程锁住更新入口：统计与真删之间若有更新动作插入，
        # 预览里的"将删除 N 个"就与实际不符，也可能把刚验过的包算进删除列表。
        self._cleanup_lock_until = "preview"
        self.w["cleanup_btn"].configure(state="disabled")
        self._sync_update_buttons()
        self.w["cleanup_hint"].configure(text="正在统计…", fg="#333")

        def work():
            try:
                preview = self.api.cleanup(dry_run=True) or {}
                self.actions.put(("cleanup_preview", preview))
            except UiApiError as exc:
                self.actions.put(("cleanup_err", exc))

        threading.Thread(target=work, name="cleanup-preview", daemon=True).start()

    def _on_cleanup_preview(self, payload) -> None:
        data = payload or {}
        scopes = data.get("scopes") or {}
        total = int(data.get("bytesFreedTotal") or 0)
        parts = []
        for key, label in (("logs", "旧日志"), ("updates", "下载缓存"),
                           ("upgradeBackups", "升级备份")):
            item = scopes.get(key) or {}
            if int(item.get("deleted") or 0) or int(item.get("bytesFreed") or 0):
                parts.append("%s %d 个 / %s" % (label, int(item.get("deleted") or 0),
                                                self._fmt_mb(item.get("bytesFreed") or 0)))
        if not parts:
            self._busy_cleanup = False
            self._cleanup_lock_until = ""
            self.w["cleanup_btn"].configure(state="normal")
            self._sync_update_buttons()
            self.w["cleanup_hint"].configure(text="没有可清理的内容", fg="#555")
            return

        detail = "\n".join("  · " + p for p in parts)
        ask = ("将删除以下内容（数据库与凭据不动）：\n\n%s\n\n合计约 %s。\n\n继续清理？"
               % (detail, self._fmt_mb(total)))
        legacy = data.get("legacyBackupDir") or ""
        if legacy:
            ask = ask.replace("\n\n继续清理？",
                              "\n\n注意：%s 是旧备份目录，本按钮不管它（需手工处理）。\n\n继续清理？"
                              % legacy)
        ok = messagebox.askyesno("确认清理", ask, parent=self.root)
        if not ok:
            self._busy_cleanup = False
            self._cleanup_lock_until = ""
            self.w["cleanup_btn"].configure(state="normal")
            self._sync_update_buttons()
            self.w["cleanup_hint"].configure(text="已取消，未删除任何内容", fg="#b06000")
            return
        self._cleanup_lock_until = "run"
        self.w["cleanup_hint"].configure(text="正在清理…", fg="#333")
        # 2.1.24 §1.3：本次清理会不会动 updates？动过就必须废弃 UI 已验包，
        # 否则安装按钮还会指向一个已被删掉的文件（或与清理前不一致的现场）。
        touched_updates = bool(int((scopes.get("updates") or {}).get("deleted") or 0))

        def work():
            try:
                out = self.api.cleanup(dry_run=False) or {}
                self.actions.put(("cleanup_done", (out, touched_updates)))
            except UiApiError as exc:
                self.actions.put(("cleanup_err", exc))

        threading.Thread(target=work, name="cleanup-run", daemon=True).start()

    def _on_cleanup_done(self, payload) -> None:
        self._busy_cleanup = False
        self._cleanup_lock_until = ""
        self.w["cleanup_btn"].configure(state="normal")
        self._sync_update_buttons()
        if isinstance(payload, tuple) and len(payload) == 2:
            data, touched_updates = payload
        else:
            data, touched_updates = (payload or {}), False
        data = data or {}
        total = int(data.get("bytesFreedTotal") or 0)
        deleted = 0
        skipped = 0
        for item in (data.get("scopes") or {}).values():
            deleted += int(item.get("deleted") or 0)
            skipped += len(item.get("skipped") or [])
        # 以服务器实际返回为准复核一次：真删了 updates 也要废弃已验包
        if int(((data.get("scopes") or {}).get("updates") or {}).get("deleted") or 0):
            touched_updates = True
        msg = "已释放 %s（删除 %d 个文件）" % (self._fmt_mb(total), deleted)
        if skipped:
            msg += "；%d 项跳过" % skipped
        if touched_updates:
            # 已验包可能已被删除：清掉包态并把更新区恢复成"未检查"，提示重新检查
            self._update_pkg = {}
            self._update_data = {}
            self._update_state("未检查", "清理动过下载缓存，请重新检查更新。", fg="#b06000")
            msg += "；下载缓存已清理，请重新检查更新"
        self.w["cleanup_hint"].configure(text=msg, fg="#0a6b2d")
        logx.log("ui.cleanup", "一键清理完成", bytes=total, deleted=deleted, skipped=skipped,
                 updatesTouched=touched_updates)

    def _on_cleanup_err(self, payload) -> None:
        self._busy_cleanup = False
        self._cleanup_lock_until = ""
        self.w["cleanup_btn"].configure(state="normal")
        self._sync_update_buttons()
        code = getattr(payload, "code", "UI_ERROR")
        message = getattr(payload, "message", "") or ""
        self.w["cleanup_hint"].configure(text="清理失败：%s — %s" % (code, message), fg="#b00020")
        logx.log("ui.cleanup", "清理失败", code=code)

    def do_send(self) -> None:
        if self._busy:
            return
        text = self.w["send_text"].get("1.0", "end").strip()
        if not text:
            self.w["send_result"].configure(text="内容为空", fg="#b00020")
            return
        wid = self._ws_label_to_id.get(self.w["ws_combo"].get().strip())
        if not wid:
            self.w["send_result"].configure(text="未选默认工作区时不可发送", fg="#b00020")
            return
        sid = self.w["sid_entry"].get().strip()
        body = {"clientMessageId": "ui-%d" % int(time.time() * 1000), "text": text}
        if sid:
            body["dshSessionId"] = sid
        else:
            body["workspaceId"] = wid
        self._busy = True
        self.w["send_btn"].configure(state="disabled")
        self.w["send_result"].configure(text="发送中…", fg="#333")

        def work():
            try:
                out = self.api.send(body)
                msg = ("已投递 requestId=%s state=%s" % (_short(out.get("requestId"), 8),
                                                        out.get("state")), "#0a6b2f")
                self.root.after(0, lambda: self.w["send_text"].delete("1.0", "end"))
            except UiApiError as e:
                msg = ("投递失败：%s — %s" % (e.code, e.message), "#b00020")
            def done():
                self._busy = False
                self._apply_ws_state()
                self.w["send_result"].configure(text=msg[0], fg=msg[1])
            self.root.after(0, done)

        threading.Thread(target=work, name="ui-send", daemon=True).start()


# 2.0.11 基线 43 键（含 copy_dsh/copy_port/copy_wb/copy_selftest/copy_full 五个复制键）。
# 2.0.12 提示词收敛：删掉 copy_port/copy_wb/copy_selftest/copy_full 四个旧键，
#   五个复制入口收敛为 copy_dsh / copy_workbuddy 两个按钮键（copy_hint、copy_src 保留），
#   所以本版清单是 40 键。
# CLI 自检与 HTTP /v2/selftest 共用这一份。
REQUIRED_WIDGETS = ("_canvas", "title", "conn_label", "conn_entry", "conn_btn", "conn_hint",
                    "status_bar", "status_refresh", "status_extra",
                    "ws_combo", "ws_hint", "sid_entry", "sid_clear",
                    "idle_entry", "cfg_save", "cfg_hint",
                    "hs_count", "hs_inner", "hs_empty",
                    "copy_dsh", "copy_workbuddy", "copy_hint", "copy_src",
                    # 2.1.0 更新区（版本号旁「检查更新」+ 下载/更新/状态）
                    "update_btn", "update_label", "update_download", "update_install",
                    "update_hint",
                    # 2.1.5 数据与清理
                    "cleanup_btn", "cleanup_hint", "data_note",
                    "send_text", "send_btn", "send_result", "foot",
                    "role_sum_thinking", "role_sum_coding", "roles_toggle", "roles_hint",
                    "role_provider_thinking", "role_model_thinking", "role_effort_thinking",
                    "role_provider_coding", "role_model_coding", "role_effort_coding",
                    # 2.1.23 #3：第三角色「测试」
                    "role_sum_testing", "roles_save_default",
                    "role_provider_testing", "role_model_testing", "role_effort_testing",
                    "roles_save", "roles_reload", "roles_default_hint")


def selftest(win: Window, shot_path: str | None = None) -> int:
    """控件注册表断言 + 截图（tkinter 对外部自动化不可见，自己证明界面建成了）。"""
    problems = []
    for key in REQUIRED_WIDGETS:
        if key not in win.w:
            problems.append("缺控件: %s" % key)
            continue
        try:
            win.w[key].winfo_exists()
        except Exception as e:  # noqa: BLE001
            problems.append("控件异常 %s: %s" % (key, e))
    # 2.0.12 提示词收敛：只有两个复制按钮，文案必须精确
    texts = []
    for kind in PROMPT_KINDS:
        key = "copy_" + kind
        widget = win.w.get(key)
        if widget is None:
            problems.append("缺控件: %s" % key)
            continue
        try:
            label = str(widget.cget("text"))
            state = str(widget.cget("state"))
        except Exception as e:  # noqa: BLE001
            problems.append("复制按钮读不到文案/状态 %s: %s" % (key, e))
            continue
        texts.append(label)
        if label != PROMPT_BUTTON_TEXT[kind]:
            problems.append("按钮文案不对 %s: %r（应为 %r）"
                            % (key, label, PROMPT_BUTTON_TEXT[kind]))
        if state not in ("normal", "disabled"):
            problems.append("复制按钮状态异常 %s: %r" % (key, state))
    if sorted(texts) != sorted(PROMPT_BUTTON_TEXT.values()):
        problems.append("复制按钮文字集合不对: %s（应为 %s）"
                        % (texts, sorted(PROMPT_BUTTON_TEXT.values())))
    # 五按钮时代的键必须彻底消失（不留幽灵键）
    for dead in ("copy_port", "copy_selftest", "copy_full"):
        if dead in win.w:
            problems.append("旧按钮键未删除: %s" % dead)
    # 来源标签：两个新文件名都要出现，旧教材名不许出现
    src_text = str(win.w["copy_src"].cget("text")) if "copy_src" in win.w else ""
    for needle in ("文档/提示词-DSH.md", "文档/提示词-WorkBuddy.md"):
        if needle not in src_text:
            problems.append("来源标签缺 %s（现为 %r）" % (needle, src_text))
    if "看门狗2.0-上手提示词.md" in src_text:
        problems.append("来源标签仍指向旧教材")
    if str(win.w["send_btn"].cget("state")) not in ("disabled", "normal"):
        problems.append("发送按钮状态异常")
    # 先验失败路径（清单 11）：prompt 接口 503 时必须显示错误码，且不改写剪贴板
    try:
        clipboard_before = win.root.clipboard_get()
    except Exception:  # noqa: BLE001 剪贴板空是正常情况
        clipboard_before = None
    real_prompt = win.api.prompt

    def _fail_prompt(kind="dsh"):
        raise UiApiError("PROMPT_UNAVAILABLE", "随包提示词缺失或不可读", 503)

    try:
        win.api.prompt = _fail_prompt
        bad = win.copy_prompt_sync("dsh")
        hint = str(win.w["copy_hint"].cget("text"))
        if bad.get("ok"):
            problems.append("接口 503 时复制仍报成功")
        if "PROMPT_UNAVAILABLE" not in hint:
            problems.append("接口 503 时未显示错误码（hint=%r）" % hint)
        if not hint.startswith("读取 DSH 提示词失败："):
            problems.append("接口 503 时提示文案不合约定（hint=%r）" % hint)
        try:
            after = win.root.clipboard_get()
        except Exception:  # noqa: BLE001
            after = None
        if clipboard_before is not None and after != clipboard_before:
            problems.append("接口 503 时剪贴板被改写（不许把旧文本静默放入）")
    except Exception as e:  # noqa: BLE001
        problems.append("失败路径断言抛异常: %s" % e)
    finally:
        win.api.prompt = real_prompt
    # 失败路径验完，再跑正常复制（清单 2/1）：两个按钮都要真取真复制，
    # 结果不含五个占位符、含实际端口。放在最后跑，截图上的提示才是成功态。
    for kind in PROMPT_KINDS:
        role = PROMPT_ROLE_LABEL[kind]
        try:
            out = win.copy_prompt_sync(kind)
        except Exception as e:  # noqa: BLE001
            problems.append("复制 %s 提示词抛异常: %s" % (role, e))
            continue
        if not out.get("ok"):
            # 独立实例未连 DSH 时 dshConnected=false 属正常，但正文必须能取到；
            # 取不到就明确报错，绝不当成复制成功。
            problems.append("复制 %s 提示词失败: %s — %s"
                            % (role, out.get("code"), out.get("message")))
            continue
        try:
            got = win.root.clipboard_get()
        except Exception as e:  # noqa: BLE001
            problems.append("读剪贴板失败（%s）: %s" % (role, e))
            continue
        residual = [k for k in PLACEHOLDER_KEYS if ("{%s}" % k) in got]
        if residual:
            problems.append("%s 提示词占位符未替换: %s" % (role, residual))
        if ("127.0.0.1:%d" % win.port) not in got:
            problems.append("%s 提示词不含实际端口 127.0.0.1:%d（剪贴板 %d 字）"
                            % (role, win.port, len(got)))
        if len(got.strip()) < 500:
            problems.append("%s 提示词正文过短（%d 字）" % (role, len(got)))
    # 线程版按钮路径也要验一遍（清单 1/2 的真实接线）：按钮绑的是 do_copy_prompt，
    # 走线程 → actions 队列 → _drain → _on_prompt。只验同步版等于没验按钮。
    for kind in PROMPT_KINDS:
        role = PROMPT_ROLE_LABEL[kind]
        key = "copy_" + kind
        try:
            win.w[key].invoke()          # 真按按钮，触发 do_copy_prompt(kind)
            deadline = time.time() + 25
            while time.time() < deadline:
                win.root.update()        # 跑 _drain，让队列里的结果落到界面与剪贴板
                if not win._busy_prompt:
                    break
                time.sleep(0.05)
            win.root.update()
        except Exception as e:  # noqa: BLE001
            problems.append("按 %s 按钮抛异常: %s" % (role, e))
            continue
        hint = str(win.w["copy_hint"].cget("text"))
        if ("已复制 %s 提示词" % role) not in hint:
            problems.append("按 %s 按钮后提示不对（%r）" % (role, hint))
            continue
        try:
            got = win.root.clipboard_get()
        except Exception as e:  # noqa: BLE001
            problems.append("按 %s 按钮后读剪贴板失败: %s" % (role, e))
            continue
        residual = [k for k in PLACEHOLDER_KEYS if ("{%s}" % k) in got]
        if residual:
            problems.append("按 %s 按钮复制的内容占位符未替换: %s" % (role, residual))
        if ("127.0.0.1:%d" % win.port) not in got:
            problems.append("按 %s 按钮复制的内容不含实际端口（%d 字）"
                            % (role, len(got)))
        if len(got.strip()) < 500:
            problems.append("按 %s 按钮复制的正文过短（%d 字）" % (role, len(got)))
    if clipboard_before is not None:
        try:
            win.root.clipboard_clear()
            win.root.clipboard_append(clipboard_before)
            win.root.update()
        except Exception:  # noqa: BLE001
            pass
    # 2.1.0 更新区（方案 §4「三个用户动作」）
    # 断言不看文字细节，只压关键状态机：初始两个动作不可点、检查失败绝不能显示"最新"。
    for key in ("update_download", "update_install"):
        if key in win.w:
            if str(win.w[key].cget("state")) not in ("disabled", "normal"):
                problems.append("更新按钮状态异常 %s" % key)
    if "update_download" in win.w and str(win.w["update_download"].cget("state")) != "disabled":
        problems.append("未检查前「下载并校验」不该可点")
    if "update_install" in win.w and str(win.w["update_install"].cget("state")) != "disabled":
        problems.append("未下载前「更新」不该可点")
    # 检查失败：必须显示失败，且不能出现"已是最新"
    real_check = win.api.update_check

    def _fail_check():
        raise UiApiError("UPDATE_CHECK_UNAVAILABLE", "检查更新失败（network）", 503)

    try:
        win.api.update_check = _fail_check
        win.do_update_check()
        deadline = time.time() + 15
        while time.time() < deadline and win._busy_update:
            win.root.update()
            time.sleep(0.05)
        win.root.update()
        label = str(win.w["update_label"].cget("text"))
        hint = str(win.w["update_hint"].cget("text"))
        if "已是最新" in label:
            problems.append("检查失败却显示「已是最新」：%r" % label)
        if "失败" not in label:
            problems.append("检查失败未显示失败：%r" % label)
        if "UPDATE_CHECK_UNAVAILABLE" not in hint:
            problems.append("检查失败未显示错误码：%r" % hint)
        if str(win.w["update_download"].cget("state")) != "disabled":
            problems.append("检查失败后「下载并校验」仍可点")
    except Exception as e:  # noqa: BLE001
        problems.append("更新失败路径断言抛异常: %s" % e)
    finally:
        win.api.update_check = real_check
        win._busy_update = False
        try:
            win._update_state("未检查", "")
        except Exception:  # noqa: BLE001
            pass
    # 2.1.5 一键清理按钮（D 项：自检必须断言它存在且可用）
    cb = win.w.get("cleanup_btn")
    if cb is None:
        problems.append("缺控件: cleanup_btn")
    else:
        try:
            if str(cb.cget("text")) != "清理":
                problems.append("清理按钮文案不对：%r（应为 '清理'）" % str(cb.cget("text")))
            if str(cb.cget("state")) not in ("normal", "disabled"):
                problems.append("清理按钮状态异常：%r" % str(cb.cget("state")))
        except Exception as e:  # noqa: BLE001
            problems.append("清理按钮读不到文案/状态: %s" % e)
    # dryRun 预览必须只统计不删（用替身替换 api.cleanup，避免动真数据）
    real_cleanup = win.api.cleanup
    calls = []

    def _fake_cleanup(dry_run=False, scopes=None, log_retention_days=7):
        calls.append(bool(dry_run))
        if dry_run:
            return {"scopes": {"logs": {"deleted": 0, "bytesFreed": 0, "skipped": []},
                               "updates": {"deleted": 0, "bytesFreed": 0, "skipped": []},
                               "upgradeBackups": {"deleted": 0, "bytesFreed": 0, "skipped": []}},
                    "bytesFreedTotal": 0, "dryRun": True}
        raise UiApiError("INTERNAL_ERROR", "替身不执行真删")

    try:
        win.api.cleanup = _fake_cleanup
        win.do_cleanup()
        deadline = time.time() + 15
        while time.time() < deadline and win._busy_cleanup:
            win.root.update()
            time.sleep(0.05)
        win.root.update()
        if not calls:
            problems.append("清理按钮没有触发 dryRun 预览请求")
        elif not calls[0]:
            problems.append("清理按钮第一次请求不是 dryRun=true（可能直接删了）")
        hint = str(win.w["cleanup_hint"].cget("text"))
        if "清理失败" in hint or "INTERNAL_ERROR" in hint:
            problems.append("无内容可清理时误报失败：%r" % hint)
        if str(win.w["cleanup_btn"].cget("state")) != "normal":
            problems.append("清理结束后按钮未恢复可点")
    except Exception as e:  # noqa: BLE001
        problems.append("清理预览断言抛异常: %s" % e)
    finally:
        win.api.cleanup = real_cleanup
        win._busy_cleanup = False
        try:
            win.w["cleanup_btn"].configure(state="normal")
        except Exception:  # noqa: BLE001
            pass
    # 2.1.24 §1.3：更新/清理互斥（界面锁）——锁上后另一入口必须立刻不可点，
    # 解锁后必须恢复。这里只动内存标志与控件状态，不发任何请求。
    try:
        win._cleanup_lock_until = "preview"
        win._sync_update_buttons()
        if str(win.w["update_btn"].cget("state")) != "disabled":
            problems.append("清理统计中「检查更新」仍可点（界面锁失效）")
        if str(win.w["cleanup_btn"].cget("state")) not in ("normal", "disabled"):
            problems.append("清理锁状态下按钮状态异常")
        win._cleanup_lock_until = ""
        win._sync_update_buttons()
        if str(win.w["update_btn"].cget("state")) != "normal":
            problems.append("清理结束「检查更新」未恢复可点")
        win._update_lock_until = "download"
        win._sync_cleanup_button()
        if str(win.w["cleanup_btn"].cget("state")) != "disabled":
            problems.append("更新动作中「清理」仍可点（界面锁失效）")
        win._update_lock_until = ""
        win._sync_cleanup_button()
        if str(win.w["cleanup_btn"].cget("state")) != "normal":
            problems.append("更新结束「清理」未恢复可点")
    except Exception as e:  # noqa: BLE001
        problems.append("更新/清理互斥断言抛异常: %s" % e)
    finally:
        win._cleanup_lock_until = ""
        win._update_lock_until = ""
    # 2.1.24 §4：握手渲染（纯函数口径 + 真控件）
    try:
        sample = [{"shortName": "testing20261217132900", "dshSessionId": "session-aaaa1111",
                   "wbSessionId": "wb-aaaaaaaaaa", "instanceId": "inst-selftest",
                   "leaseId": "lease-selftest", "generation": 1,
                   "workspaceId": "ws-selftest",
                   "createdAt": int(time.time() * 1000) - 60000, "remainingMs": 540000}]
        line = handshake_line(sample[0], int(time.time() * 1000))
        if line["left"] != "testing20261217132900":
            problems.append("握手行未整串显示角色时间标题：%r" % line["left"])
        if "shortName=" not in line["tooltip"]:
            problems.append("握手 tooltip 缺 shortName")
        win._render_handshakes(sample)
        win.root.update()
        if not win._hs_rows:
            problems.append("握手列表未渲染出任何行")
    except Exception as e:  # noqa: BLE001
        problems.append("握手渲染断言抛异常: %s" % e)
    finally:
        try:
            win._render_handshakes([])
        except Exception:  # noqa: BLE001
            pass
    if not win.w["conn_label"].cget("text"):
        problems.append("连接状态文字为空")
    # 截图前把窗口摆到前面并等它真画完（不然 ImageGrab 抓到的是白块）
    try:
        win.root.deiconify()
        win.root.lift()
        win.root.attributes("-topmost", True)
    except Exception:  # noqa: BLE001
        pass
    win.root.update_idletasks()
    win.root.update()
    if shot_path:
        time.sleep(0.9)
        win.root.update()
    width = win.root.winfo_width()
    height = win.root.winfo_height()
    if not win.root.winfo_viewable():
        problems.append("窗口不可见（viewable=False）")
    if width < 500:
        problems.append("窗口宽度异常: %d" % width)
    if shot_path:
        try:
            from PIL import ImageGrab
            # 屏幕有缩放（125%/150%）时 Tk 报逻辑像素、ImageGrab 抓物理像素，必须换算，否则截图右侧被裁
            scale = _screen_scale(win.root)
            x, y = win.root.winfo_rootx(), win.root.winfo_rooty()
            box = (int(x * scale), int(y * scale), int((x + width) * scale), int((y + height) * scale))
            ImageGrab.grab(bbox=box).save(shot_path)
        except Exception as e:  # noqa: BLE001
            problems.append("截图失败: %s" % e)
        try:
            win.root.attributes("-topmost", False)
        except Exception:  # noqa: BLE001
            pass
    if problems:
        print("SELFTEST FAIL")
        for p in problems:
            print(" -", p)
        return 1
    print("SELFTEST PASS 控件=%d 窗口=%dx%d 截图=%s" % (len(win.w), width, height, shot_path or "无"))
    return 0
