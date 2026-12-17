# -*- coding: utf-8 -*-
# 管什么：路由注册表（方法、路径模板、处理器名、鉴权档位、参数与响应声明），以及按段匹配。
# 不管什么：不实现业务逻辑、不发请求、不写库；只提供声明式元数据给 handlers 与 contract 共用。
"""路由声明表。构建期 contract.py 用它生成 openapi.json，运行期 handlers 用它分发。

2.0.9 起每条路由额外声明：
  data  —— 成功响应的 data 组件名（contract.SCHEMAS 里的键），契约据此给真实结构；
  q     —— 允许出现的查询参数（未声明的查询参数一律 400 UNKNOWN_PARAMETER）；
  body  —— 允许出现的请求体字段（未声明的一律 400 UNKNOWN_PARAMETER）。
声明即白名单，所以这里必须把实现真正读取的字段写全，漏写会误拒旧客户端。
"""

from __future__ import annotations

PROTOCOL_VERSION = "2"
PRODUCT = "DSHWatchdog"
CONTRACT_URL = "/openapi.json"

# auth 档位：none=免头；session=需非空 X-Wb-Session-Id；owner=会话头 + X-Watchdog-Owner
AUTH_MODES = ("none", "session", "owner")

ROUTE_SPECS = [
    # ---------------- 既有接口（回归不改语义） ----------------
    dict(m="GET", t="/v2/state", h="h_state", auth="none", cap="state", data="StateData",
         sum="看门狗自身状态与握手汇总",
         q=[["wbSessionId", "string", "按会话过滤握手"]],
         resp=["protocolVersion", "relay", "dsh", "inbox", "config"]),
    dict(m="GET", t="/v2/config", h="h_config_get", auth="none", cap="config", data="ConfigData",
         sum="读默认配置与角色绑定（带 revision）",
         q=[["instanceId", "string", "实例（读取时不使用，仅为兼容保留）"]],
         resp=["revision", "defaultInstanceId", "defaultWorkspaceId",
               "defaultSessionId", "idleTimeoutMinutes", "roles"]),
    dict(m="PATCH", t="/v2/config", h="h_config_patch", auth="none", cap="config", data="ConfigData",
         sum="乐观锁更新配置（扁平字段 + roles，只 +1 revision）",
         q=[["instanceId", "string", "校验角色选型时用的实例"]],
         body=[["revision", "integer", "读到的 revision（必填，乐观锁）"],
               ["defaultInstanceId", "string", "默认实例"],
               ["defaultWorkspaceId", "string", "默认工作区"],
               ["defaultSessionId", "string", "默认会话"],
               ["idleTimeoutMinutes", "integer", "空闲超时 1..1440"],
               ["roles", "object", "{thinking|coding|testing: Selection|null} 按键更新；缺键保留，null 清空，roles:null 清全部"],
               ["resetRouteFor", "array", "重置路由的 wbSessionId"]],
         resp=["revision", "defaultInstanceId", "defaultWorkspaceId",
               "defaultSessionId", "idleTimeoutMinutes", "roles"]),
    dict(m="GET", t="/v2/workspaces", h="h_workspaces", auth="none", cap="workspaces",
         data="ListData", sum="列 DSH 工作区",
         q=[["instanceId", "string", "实例"]], resp=["instanceId", "items"]),
    dict(m="GET", t="/v2/sessions", h="h_sessions", auth="none", cap="sessions",
         data="ListData", sum="列 DSH 会话",
         q=[["instanceId", "string", "实例"], ["workspaceId", "string", "工作区 ID"]],
         resp=["instanceId", "items"]),
    dict(m="GET", t="/v2/handshakes", h="h_handshakes", auth="none", cap="handshake",
         data="ListData", sum="列活跃握手",
         q=[["wbSessionId", "string", "按会话过滤"]], resp=["items", "observedAt"]),
    dict(m="POST", t="/v2/handshakes/{leaseId}/release", h="h_handshake_release",
         auth="none", cap="handshake", data="LeaseData", sum="松手（释放租约）",
         body=[["generation", "integer", "租约代次"]],
         resp=["leaseId", "generation", "state"]),
    dict(m="PATCH", t="/v2/handshakes/{leaseId}", h="h_handshake_patch", auth="none",
         cap="handshake", data="LeaseData", sum="改握手松手超时",
         body=[["generation", "integer", "租约代次"],
               ["idleTimeoutMinutes", "integer", "1–1440 分钟"]],
         resp=["leaseId", "generation", "idleTimeoutMinutes"]),
    dict(m="POST", t="/v2/send", h="h_send", auth="session", cap="send", data="SendData",
         sum="向 DSH 会话投递输入（幂等）",
         body=[["clientMessageId", "string", "幂等键"],
               ["text", "string", "正文"],
               ["instanceId", "string", "实例（可选）"],
               ["dshSessionId", "string", "DSH 会话（可选）"],
               ["workspaceId", "string", "工作区（可选，缺会话时用于建会话）"],
               ["replyTo", "string", "回复某条消息（可选）"],
               ["newSession", "object", "从握手派生新会话（可选）"],
               ["target", "object", "目标解析方式（可选）"],
               # 2.0.9 回归修复：首发送门禁（service._first_send_gate）要求这两个字段，
               # 入口白名单必须先放行，否则新会话的首发送永远 400 INVALID_REQUEST，建会话等于死路。
               ["leaseId", "string", "建会话返回的租约（首发送必填）"],
               ["generation", "integer", "建会话返回的代次（首发送必填）"]],
         # 2.1.7 / WD-008 WD-009：实现里这两个字段本来就必填（service 校验 id 非空、
         # text 非空），但 schema 从没声明过 required，生成客户端会允许构造缺字段请求。
         # 这里只补 schema，不改 handler 行为；send 只有一个合法载荷形式，故不带 oneOfExclusive。
         oneOf=[["clientMessageId", "text"]],
         resp=["request", "replayed", "lease", "outcome"]),
    dict(m="GET", t="/v2/requests/{requestId}", h="h_request", auth="session", cap="request",
         data="RequestData", sum="查单条投递及其证据",
         resp=["request", "evidence", "coverage"]),
    dict(m="POST", t="/v2/inbox/messages", h="h_inbox_post", auth="none", cap="inbox",
         data="InboxPostData", sum="投留言进收件箱",
         body=[["senderKey", "string", "发送方键（只作标记）"],
               ["clientMessageId", "string", "幂等键"], ["text", "string", "正文"],
               ["recipientWbSessionId", "string", "收件会话；省略=未指定"],
               ["sourceInstanceId", "string", "来源实例"],
               ["sourceDshSessionId", "string", "来源会话"],
               ["instanceId", "string", "来源实例（旧字段，等价 sourceInstanceId）"],
               ["dshSessionId", "string", "来源会话（旧字段，等价 sourceDshSessionId）"],
               ["leaseId", "string", "关联租约"], ["relatedRequestId", "string", "关联投递"]],
         resp=["messageId", "receivedAt", "recipientWbSessionId", "duplicate"]),
    # 2.1.0 / N-001：领取与回执都按 X-Wb-Session-Id 认人，缺头 401。
    # ttlMs 从未进实现，wbSessionId 是"缺头时自称身份"的口子，两者一并移出契约。
    dict(m="POST", t="/v2/inbox/claim", h="h_inbox_claim", auth="session", cap="inbox",
         data="ClaimData", sum="领取留言（按会话头归属，占位并起 TTL）",
         body=[["limit", "integer", "1–100"], ["includeUnassigned", "boolean", "含未分配"]],
         resp=["items", "owner"]),
    dict(m="POST", t="/v2/inbox/ack", h="h_inbox_ack", auth="session", cap="inbox",
         data="AckData", sum="回执留言（须为领取者本人）",
         body=[["messageId", "string", "留言 ID"], ["claimToken", "string", "占位令牌"]],
         resp=["messageId", "ackedAt"]),
    dict(m="GET", t="/v2/session/state", h="h_session_state", auth="none", cap="session",
         data="SessionData", sum="读 DSH 会话即时状态", qreq=["dshSessionId"],
         q=[["instanceId", "string", "实例"], ["dshSessionId", "string", "会话（必填）"]],
         resp=["state", "lastTurnEnd", "eventCoverage"]),
    dict(m="GET", t="/v2/session/events", h="h_session_events", auth="none", cap="session",
         data="EventListData", sum="读 DSH 会话事件页（默认最近 50 条 / 64KB；传 maxBytes=0 取全量）",
         qreq=["dshSessionId"],
         q=[["dshSessionId", "string", "会话（必填）"],
            ["instanceId", "string", "实例"],
            ["maxMessages", "integer", "兼容保留：上游每页 message 数"],
            ["maxRecords", "integer", "记录数上限，默认 50，最大 500"],
            ["maxBytes", "integer", "字节上限，默认 65536；传 0 = 不限（拿全量）；其余 1024–1048576"],
            ["sinceSeq", "integer", "只取 seq>sinceSeq"],
            ["beforeSeq", "integer", "只取 seq<beforeSeq"],
            ["throughSeq", "integer", "只取 seq<=throughSeq"],
            ["afterSeq", "integer", "已废弃，等价 sinceSeq（响应带 deprecatedParameters）"],
            ["types", "string", "逗号分隔的事件类型白名单"],
            ["fields", "string", "seq,type,time,data 的逗号子集，默认全部（只对 shape=events 生效）"],
            ["shape", "string", "records|events|both，默认 records"],
            ["excludeSystemInjection", "boolean", "1/true 时过滤 system-injection"]],
         resp=["shape", "events", "records", "count", "recordCount", "hasMore",
               "nextSinceSeq", "truncatedBy", "coverage", "deprecatedParameters"],
         # 2.1.20：补 413 契约（EVENT_TOO_LARGE，events.py 单条事件超 maxBytes 时抛出）。
         errors=[(413, "EVENT_TOO_LARGE",
                  "单条事件超过 maxBytes，无法返回完整记录",
                  {"seq": 265, "maxBytes": 1024,
                   "nextAction": "raise_maxBytes_or_narrow_fields"})]),
    # 2.1.17：只读会话用量观测。默认只读库内摘要（不触发上游拉取）；observe=1 时先增量观测再返回。
    dict(m="GET", t="/v2/sessions/usage", h="h_session_usage", auth="session", cap="sessionUsage",
         data="SessionUsageData", sum="读会话用量观测摘要（事件/字节/轮次/覆盖/提醒阶段，只读）",
         q=[["dshSessionId", "string", "会话；省略=全部已观测会话"],
            ["instanceId", "string", "实例"],
            ["observe", "boolean", "1/true 时先做一次上游增量观测再返回（默认只读库）"]],
         resp=["observedAt", "items", "usage"]),
    dict(m="POST", t="/v2/connection", h="h_connection", auth="none", cap="connection",
         data="ConnectionData", sum="用浏览器访问链接建立 DSH 连接",
         body=[["browserAccessUrl", "string", "带 token 的链接"]],
         resp=["instanceId", "endpoint", "verifiedAt", "capabilities"]),
    dict(m="GET", t="/status", h="h_status", auth="none", cap="status", data="StatusData",
         sum="简明状态（协议/版本/bootId/连接/库）",
         resp=["protocolVersion", "version", "bootId", "port", "instanceId",
               "hasCredential", "dsh", "db"]),

    # ---------------- 2.0.7 新增 ----------------
    dict(m="GET", t="/v2/meta", h="h_meta", auth="session", cap="meta", data="MetaData",
         sum="产品/构建/运行元信息与能力位",
         resp=["product", "version", "protocolVersion", "buildTimeUtc", "buildId",
               "bootId", "startedAt", "bindHost", "port", "dataDir", "logDir",
               "todayLogPath", "dbSchemaVersion", "dsh", "lastSelftest",
               "instancesMode", "capabilities", "contractUrl"]),
    dict(m="GET", t="/v2/logs", h="h_logs", auth="session", cap="readLogs", data="LogsData",
         sum="读结构化日志（最新优先、白名单字段）",
         q=[["tail", "integer", "1–500"], ["event", "string", "事件名过滤"],
            ["level", "string", "INFO/WARN/ERROR 起"], ["since", "integer", "含边界的毫秒时间"],
            ["cursor", "string", "上一次的 nextCursor"]],
         resp=["items", "nextCursor", "truncated", "coverage"]),
    dict(m="POST", t="/v2/selftest", h="h_selftest", auth="session", cap="selftest",
         data="SelftestData", sum="跑自检（默认六项：db/port/dsh/credential/ui/relayLoopback，总预算 8 秒）",
         body=[["checks", "array", "要跑的项目名"]],
         resp=["runId", "bootId", "startedAt", "finishedAt", "status", "checks"]),
    dict(m="GET", t="/v2/requests", h="h_requests", auth="session", cap="requestHistory",
         data="RequestListData", sum="键集分页列自己的投递记录（不含正文）",
         q=[["instanceId", "string", "实例"], ["dshSessionId", "string", "会话"],
            ["sendState", "string", "投递状态"], ["caller", "string", "调用方身份"],
            ["from", "integer", "左闭毫秒"], ["until", "integer", "右开毫秒"],
            ["limit", "integer", "1–100"], ["cursor", "string", "上一次的 nextCursor"]],
         resp=["items", "nextCursor", "observedAt"]),
    dict(m="GET", t="/v2/inbox/peek", h="h_inbox_peek", auth="session", cap="inboxPeek",
         data="PeekData", sum="只读预览收件箱（前 200 码点，不动状态）",
         q=[["state", "string", "available/claimed/acked"], ["limit", "integer", "1–100"],
            ["cursor", "string", "上一次的 nextCursor"],
            ["includeUnassigned", "integer", "0|1，1=同时看未指定收件人的消息（默认 0）"]],
         resp=["scope", "items", "nextCursor", "observedAt"]),
    dict(m="POST", t="/v2/session/cancel", h="h_session_cancel", auth="owner", cap="sessionCancel",
         data="ControlData", sum="取消当前运行中的一轮（保留后续输入）",
         body=[["instanceId", "string", "实例"], ["dshSessionId", "string", "会话"],
               ["leaseId", "string", "租约"], ["generation", "integer", "代次"],
               ["operationId", "string", "幂等键"], ["expectedTurn", "integer", "预期轮次"]],
         resp=["operationId", "outcome", "requestedTurn", "upstreamReceipt"]),
    dict(m="PATCH", t="/v2/session/title", h="h_session_title", auth="owner", cap="sessionRename",
         data="TitleData", sum="改会话标题",
         body=[["instanceId", "string", "实例"], ["dshSessionId", "string", "会话"],
               ["leaseId", "string", "租约"], ["generation", "integer", "代次"],
               ["operationId", "string", "幂等键"], ["title", "string", "≤128 码点单行"]],
         resp=["operationId", "dshSessionId", "title", "seq"]),
    dict(m="POST", t="/v2/admin/lifecycle", h="h_lifecycle", auth="owner", cap="shutdown",
         data="LifecycleData", sum="关机或重启本实例",
         body=[["operationId", "string", "幂等键"], ["expectedBootId", "string", "当前 bootId"],
               ["action", "string", "shutdown|restart"]],
         resp=["operationId", "bootId", "state", "action"]),
    dict(m="GET", t="/v2/admin/operations/{operationId}", h="h_operation", auth="session",
         cap="lifecycleStatus", data="OperationData", sum="查自己的控制操作状态",
         resp=["operationId", "action", "state", "oldBootId", "newBootId", "lastError"]),
    dict(m="GET", t="/openapi.json", h="h_openapi", auth="none", cap="openapi",
         sum="本版机器可读契约（OpenAPI 3.1，无信封）", resp=[], raw=True),

    # ---------------- 2.0.8 新增 ----------------
    dict(m="GET", t="/v2/models", h="h_models", auth="session", cap="models", data="ModelsData",
         sum="读模型目录（供应商→模型→思考档位），只读不选",
         q=[["instanceId", "string", "实例，缺省取默认"]],
         resp=["instanceId", "observedAt", "default", "routableProviders",
               "groups", "failures"]),
    dict(m="POST", t="/v2/sessions", h="h_sessions_create", auth="session", cap="sessionCreate",
         data="SessionCreateData", sum="按角色或显式选型建会话（create→selectModel→首发保护）",
         body=[["operationId", "string", "幂等键"],
               ["workspaceId", "string", "工作区"], ["instanceId", "string", "实例（可选）"],
               ["role", "string", "thinking|coding|testing，与 selection 二选一"],
               ["selection", "object", "provider/model/reasoningEffort，与 role 二选一（仅本次，不改默认）"]],
         oneOf=[["operationId", "workspaceId", "role"],
                ["operationId", "workspaceId", "selection"]],
         oneOfExclusive=["role", "selection"],
         resp=["operationId", "sessionId", "leaseId", "generation", "workspaceId",
               "selected", "role", "configRevision", "defaultBefore", "defaultAfter",
               "defaultChanged", "defaultObservation", "firstSendPending", "onboarding"]),

    # ---------------- 2.0.10 新增 ----------------
    dict(m="GET", t="/health", h="h_health", auth="none", cap="health",
         sum="进程级探活（裸 JSON，不带信封；不探测 DSH/库/凭据）", resp=[], raw=True),
    dict(m="GET", t="/v2/target", h="h_target", auth="none", cap="target",
         data="TargetData", sum="按标题一次解析 workspace/session（替代链式三调）",
         q=[["workspaceTitle", "string", "工作区标题（与 sessionTitle 至少给一个）"],
            ["sessionTitle", "string", "会话标题（与 workspaceTitle 至少给一个）"],
            ["instanceId", "string", "实例（可选，默认实例）"]],
         resp=["workspace", "session", "observedAt"]),
    dict(m="GET", t="/v2/admin/version", h="h_admin_version", auth="session", cap="adminVersion",
         data="AdminVersionData", sum="升级脚本读版本与路径（不调用 DSH）",
         resp=["version", "protocolVersion", "bootId", "port", "dataDir",
               "dbSchemaVersion", "runtimePath"]),
    dict(m="POST", t="/v2/admin/backup", h="h_admin_backup", auth="owner", cap="adminBackup",
         data="AdminBackupData", sum="把库与凭据备份到 backups/ 独立目录（不联网）",
         resp=["backupDir", "files"]),
    dict(m="GET", t="/v2/requests/{requestId}/wait", h="h_request_wait", auth="session",
         cap="requestWait", data="RequestWaitData",
         sum="长轮询等投递终态（默认 60 秒，1–600）",
         q=[["timeoutSec", "integer", "等待秒数 1–600，默认 60"]],
         resp=["request", "evidence", "coverage", "waitedMs", "timedOut"]),

    # ---------------- 2.1.22 恢复链（#9 #10） ----------------
    dict(m="GET", t="/v2/notifications/pending", h="h_notifications_pending",
         auth="session", cap="notifications", data="PendingNotificationsData",
         sum="列本人未确认终态通知，并分批有时限地观测在途请求",
         q=[["limit", "integer", "未确认终态页大小 1–100，默认 20"],
            ["cursor", "string", "上一页 nextCursor"],
            ["observe", "boolean", "0/1，默认 1：先观测在途项"],
            ["observeLimit", "integer", "单次最多观测在途项 1–20，默认 5"],
            ["observeBudgetMs", "integer", "单次观测时间预算 50–5000ms，默认 1500"]],
         resp=["observedAt", "items", "inflightCount", "unackedCount", "observedCount",
               "observationCoverage", "observationErrors", "hasMore", "nextCursor", "allClear"]),
    dict(m="POST", t="/v2/notifications/{requestId}/ack", h="h_notification_ack",
         auth="session", cap="notifications", data="NotificationAckData",
         sum="确认本人已终态通知（重复确认幂等）",
         body=[],
         resp=["requestId", "outcome", "ackedAt", "alreadyAcked"],
         errors=[(409, "NOTIFICATION_NOT_READY", "请求尚未终态，暂不能确认",
                  {"requestId": "req-...", "outcome": "pending"})]),

    # ---------------- 2.1.5 新增 ----------------
    # 一键清理：只动可重建内容（旧日志/下载缓存/升级备份），数据库与凭据一律不碰。
    dict(m="POST", t="/v2/maintenance/cleanup", h="h_maintenance_cleanup", auth="session",
         cap="maintenanceCleanup", data="CleanupData",
         sum="按 scope 清理旧日志/下载缓存/升级备份/旧版本（dryRun 只统计；oldVersions 结果含 runRootResolvedBy）",
         body=[["scopes", "array", "logs|updates|upgradeBackups，缺省=前三项；"
                                  "legacyBackups、oldVersions 须显式传"],
               ["logRetentionDays", "integer", "日志保留天数 1–365，缺省 7"],
               ["dryRun", "boolean", "true 时只统计不删"]],
         resp=["scopes", "bytesFreedTotal", "dryRun", "logRetentionDays",
               "legacyBackupDir", "legacyNote"],
         # 2.1.24 §1.3：真实清理与下载/安装共用进程级维护门，冲突返回 409。
         errors=[(409, "MAINTENANCE_BUSY", "另一个维护动作正在进行（下载/安装/清理）",
                  {"busyWith": "install", "action": "cleanup", "nextAction": "retry_later"})]),

    # ---------------- 2.1.0 新增 ----------------
    # 只读检查：不收参数（多传即 400），不下载、不安装。安装入口只在原生 UI，无远程路由。
    dict(m="GET", t="/v2/update/check", h="h_update_check", auth="session", cap="updateCheck",
         data="UpdateCheckData", sum="检查 GitHub 上有无新版（只读，不下载）",
         resp=["currentVersion", "latestVersion", "hasUpdate", "eligible", "url",
               "sha256", "size", "notes", "minVersion", "checkedAt"]),
    # 下载与安装：都只接受空对象，不收 URL/路径（地址只能来自清单）。
    # 安装入口仅由原生界面调用；没有"远程触发安装"的参数面。
    # 2.1.24 §1.3：两路都接受可选请求头 X-Update-Expected（版本:小写摘要:十进制长度），
    # 对服务器重查到的清单做一致性约束；格式错或漂移 → 400，提示重新检查。
    dict(m="POST", t="/v2/update/download", h="h_update_download", auth="session",
         cap="updateDownload", data="UpdateDownloadData",
         sum="下载清单指向的包到本地缓存并校验（不安装；可选 X-Update-Expected 约束）",
         headers=[["X-Update-Expected", "string",
                   "已查清单的三项串：版本:小写sha256:十进制字节数；"
                   "只在两路更新动作上生效，仅作一致性约束，不是信任来源", False]],
         resp=["version", "path", "bytes", "sha256", "verified", "reused"],
         errors=[(409, "MAINTENANCE_BUSY", "另一个维护动作正在进行（下载/安装/清理）",
                  {"busyWith": "cleanup", "action": "download", "nextAction": "retry_later"})]),
    dict(m="POST", t="/v2/update/install", h="h_update_install", auth="session",
         cap="updateInstall", data="UpdateInstallData",
         sum="把已校验的包交给本机已登记的升级脚本（不执行包内脚本；本地只验不重下）",
         headers=[["X-Update-Expected", "string",
                   "同下载：版本:小写sha256:十进制字节数", False]],
         resp=["state", "version", "path", "startedAt", "finishedAt", "rc", "message"],
         errors=[(409, "MAINTENANCE_BUSY", "另一个维护动作正在进行（下载/安装/清理）",
                  {"busyWith": "cleanup", "action": "install", "nextAction": "retry_later"})]),
    dict(m="GET", t="/v2/update/status", h="h_update_status", auth="session",
         cap="updateStatus", data="UpdateInstallData", sum="查询安装进度（只读）",
         resp=["state", "version", "path", "startedAt", "finishedAt", "rc", "message"]),

    # ---------------- 2.0.9 新增 ----------------
    dict(m="GET", t="/v2/prompts/dsh", h="h_prompt_dsh", auth="none", cap="prompts",
         data="PromptData", sum="取 DSH 侧提示词正文（运行时真值替换，免会话头）",
         resp=["promptKind", "version", "protocolVersion", "port", "instanceId",
               "dshConnected", "onboarding", "sections", "content", "source"]),
    dict(m="GET", t="/v2/prompts/workbuddy", h="h_prompt_workbuddy", auth="none", cap="prompts",
         data="PromptData", sum="取 WorkBuddy 侧提示词正文（运行时真值替换，免会话头）",
         resp=["promptKind", "version", "protocolVersion", "port", "instanceId",
               "dshConnected", "onboarding", "sections", "content", "source"]),
]

