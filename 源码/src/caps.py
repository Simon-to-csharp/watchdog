# -*- coding: utf-8 -*-
# 管什么：本版能力位清单（写死在代码里，供 /v2/meta 与 /openapi.json 复用）。
# 不管什么：不做探测、不读库、不判断运行时是否真的可用。
"""能力位。键即契约字段名，值表示本版是否具备；只列本版已实现的能力。"""

from __future__ import annotations

CAPABILITIES = {
    "linkPortFallback": True,    # 链接端口连不上时枚举 DSH 监听端口同 token 兜底
    "meta": True,                # GET /v2/meta
    "statusVersion": True,       # GET /status 带 version/bootId
    "accessAudit": True,         # 每个 HTTP 调用一行 http.access
    "logHeader": True,           # 日志文件首行 log.header
    "dailyLogCleanup": True,     # 启动与跨日清理 14 天前日志
    "readLogs": True,            # GET /v2/logs
    "requestHistory": True,      # GET /v2/requests
    "inboxPeek": True,           # GET /v2/inbox/peek
    "selftest": True,            # POST /v2/selftest
    "openapi": True,             # GET /openapi.json
    "sessionCancel": True,       # POST /v2/session/cancel
    "sessionRename": True,       # PATCH /v2/session/title
    "shutdown": True,            # POST /v2/admin/lifecycle action=shutdown
    "restart": True,             # POST /v2/admin/lifecycle action=restart
    "models": True,              # GET /v2/models（模型目录投影）
    "roles": True,               # config.roles（角色绑定读写）
    "sessionCreate": True,       # POST /v2/sessions（按角色/选型建会话）
    # 2.0.10 新增
    "health": True,              # GET /health（裸 JSON 探活，200）
    "target": True,              # GET /v2/target（按标题一次解析）
    "adminVersion": True,        # GET /v2/admin/version
    "adminBackup": True,         # POST /v2/admin/backup
    "requestWait": True,         # GET /v2/requests/{id}/wait（长轮询）
    "defaultRestore": True,      # 建会话后恢复 DSH 默认模型
    "traceId": True,             # 信封顶层 traceId
    "docsUrl": True,             # /status.data.docsUrl 与 410 details.docs
    # 2.1.5 新增
    "maintenanceCleanup": True,  # POST /v2/maintenance/cleanup（一键清理）
    # 2.1.8 新增
    "cleanupOldVersions": True,  # cleanup 的 scopes 支持 oldVersions（旧版本目录）
    # 2.1.22 恢复链
    "notificationsPending": True,  # GET /v2/notifications/pending + POST .../ack
    # 2.1.23 #3：第三角色 testing（与 thinking/coding 平级；缺键时按有效映射给默认，不落库）
    "testingRole": True,
}

# 多实例尚未实现（2.0.7 单实例），显式写 False，避免调用方误判
MULTI_INSTANCE = False


def public() -> dict:
    """返回给契约用的一份拷贝，防止调用方改到模块常量。"""
    return dict(CAPABILITIES)