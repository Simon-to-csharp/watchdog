# -*- coding: utf-8 -*-
# 管什么：v2.0 启动入口 —— 后台起本机 /v2 API、建 Tk 主窗口、解析 --port/--data-dir/--selftest/--no-tray
# 不管什么：界面细节（src/ui_app.py）、协议实现（src/handlers.py）、托盘绘制（src/ui_tray.py）
"""DSH 看门狗 v2.0 入口。窗口程序（PyInstaller windowed），无黑框。"""

from __future__ import annotations

import argparse
import os
import sys
import threading
import traceback

BASE = (os.path.dirname(os.path.abspath(sys.executable)) if getattr(sys, "frozen", False)
        else os.path.dirname(os.path.abspath(__file__)))
# 只用本版自己的 libs：源码模式 = 源码\libs，冻结模式 = PyInstaller 解到 _internal（由引导器塞进 sys.path）。
# 不再回退到 ..\libs —— 那会把 1.0/2.0 的依赖串起来（都是 insert(0)，最后一条优先级最高）。
for _p in (BASE, os.path.join(BASE, "libs")):
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

import tkinter as tk  # noqa: E402

from src import paths  # noqa: E402
from src import server  # noqa: E402
from src.version import VERSION as APP_VERSION  # noqa: E402
from src import ui_app  # noqa: E402
from src import logx  # noqa: E402
from src import selftest as selftestx  # noqa: E402


def parse_args(argv=None):
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("--port", "-p", type=int, default=None, help="首选端口（默认 7789，占用则顺延）")
    ap.add_argument("--data-dir", default=None, help="数据目录（默认 %LOCALAPPDATA%\\DSHWatchdog 或便携 data\\；显示名 DSH看门狗）")
    ap.add_argument("--no-tray", action="store_true", help="不建托盘（关窗只最小化）")
    ap.add_argument("--selftest", action="store_true", help="建窗→断言控件→截图→退出（给自动化用）")
    ap.add_argument("--shot", default=None, help="自检截图输出路径")
    return ap.parse_args(list(sys.argv[1:] if argv is None else argv))


def main(argv=None) -> int:
    args = parse_args(argv)
    if args.data_dir:
        os.environ["DSH_WATCHDOG_DATA"] = os.path.abspath(args.data_dir)
    elif args.selftest:
        # 自检只验界面与接口骨架，绝不能写现网数据目录（会覆盖 runtime.json，误导后续工具）
        import tempfile
        _tmp = tempfile.mkdtemp(prefix="dsh-selftest-")
        os.environ["DSH_WATCHDOG_DATA"] = _tmp
        print("自检模式：使用临时数据目录 %s（不触碰现网数据）" % _tmp)
    try:
        paths.ensure_data_dirs()
    except Exception as exc:  # noqa: BLE001 - 目录建不出来要明确报错，不能静默
        print("数据目录创建失败: %s" % exc, file=sys.stderr)
        return 2

    srv = server.start(args.port, version=APP_VERSION)
    threading.Thread(target=srv.serve_forever, name="http", daemon=True).start()
    logx.log("app.start", "看门狗已启动（app.start）", version=APP_VERSION, port=srv.port,
             bindHost="127.0.0.1", db=srv.db_path, selftest=args.selftest)

    root = tk.Tk()
    win = ui_app.Window(root, srv.port, BASE, tray_enabled=not args.no_tray,
                        version=APP_VERSION)
    # 把界面的控件采样接给 /v2/selftest 的 ui 检查项：CLI 自检与 HTTP 自检共用一份 41 键清单
    selftestx.set_ui_sampler(win.ui_sample)
    result = {"rc": 0}

    def _poll_exit():
        if srv.exit_requested():
            win.quit_app()
            return
        root.after(1000, _poll_exit)

    root.after(1000, _poll_exit)

    if args.selftest:
        shot = args.shot or os.path.join(paths.data_dir(), "ui-selftest.png")

        def _run_selftest():
            try:
                rc = ui_app.selftest(win, shot)
            except Exception:  # noqa: BLE001
                traceback.print_exc()
                rc = 3
            result["rc"] = rc
            logx.log("app.selftest", "界面自检结束", rc=rc, shot=shot)
            win.quit_app()

        # 先让轮询跑一轮（2s），再看控件，截图里就有真实状态
        root.after(2600, _run_selftest)

    try:
        root.mainloop()
    except KeyboardInterrupt:
        pass
    finally:
        getattr(srv, "_stop_event", threading.Event()).set()
        try:
            srv.shutdown()
            srv.server_close()
        except Exception:  # noqa: BLE001
            pass
        logx.log("app.exit", "看门狗 v2.0 退出", rc=result["rc"])
        if srv.exit_requested() and srv.exit_restart():
            from src import boot
            ok = boot.restart_self()
            logx.log("process.restart", ok=bool(ok))
    return result["rc"]


if __name__ == "__main__":
    raise SystemExit(main())
