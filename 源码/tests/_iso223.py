# -*- coding: utf-8 -*-
"""阶段 E · E1：隔离环境自检（先隔离再改造）。

用途：阶段 E 的每个 V 测试/隔离实例启动**前**先调用本模块的断言函数，确保：
  - 端口在 188xx（不是 7790，也不是别的现网端口）；
  - 数据目录在本次临时目录（或显式指定的隔离目录）之内；
  - DB 路径不在 `看门狗2.0\\数据\\`；
  - 假上游与真 DSH 分开标注（本模块只负责记录来源，不连接）；
  - 测试显式传 instanceId。

单独运行本脚本 = 自检（对当前环境做一次体检并给出可用端口/目录建议）。
"""
from __future__ import annotations

import os
import socket
import sys

PROJ = r"D:\AI\ToolSpace\015-DSH看门狗"
ROOT2 = os.path.join(PROJ, "看门狗2.0")
SRC = os.path.join(ROOT2, "源码")
B = os.path.join(ROOT2, "临时", "本次2.1.23-20261217")
PROD_DATA = os.path.join(PROJ, "数据")
PROD_DB = os.path.join(PROD_DATA, "watchdog.db")
PROD_PORT = 7790

ISO_PORT_MIN = 18800
ISO_PORT_MAX = 18899

UPSTREAM_FAKE = "fake"
UPSTREAM_REAL = "real"


class IsolationError(AssertionError):
    """隔离断言失败（隔离条件不满足时**必须**抛，不能静默放过）。"""


def in_iso_port_range(port: int) -> bool:
    return ISO_PORT_MIN <= int(port) <= ISO_PORT_MAX


def _norm(p: str) -> str:
    return os.path.normcase(os.path.abspath(p)).rstrip("\\/")


def is_under(path: str, parent: str) -> bool:
    p, q = _norm(path), _norm(parent)
    return p == q or p.startswith(q + os.sep)


def assert_port(port: int, where: str = "") -> None:
    """端口必须是 188xx，且绝不能是现网 7790。"""
    if int(port) == PROD_PORT:
        raise IsolationError("%s：端口 %d 是现网端口，禁止使用" % (where, port))
    if not in_iso_port_range(port):
        raise IsolationError("%s：端口 %d 不在隔离区间 %d-%d"
                             % (where, port, ISO_PORT_MIN, ISO_PORT_MAX))


def assert_data_dir(data_dir: str, where: str = "") -> None:
    """数据目录必须在本次临时目录 B 之内，且不能是现网数据目录或其父。"""
    if not data_dir:
        raise IsolationError("%s：未指定数据目录" % where)
    if is_under(data_dir, PROD_DATA) or _norm(data_dir) == _norm(PROD_DATA):
        raise IsolationError("%s：数据目录 %s 落在现网 数据\\ 下" % (where, data_dir))
    if not is_under(data_dir, B):
        raise IsolationError("%s：数据目录 %s 不在本次临时目录 %s 之内"
                             % (where, data_dir, B))


def assert_db_path(db_path: str, where: str = "") -> None:
    """DB 路径不能是现网库，也不能在 数据\\ 下。"""
    if _norm(db_path) == _norm(PROD_DB):
        raise IsolationError("%s：DB 是现网库 %s" % (where, db_path))
    if is_under(db_path, PROD_DATA):
        raise IsolationError("%s：DB %s 落在现网 数据\\ 下" % (where, db_path))


def assert_instance_id(instance_id, where: str = "") -> None:
    """测试必须显式传 instanceId（不允许靠默认实例兜底）。"""
    if not instance_id or not isinstance(instance_id, str):
        raise IsolationError("%s：必须显式传 instanceId" % where)


def assert_upstream_tag(tag: str, where: str = "") -> None:
    if tag not in (UPSTREAM_FAKE, UPSTREAM_REAL):
        raise IsolationError("%s：上游标注必须是 %r 或 %r，实际 %r"
                             % (where, UPSTREAM_FAKE, UPSTREAM_REAL, tag))


def check_all(port: int, data_dir: str, db_path: str = "", instance_id: str = "",
              upstream: str = "", where: str = "") -> dict:
    """一次性做全套断言，返回自检结果 dict（供证据引用）。"""
    assert_port(port, where)
    assert_data_dir(data_dir, where)
    if db_path:
        assert_db_path(db_path, where)
    if instance_id:
        assert_instance_id(instance_id, where)
    if upstream:
        assert_upstream_tag(upstream, where)
    return {
        "where": where, "port": int(port), "portInRange": in_iso_port_range(port),
        "notProdPort": int(port) != PROD_PORT,
        "dataDir": data_dir, "dataDirUnderB": is_under(data_dir, B),
        "dbPath": db_path or "", "dbNotProd": _norm(db_path) != _norm(PROD_DB) if db_path else True,
        "instanceId": instance_id, "upstream": upstream or "",
        "PASS": True,
    }