LEGACY_PATHS = {
    "/inbox", "/say", "/reply", "/ask", "/pending", "/ui/state", "/ui/workspace",
    "/ui/session", "/ui/notify", "/ui/send", "/channels",
}


def split(path: str):
    return [seg for seg in path.split("/") if seg]


def _score(spec: dict, parts: list):
    """模板与路径段数相同且逐段匹配则返回 (字面量段数, params)，否则 None。"""
    tpl_parts = split(spec["t"])
    if len(tpl_parts) != len(parts):
        return None
    params = {}
    literal = 0
    for want, got in zip(tpl_parts, parts):
        if want.startswith("{") and want.endswith("}"):
            params[want[1:-1]] = got
        elif want == got:
            literal += 1
        else:
            return None
    return literal, params


def match_any_method(path: str, method: str | None = None):
    """按路径匹配：返回 (spec, params, 该路径声明的方法列表)。

    method 给了就优先取方法完全匹配的那条（同一路径可能有 GET 与 POST 两个模板，例如
    /v2/sessions）；没有匹配的 spec 时返回该路径上「字面量最多」的那条，供 server 判 405。
    """
    parts = split(path)
    hits = []
    for spec in ROUTE_SPECS:
        got = _score(spec, parts)
        if got is not None:
            hits.append((got[0], spec, got[1]))
    if not hits:
        return None, {}, []
    methods = []
    for _literal, spec, _params in hits:
        if spec["m"] not in methods:
            methods.append(spec["m"])
    # 方法优先：先按 方法是否命中 排，再按 字面量段数 排
    want = (method or "").upper()
    hits.sort(key=lambda x: (x[1]["m"] != want, -x[0]))
    return hits[0][1], hits[0][2], methods


def match(method: str, path: str):
    """返回 (spec, params) 或 (None, {})。同一路径多种方法时优先取方法命中的那条。"""
    spec, params, _methods = match_any_method(path, method)
    if spec is None or spec["m"] != method:
        return None, {}
    return spec, params


def query_names(spec: dict) -> set:
    return {str(item[0]) for item in (spec.get("q") or [])}


def body_names(spec: dict) -> set:
    return {str(item[0]) for item in (spec.get("body") or [])}


def header_names(spec: dict) -> set:
    """可选请求头声明（2.1.24 §1.3）。

    只做**文档与白名单**用途：headers 里出现过的名字才可能被 handler 读取，
    服务端不会因为客户端发了未声明的头就拒绝（HTTP 头天然宽松，拒绝会误伤代理/网关）。
    """
    return {str(item[0]).lower() for item in (spec.get("headers") or [])}


def by_capability(cap: str):
    return [s for s in ROUTE_SPECS if s.get("cap") == cap]