def port_free(port: int) -> bool:
    s = socket.socket()
    s.settimeout(0.3)
    try:
        return s.connect_ex(("127.0.0.1", int(port))) != 0
    finally:
        s.close()


def pick_ports(count: int, start: int = 18860) -> list:
    """从 start 起找 count 个空闲的 188xx 端口。"""
    out = []
    p = start
    while len(out) < count and p <= ISO_PORT_MAX:
        if in_iso_port_range(p) and port_free(p):
            out.append(p)
        p += 1
    if len(out) < count:
        raise IsolationError("可用隔离端口不足：需要 %d，只找到 %d" % (count, len(out)))
    return out


def main() -> int:
    print("# 阶段 E · E1 隔离环境自检")
    print("项目根：%s" % PROJ)
    print("本次临时目录 B：%s" % B)
    fails = []

    def ck(name, ok, extra=""):
        print(("  PASS " if ok else "  FAIL ") + name + (("  " + str(extra)) if extra else ""))
        if not ok:
            fails.append(name)

    ck("E1-1 本次临时目录 B 存在", os.path.isdir(B), B)
    ck("E1-2 源码目录存在", os.path.isdir(SRC), SRC)
    ck("E1-3 现网 7790 不在隔离区间（7790 < 18800）", not in_iso_port_range(PROD_PORT), PROD_PORT)
    ck("E1-4 现网 DB 路径可算出", bool(PROD_DB), PROD_DB)

    # 端口断言：7790 必须被拒
    try:
        assert_port(PROD_PORT, "自检")
        ck("E1-5 用 7790 应被拒", False, "没抛异常")
    except IsolationError as exc:
        ck("E1-5 用 7790 应被拒", True, str(exc))

    # 端口断言：188xx 通过
    try:
        assert_port(18870, "自检")
        ck("E1-6 用 18870 应通过", True, "")
    except IsolationError as exc:
        ck("E1-6 用 18870 应通过", False, str(exc))

    # 数据目录断言：现网目录必须被拒
    try:
        assert_data_dir(PROD_DATA, "自检")
        ck("E1-7 用 数据\\ 应被拒", False, "没抛异常")
    except IsolationError as exc:
        ck("E1-7 用 数据\\ 应被拒", True, str(exc))

    # 数据目录断言：B 下应通过
    probe_dir = os.path.join(B, "e1-iso-probe")
    try:
        assert_data_dir(probe_dir, "自检")
        ck("E1-8 用 B 下目录应通过", True, "")
    except IsolationError as exc:
        ck("E1-8 用 B 下目录应通过", False, str(exc))

    # DB 路径断言
    try:
        assert_db_path(PROD_DB, "自检")
        ck("E1-9 用现网 DB 应被拒", False, "没抛异常")
    except IsolationError as exc:
        ck("E1-9 用现网 DB 应被拒", True, str(exc))

    # instanceId 必须显式
    try:
        assert_instance_id(None, "自检")
        ck("E1-10 空 instanceId 应被拒", False, "没抛异常")
    except IsolationError as exc:
        ck("E1-10 空 instanceId 应被拒", True, str(exc))

    # 上游标注必须分开
    try:
        assert_upstream_tag("unknown", "自检")
        ck("E1-11 未标注的上游来源应被拒", False, "没抛异常")
    except IsolationError as exc:
        ck("E1-11 未标注的上游来源应被拒", True, str(exc))

    # 整体自检（假上游）
    try:
        r = check_all(18870, probe_dir, os.path.join(probe_dir, "watchdog.db"),
                      "inst-probe", UPSTREAM_FAKE, "自检")
        ck("E1-12 完整自检（假上游）通过", r.get("PASS") is True, r)
    except IsolationError as exc:
        ck("E1-12 完整自检（假上游）通过", False, str(exc))

    # 可用端口
    try:
        ports = pick_ports(6, 18860)
        ck("E1-13 能分配 6 个空闲隔离端口", len(ports) == 6, ports)
    except IsolationError as exc:
        ck("E1-13 能分配 6 个空闲隔离端口", False, str(exc))
        ports = []

    # 现网只读探测（不写）
    prod_up = not port_free(PROD_PORT)
    print("  现网 7790 监听中：%s（本阶段只读，不连接不改动）" % prod_up)
    ck("E1-14 现网库存在且只读可见", os.path.isfile(PROD_DB), PROD_DB)

    print("\n===== 结果 =====")
    print("合计：%d/%d 通过" % (14 - len(fails), 14))
    for f in fails:
        print("FAIL " + f)
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
