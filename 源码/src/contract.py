# -*- coding: utf-8 -*-
# 管什么：由 routes.ROUTE_SPECS 生成 /openapi.json（OpenAPI 3.1）；构建期落盘 assets/openapi.json，运行期读取并自校验。
# 不管什么：不实现接口、不读运行时状态、不写数据库。
"""契约生成与读取（规格 §3.5）。

2.0.9 起每条路由必须声明 data 组件名，成功响应真的指向该组件的结构（不再是空 object）。
生成期逐条校验：auth 档位合法、q/body 项完整、必填 query 真在 q 里、oneOf 分支字段真在 body 里、
data 组件真的存在；并反向检查有没有声明了却没人用的组件。
"""

from __future__ import annotations

import json
import os
import re

from . import errors, paths, routes

API_TITLE = "DSH 看门狗 2.0 API"
API_DESCRIPTION = (
    "仅回环访问（127.0.0.1）。免头接口：/status、/openapi.json、/v2/prompts/*。"
    "auth=session 的路由缺 X-Wb-Session-Id 返回 401 CLIENT_AUTH_REQUIRED；"
    "auth=owner 另需 X-Watchdog-Owner（数据目录 owner.key 的一行）。"
    "X-Wb-Session-Id 是调用方标识，不是身份认证。"
    "未知路径 404 ROUTE_NOT_FOUND；已知路径方法错 405 METHOD_NOT_ALLOWED；"
    "未知查询参数或请求字段 400 UNKNOWN_PARAMETER。"
)
STATUS_DEFAULT = {("POST", "/v2/inbox/messages"): 201,
                  ("POST", "/v2/session/cancel"): 202,
                  ("POST", "/v2/admin/lifecycle"): 202}
ERROR_STATUSES = ((400, "INVALID_REQUEST / UNKNOWN_PARAMETER / INVALID_ROLE"),
                  (401, "CLIENT_AUTH_REQUIRED"),
                  (403, "ACCESS_DENIED"),
                  (404, "REQUEST_NOT_FOUND / ROUTE_NOT_FOUND"),
                  (405, "METHOD_NOT_ALLOWED"),
                  (409, "CONFLICT / CLAIM_EXPIRED / IDEMPOTENCY_CONFLICT"),
                  (410, "LEGACY_ENDPOINT_RETIRED"),
                  (413, "PAYLOAD_TOO_LARGE"),
                  (429, "RATE_LIMITED"),
                  (500, "INTERNAL_ERROR"),
                  (503, "UNAVAILABLE / PROMPT_UNAVAILABLE / CONTRACT_UNAVAILABLE"))
_PLACEHOLDER = re.compile(r"\{([A-Za-z0-9_]+)\}")


# ---------------------------------------------------------------- schema 小工具

def _s(kind, **extra):
    out = {"type": kind}
    out.update(extra)
    return out


def _nullable(kind, **extra):
    """可空类型。**extra 透传 schema 附加字段（deprecated/description 等）。

    2.1.7 / WDS-05 起需要给可空字段加 deprecated，所以这里接受 kwargs。
    既有调用（无 kwargs）行为完全不变。
    """
    out = {"type": [kind, "null"]}
    out.update(extra)
    return out


def _obj(props, required=None):
    out = {"type": "object", "properties": props, "additionalProperties": False}
    if required:
        out["required"] = list(required)
    return out


def _arr(items):
    return {"type": "array", "items": items}


def _ref(name):
    return {"$ref": "#/components/schemas/" + name}


def _nullable_str(**extra):
    return _nullable("string", **extra)


def _nullable_int():
    return _nullable("integer")


_SELECTION = _obj({"provider": _s("string"), "model": _s("string"),
                   "reasoningEffort": _s("string")}, ["provider", "model"])
_FAILURE = _obj({"requestId": _s("string"), "outcome": _s("string"),
                 "errorCode": _nullable_str(), "failedAt": _nullable_int(),
                 "message": _nullable_str(),
                 # 2.0.9 修复：失败原因必须是真值（上游原文），不是一句「失败了」
                 "upstreamError": _nullable_str()}, ["requestId", "outcome"])

# ------------------------------------------------------------------ 响应 data 组件
# 键即 routes 里 data= 的值；只描述已实现接口真实返回的字段。
SCHEMAS = {
    "Selection": _SELECTION,

    # ---------------- 2.0.10 ----------------
    "TargetData": _obj({"workspace": {"oneOf": [
                            _obj({"id": _s("string"), "title": _s("string")},
                                 ["id", "title"]), {"type": "null"}]},
                        "session": {"oneOf": [
                            _obj({"id": _s("string"), "title": _s("string"),
                                  "workspaceId": _nullable_str()}, ["id", "title"]),
                            {"type": "null"}]},
                        "observedAt": _s("integer")},
                       ["observedAt"]),

    "AdminVersionData": _obj({"version": _s("string"), "protocolVersion": _s("string"),
                              "bootId": _s("string"), "port": _s("integer"),
                              "dataDir": _s("string"), "dbSchemaVersion": _s("integer"),
                              "runtimePath": _s("string")},
                             ["version", "protocolVersion", "port", "dataDir",
                              "dbSchemaVersion", "runtimePath"]),

    "AdminBackupFile": _obj({"name": _s("string"), "path": _s("string"),
                             "status": _s("string", enum=["copied", "missing"]),
                             "bytes": _s("integer")}, ["name", "status"]),

    "AdminBackupData": _obj({"backupDir": _s("string"),
                             "files": _arr(_ref("AdminBackupFile"))},
                            ["backupDir", "files"]),

    "RequestWaitData": _obj({"request": _ref("RequestItem"),
                             "evidence": {"oneOf": [_s("object"), {"type": "null"}]},
                             "coverage": _s("string"),
                             "waitedMs": _s("integer"),
                             "timedOut": _s("boolean")},
                            ["request", "waitedMs", "timedOut"]),

    "LeaseData": _obj({"leaseId": _s("string"), "generation": _s("integer"),
                       "wbSessionId": _s("string"), "instanceId": _s("string"),
                       "dshSessionId": _s("string"), "workspaceId": _nullable_str(),
                       "workspacePath": _nullable_str(), "shortName": _nullable_str(),
                       "state": _s("string"), "idleTimeoutMinutes": _s("integer"),
                       "expiresAt": _nullable_int(), "remainingMs": _s("integer"),
                       "createdAt": _s("integer"), "releaseReason": _nullable_str()},
                      ["leaseId", "generation", "state"]),

    "StateData": _obj({
        "protocolVersion": _s("string"),
        # 2.1.7 / WDS-05：relay.baseUrl 与 dsh.webUrl 同值，属兼容别名。
        # 标 deprecated 但**保留字段与值**（看 /v2/state 的老客户端不能被打断）。
        "relay": _obj({"instanceId": _nullable_str(),
                       "baseUrl": _nullable_str(
                           deprecated=True,
                           description="已弃用：与 dsh.webUrl 同值的兼容别名，请用 dsh.webUrl")}),
        "dsh": _s("object"),
        "inbox": _obj({"available": _s("integer"), "claimed": _s("integer"),
                       "scope": _s("string"),
                       "forCaller": _obj({"available": _s("integer"),
                                          "claimed": _s("integer"),
                                          "acked": _s("integer")},
                                         ["available", "claimed", "acked"])},
                      ["available", "claimed"]),
        "config": _obj({"revision": _s("integer"),
                        "defaultInstanceId": _nullable_str(),
                        "defaultWorkspaceId": _nullable_str(),
                        "defaultSessionId": _nullable_str(),
                        "idleTimeoutMinutes": _s("integer")}, ["revision"]),
        "recentFailures": _arr(_ref("FailureNotice")),
    }, ["protocolVersion", "relay", "dsh", "inbox", "config"]),

    "FailureNotice": _FAILURE,

    "ConfigData": _obj({
        "revision": _s("integer"),
        "defaultInstanceId": _nullable_str(), "defaultWorkspaceId": _nullable_str(),
        "defaultSessionId": _nullable_str(), "idleTimeoutMinutes": _s("integer"),
        # 2.1.23 #3：三键平级。testing 缺键时服务端按有效映射返回默认选型（不落库）。
        "roles": _obj({"thinking": {"oneOf": [_SELECTION, {"type": "null"}]},
                       "coding": {"oneOf": [_SELECTION, {"type": "null"}]},
                       "testing": {"oneOf": [_SELECTION, {"type": "null"}]}},
                      ["thinking", "coding"]),
    }, ["revision", "roles"]),

    "ListData": _obj({"instanceId": _nullable_str(), "items": _arr(_s("object")),
                      "observedAt": _nullable_int()}, ["items"]),

    "RequestItem": _obj({
        "requestId": _s("string"), "clientMessageId": _s("string"),
        "leaseId": _nullable_str(), "generation": _nullable_int(),
        "instanceId": _s("string"), "dshSessionId": _s("string"),
        "workspaceId": _nullable_str(), "dshPromptRequestId": _nullable_str(),
        "sendState": _s("string", enum=["pending", "dispatching", "accepted",
                                        "failed", "unknown"]),
        "outcome": _s("string", enum=["pending", "completed", "failed"]),
        "acceptedAt": _nullable_int(), "upstreamError": _nullable_str(),
        "createdAt": _s("integer"),
        "failedAt": _nullable_int(), "failureCode": _nullable_str(),
        "evidence": _s("object"),
    }, ["requestId", "sendState", "outcome"]),

    "SendData": _obj({"request": _ref("RequestItem"), "replayed": _s("boolean"),
                      "lease": {"oneOf": [_ref("LeaseData"), {"type": "null"}]},
                      "outcome": _s("string", enum=["pending", "completed", "failed"]),
                      # 2.1.22 #4/#5/#15：只读用量快照 + 软提示（不阻断发送）
                      "sessionUsage": _ref("SessionUsage"),
                      "hints": _arr(_s("string"))},
                     ["request", "replayed", "sessionUsage"]),

    "RequestData": _obj({"request": _ref("RequestItem"),
                         "evidence": {"oneOf": [_s("object"), {"type": "null"}]},
                         "coverage": _s("string", enum=["complete", "partial", "unavailable"])},
                        ["request"]),

    # 2.1.22 恢复链：未确认终态通知与 ACK
    "PendingNotificationItem": _obj({
        "requestId": _s("string"), "clientMessageId": _s("string"),
        "instanceId": _s("string"), "dshSessionId": _s("string"),
        "workspaceId": _nullable_str(), "dshPromptRequestId": _nullable_str(),
        "sendState": _s("string", enum=["pending", "dispatching", "accepted",
                                        "failed", "unknown"]),
        "outcome": _s("string", enum=["completed", "failed"]),
        "createdAt": _s("integer"), "updatedAt": _s("integer"),
        "acceptedAt": _nullable_int(), "failedAt": _nullable_int(),
        "failureCode": _nullable_str(), "upstreamError": _nullable_str(),
        "resultLocator": _obj({
            "requestId": _s("string"), "instanceId": _s("string"),
            "dshSessionId": _s("string"), "dshPromptRequestId": _nullable_str(),
        }, ["requestId", "instanceId", "dshSessionId"]),
    }, ["requestId", "clientMessageId", "instanceId", "dshSessionId",
        "sendState", "outcome", "createdAt", "updatedAt", "resultLocator"]),

    "PendingNotificationsData": _obj({
        "observedAt": _s("integer"),
        "items": _arr(_ref("PendingNotificationItem")),
        "inflightCount": _s("integer"),
        "unackedCount": _s("integer"),
        "observedCount": _s("integer"),
        "observationCoverage": _s("string", enum=["complete", "partial",
                                                  "unavailable", "skipped"]),
        "observationErrors": _arr(_obj({"requestId": _s("string"), "code": _s("string")},
                                       ["requestId", "code"])),
        "hasMore": _s("boolean"),
        "nextCursor": _nullable_str(),
        "allClear": _s("boolean"),
    }, ["observedAt", "items", "inflightCount", "unackedCount", "observedCount",
        "observationCoverage", "observationErrors", "hasMore", "nextCursor", "allClear"]),

    "NotificationAckData": _obj({
        "requestId": _s("string"), "outcome": _s("string", enum=["completed", "failed"]),
        "ackedAt": _s("integer"), "alreadyAcked": _s("boolean"),
    }, ["requestId", "outcome", "ackedAt", "alreadyAcked"]),

    "RequestListData": _obj({"items": _arr(_ref("RequestItem")),
                             "nextCursor": _nullable_str(),
                             "observedAt": _s("integer")}, ["items"]),

    "InboxItem": _obj({
        "messageId": _s("string"), "senderKey": _nullable_str(),
        "sourceInstanceId": _nullable_str(), "sourceDshSessionId": _nullable_str(),
        "recipientWbSessionId": _nullable_str(), "leaseId": _nullable_str(),
        "relatedRequestId": _nullable_str(), "text": _s("string"),
        "type": _s("string", enum=["user", "request-failed"]),
        "state": _s("string", enum=["available", "claimed", "acked"]),
        "claimToken": _nullable_str(), "claimExpiresAt": _nullable_int(),
        "ackedAt": _nullable_int(), "createdAt": _s("integer"),
        "truncated": _s("boolean"),
    }, ["messageId", "state", "text"]),

    "InboxPostData": _obj({"messageId": _s("string"), "receivedAt": _s("integer"),
                           "recipientWbSessionId": _nullable_str(),
                           "duplicate": _s("boolean")},
                          ["messageId", "receivedAt", "duplicate"]),

    "PeekData": _obj({"scope": _s("string", enum=["assigned", "assigned+unassigned"]),
                      "items": _arr(_ref("InboxItem")),
                      "nextCursor": _nullable_str(), "observedAt": _s("integer")},
                     ["scope", "items"]),

    "ClaimData": _obj({"items": _arr(_ref("InboxItem")), "owner": _s("string")},
                      ["items", "owner"]),

    "AckData": _obj({"messageId": _s("string"), "ackedAt": _nullable_int()},
                    ["messageId"]),

    # 2.0.8 的旧结构：records[].event.{seq,type,data,time}
    "LegacyRecord": _obj({"type": _s("string"),
                          "event": _obj({"seq": _s("integer"), "type": _s("string"),
                                         "data": _s("object"),
                                         "time": _nullable_int()})},
                         ["type", "event"]),

    "EventRecord": _obj({
        "seq": _s("integer"), "type": _s("string"), "time": _nullable_int(),
        "data": _s("object"), "isSystemInjection": _s("boolean"),
        "turn": _nullable_int(), "size": _s("integer"),
        "digest": _s("string"), "trimmed": _s("boolean"),
    }, ["seq", "type", "isSystemInjection"]),

    # 2.1.0 / N-006：shape 决定给哪种形状，所以 records 与 events 都不能是必填。
    # 必填的只有跨 shape 恒在的元数据；具体哪一份由 data.shape 声明。
    "EventListData": _obj({
        "shape": _s("string", enum=["records", "events", "both"]),
        "records": _arr(_ref("LegacyRecord")),
        "events": _arr(_ref("EventRecord")),
        "count": _s("integer"), "recordCount": _s("integer"),
        "hasMore": _s("boolean"), "nextSinceSeq": _nullable_int(),
        "truncatedBy": _s("string", enum=["records", "bytes", "upstream", "none"]),
        "coverage": _s("string", enum=["complete", "partial", "unavailable"]),
        "deprecatedParameters": _arr(_s("string")),
        # 2.1.15：默认收紧后给明确的截断标志与本次生效的限额
        "truncated": _s("boolean",
                        description="本页是否被截断（按条数/字节/上游任一原因）。"
                                    "true 时用 nextSinceSeq 继续翻页。"),
        "maxBytesUnlimited": _s("boolean",
                                description="是否显式传了 maxBytes=0（不限字节，拿全量）"),
        "maxRecords": _s("integer", description="本次生效的记录数上限（默认 50）"),
        "maxBytes": _s("integer", description="本次生效的字节上限（默认 65536；0=不限）"),
    }, ["shape", "count", "recordCount", "truncatedBy", "hasMore"]),

    "SessionData": _obj({"instanceId": _s("string"), "dshSessionId": _s("string"),
                         "observedAt": _s("integer"), "state": _s("object"),
                         "lastTurnEnd": {"oneOf": [_s("object"), {"type": "null"}]},
                         "eventCoverage": _s("string")}, ["state"]),

    # 2.1.17 会话用量观测：纯结构化字段，不混入自然语言句子。
    "SessionUsage": _obj({
        "instanceId": _nullable_str(), "dshSessionId": _nullable_str(),
        "observedThroughSeq": _nullable_int(),
        "observedEventCount": _s("integer"),
        "observedPayloadBytes": _s("integer"),
        "observedTurnCount": _s("integer"),
        "firstEventAt": _nullable_int(), "lastEventAt": _nullable_int(),
        "lastObservedAt": _nullable_int(),
        "coverage": _s("string", enum=["complete", "partial", "unavailable"]),
        "measurementVersion": _s("integer"),
        "warningStage": _s("integer", enum=[0, 1, 2]),
    }, ["observedEventCount", "observedPayloadBytes", "observedTurnCount",
        "coverage", "warningStage"]),

    # 2.1.23 D-4：显式 observe=1 的**本次**观测状态（可选字段）。
    # 与 usage.coverage 区分开：usage.coverage 是「上次已提交快照」的覆盖度，
    # usageObservation.coverage 是「本次这次显式观测」的结果。
    # 与 notifications 的 observationCoverage 是**两个域**，不要混为一谈。
    "UsageObservation": _obj({
        "coverage": _s("string", enum=["complete", "partial", "unavailable"],
                       description="本次显式观测的覆盖度（不是上次快照的）"),
        "reason": _s("string",
                     enum=["committed", "trimmed", "page_error", "missing_seq",
                           "no_progress", "empty_anomaly", "cursor_backwards",
                           "anchor_mismatch", "stale_boundary", "session_state_failed",
                           "no_cursor", "no_instance"],
                     description="本次观测结果的结构化原因"),
        "committed": _s("boolean", description="本次是否真的提交了可见摘要"),
        "pages": _s("integer"), "generation": _s("integer"),
        "batchEventCount": _s("integer"), "nextBeforeSeq": _nullable_int(),
    }, ["coverage", "reason", "committed"]),

    "SessionUsageData": _obj({
        "observedAt": _s("integer"),
        "items": _arr(_ref("SessionUsage")),
        "usage": _ref("SessionUsage"),
        "usageObservation": {
            "allOf": [_ref("UsageObservation")],
            "description": "仅 observe=1 时出现：本次显式观测的结果。"
                           "observe=0（默认）不带该字段，回包与旧版兼容。",
        },
    }, ["observedAt", "items", "usage"]),

    "ConnectionData": _obj({"instanceId": _s("string"), "endpoint": _s("string"),
                            "verifiedAt": _s("integer"), "capabilities": _s("object")},
                           ["instanceId", "endpoint"]),

    "StatusData": _obj({"protocolVersion": _s("string"), "version": _s("string"),
                        "bootId": _s("string"), "port": _s("integer"),
                        "instanceId": _nullable_str(), "hasCredential": _s("boolean"),
                        "dsh": _s("object"), "db": _s("object")},
                       ["protocolVersion", "version", "bootId", "port", "hasCredential"]),

    "MetaData": _obj({"product": _s("string"), "version": _s("string"),
                      "protocolVersion": _s("string"),
                      "buildTimeUtc": _nullable_str(), "buildId": _nullable_str(),
                      "bootId": _s("string"), "startedAt": _s("integer"),
                      "bindHost": _s("string"), "port": _s("integer"),
                      "dataDir": _s("string"), "logDir": _s("string"),
                      "todayLogPath": _s("string"), "dbSchemaVersion": _s("integer"),
                      "dsh": _s("object"),
                      "lastSelftest": {"oneOf": [_s("object"), {"type": "null"}]},
                      "instancesMode": _s("string"), "capabilities": _s("object"),
                      "contractUrl": _s("string"), "sourceBuild": _s("boolean")},
                     ["product", "version", "protocolVersion", "port", "dataDir",
                      "contractUrl"]),

    "LogsData": _obj({"items": _arr(_s("object")), "nextCursor": _nullable_str(),
                      "truncated": _s("boolean"), "coverage": _s("string")}, ["items"]),

    "SelftestData": _obj({"runId": _s("string"), "bootId": _s("string"),
                          "startedAt": _s("integer"), "finishedAt": _nullable_int(),
                          "status": _s("string"), "checks": _arr(_s("object"))},
                         ["runId", "status", "checks"]),

    "ControlData": _obj({"operationId": _s("string"), "outcome": _s("string"),
                         "requestedTurn": _nullable_int(),
                         "upstreamReceipt": _s("object")}, ["operationId"]),

    "TitleData": _obj({"operationId": _s("string"), "dshSessionId": _s("string"),
                       "title": _s("string"), "seq": _nullable_int()},
                      ["operationId", "title"]),

    "LifecycleData": _obj({"operationId": _s("string"), "bootId": _s("string"),
                           "state": _s("string"), "action": _s("string")},
                          ["operationId", "state"]),

    "OperationData": _obj({"operationId": _s("string"), "action": _s("string"),
                           "state": _s("string"), "oldBootId": _nullable_str(),
                           "newBootId": _nullable_str(), "lastError": _nullable_str()},
                          ["operationId", "state"]),

    "ModelsData": _obj({"instanceId": _s("string"), "observedAt": _s("integer"),
                        "default": {"oneOf": [_SELECTION, {"type": "null"}]},
                        "routableProviders": _arr(_s("string")),
                        "groups": _arr(_s("object")),
                        "failures": _arr(_s("object"))},
                       ["instanceId", "groups"]),

    "Onboarding": _obj({"required": _s("boolean"), "reason": _s("string"),
                        "action": _s("string"), "promptUrl": _s("string"),
                        "role": _nullable_str()},
                       ["required", "reason", "action", "promptUrl"]),

    "SessionCreateData": _obj({
        "operationId": _s("string"), "sessionId": _s("string"),
        "leaseId": _s("string"), "generation": _s("integer"),
        "workspaceId": _s("string"), "selected": _ref("Selection"),
        "role": {"oneOf": [_s("string", enum=["thinking", "coding", "testing"]),
                           {"type": "null"}]},
        "configRevision": _nullable_int(),
        "defaultBefore": {"oneOf": [_SELECTION, {"type": "null"}]},
        "defaultAfter": {"oneOf": [_SELECTION, {"type": "null"}]},
        "defaultChanged": _s("boolean"), "defaultObservation": _s("string"),
        "firstSendPending": _s("boolean"), "replayed": _s("boolean"),
        "defaultSampledAt": _s("integer"), "onboarding": _ref("Onboarding"),
    }, ["operationId", "sessionId", "leaseId", "generation", "selected", "onboarding"]),

    "PromptData": _obj({
        "promptKind": _s("string", enum=["dsh", "workbuddy"]),
        "version": _s("string"), "protocolVersion": _s("string"),
        "port": _s("integer"), "instanceId": _nullable_str(),
        "dshConnected": _s("boolean"),
        # 2.1.20：/v2/prompts/* 的 onboarding 与 Onboarding schema 对齐
        # （required/reason/action/promptUrl 必填，role 可空）。
        "onboarding": _ref("Onboarding"),
        "sections": _arr(_s("string")), "content": _s("string"),
        "source": _s("string"),
    }, ["promptKind", "version", "protocolVersion", "port", "sections", "content"]),

    "OkEnvelope": _obj({"ok": _s("boolean"), "data": {"oneOf": [_s("object"),
                                                              {"type": "null"}]},
                        "traceId": _s("string"),
                        "requestId": _s("string", deprecated=True,
                                        description="已弃用：与 traceId 同值的兼容别名，请改用 traceId"),
                        }, ["ok", "data", "traceId"]),
    "ErrorEnvelope": _obj({"ok": _s("boolean"), "error": _ref("Error"),
                           "traceId": _s("string"),
                           "requestId": _s("string", deprecated=True,
                                           description="已弃用：与 traceId 同值的兼容别名，请改用 traceId"),
                           },
                          ["ok", "error", "traceId"]),
    # 2.1.0 / §4：只读检查的响应。hasUpdate=false 与"检查失败"是两回事，失败走 502/503。
    "UpdateCheckData": _obj({
        "currentVersion": _s("string"), "latestVersion": _s("string"),
        "hasUpdate": _s("boolean"), "eligible": _s("boolean"),
        "url": _s("string"), "sha256": _s("string"), "size": _s("integer"),
        "notes": _s("string"), "minVersion": _s("string"), "checkedAt": _s("integer"),
    }, ["currentVersion", "latestVersion", "hasUpdate", "eligible", "checkedAt"]),
    "UpdateDownloadData": _obj({
        "version": _s("string"), "path": _s("string"), "bytes": _s("integer"),
        "sha256": _s("string"), "verified": _s("boolean"), "reused": _s("boolean"),
    }, ["version", "path", "bytes", "sha256", "verified"]),
    "UpdateInstallData": _obj({
        "state": _s("string", enum=["idle", "installing", "done", "failed"]),
        "version": _s("string"), "path": _s("string"),
        "startedAt": _nullable_int(), "finishedAt": _nullable_int(),
        "rc": _nullable_int(), "message": _s("string"),
        # 2.1.14：升级脚本实际用哪一档启动（三级降级的结果）
        "spawn": _s("string", enum=["plain", "detached", "breakaway"],
                    description="升级脚本的启动档位（2.1.16 起按 plain→detached→breakaway "
                                "顺序尝试）：plain=带控制台（最可靠）；detached=脱离控制台；"
                                "breakaway=脱离 Job。同时体现在 message 的 spawn= 前缀里。"),
        # 2.1.16：PowerShell 的 stdout/stderr 落盘位置（升级排错第一现场）
        "log": _s("string",
                  description="升级脚本输出日志的完整路径（数据目录 updates 子目录下 install-<时间戳>.log）"),
    }, ["state", "version"]),
    # 2.1.5 / 一键清理：每个 scope 报 deleted/bytesFreed/skipped，失败逐项记 skipped 不整体失败
    "CleanupScopeResult": _obj({
        "deleted": _s("integer"), "bytesFreed": _s("integer"),
        "skipped": _arr(_obj({"path": _s("string"), "reason": _s("string")},
                             ["path", "reason"])),
        # 2.1.8 / C：oldVersions 回报每个被删目录的名字与字节数
        "removed": _arr(_obj({"name": _s("string"), "bytes": _s("integer")},
                             ["name", "bytes"])),
        "kept": _arr(_s("string")),
        "runRoot": _s("string"),
        # 2.1.10：候选根是怎么算出来的（诊断用，只 oldVersions 带）
        "runRootResolvedBy": _s("string", enum=["version-dir-parent", "wrapper-strip", "explicit"],
                                description="候选运行根的来源："
                                            "version-dir-parent=向上找到版本目录并取父级；"
                                            "wrapper-strip=剥掉内层 DSH看门狗 包装层后推出；"
                                            "explicit=调用方显式指定。与 runRoot 同一次计算产出。"),
        "note": _s("string"),
        # 2.1.11：路径里是否出现过"像工作区"的目录名。**只做诊断提示，不参与拒绝**。
        "pathHasWorkspaceName": _s("boolean",
                                   description="路径中是否出现 ScriptSpace/workspace 等目录名；"
                                               "仅用于排查，不表示该根不安全"),
    }, ["deleted", "bytesFreed"]),
    "CleanupData": _obj({
        "scopes": _obj({"logs": _ref("CleanupScopeResult"),
                        "updates": _ref("CleanupScopeResult"),
                        "upgradeBackups": _ref("CleanupScopeResult"),
                        "legacyBackups": _ref("CleanupScopeResult"),
                        "oldVersions": _ref("CleanupScopeResult")}),
        "bytesFreedTotal": _s("integer"),
        "dryRun": _s("boolean"),
        "logRetentionDays": _s("integer"),
        "legacyBackupDir": _s("string"),
        "legacyNote": _s("string"),
    }, ["scopes", "bytesFreedTotal", "dryRun"]),
    "Error": _obj({"code": _s("string"), "message": _s("string"),
                   "details": _s("object")}, ["code", "message"]),
}


# ---------------------------------------------------------------- 生成

def _param(name, location, kind, description, required=True):
    return {"name": name, "in": location, "required": bool(required),
            "description": description, "schema": {"type": kind or "string"}}


def _ok_envelope_for(component):
    """每条路径实际挂载的成功信封（2.1.0 / N-004 WDS-01）。

    之前这里只有 ok/data/requestId，与公共 OkEnvelope 不一致：实际响应一直带 traceId，
    但路径级 schema 既不写它、又把 additionalProperties 关掉，等于契约比实现少一个字段。
    现在：traceId 补上并设为必填；顶层 requestId 标记 deprecated（仍是追踪别名，
    机器可读），指向 traceId。业务资源 ID（data.requestId 等）不受影响。
    """
    return _obj({"ok": _s("boolean", enum=[True]),
                 "data": _ref(component) if component else _s("object"),
                 "traceId": _s("string"),
                 "requestId": _s("string", deprecated=True,
                                 description="已弃用：与 traceId 同值的兼容别名，请改用 traceId"),
                 }, ["ok", "data", "traceId"])


def _body_schema(spec):
    props = {}
    for item in spec.get("body") or []:
        name, kind, desc = item[0], item[1], item[2]
        props[name] = {"type": kind or "string", "description": desc}
    schema = _obj(props)
    branches = spec.get("oneOf")
    if branches:
        exclusive = spec.get("oneOfExclusive") or []
        alts = []
        for group in branches:
            alts.append({
                "type": "object",
                "properties": props,
                "required": list(group),
                "not": {"anyOf": [{"required": [other]} for other in exclusive
                                  if other not in group]},
            })
        schema = {"oneOf": alts}
    return schema


def _validate_specs(specs):
    problems = []
    for spec in specs:
        where = "%s %s" % (spec.get("m"), spec.get("t"))
        for key in ("m", "t", "h", "auth", "sum"):
            if not spec.get(key):
                problems.append("%s 缺 %s" % (where, key))
        if spec.get("auth") not in routes.AUTH_MODES:
            problems.append("%s auth 非 none/session/owner" % where)
        for group in ("q", "body", "headers"):
            for item in spec.get(group) or []:
                if not isinstance(item, (list, tuple)) or len(item) < 3 or not all(item[:3]):
                    problems.append("%s 的 %s 项描述不完整：%r" % (where, group, item))
        for name in spec.get("qreq") or []:
            if name not in routes.query_names(spec):
                problems.append("%s 的必填 query %s 没在 q 里声明" % (where, name))
        for group in spec.get("oneOf") or []:
            for name in group:
                if name not in routes.body_names(spec):
                    problems.append("%s 的 oneOf 分支字段 %s 没在 body 里声明" % (where, name))
        if spec.get("raw"):
            continue
        component = spec.get("data")
        if not component:
            problems.append("%s 没声明成功响应组件 data" % where)
        elif component not in SCHEMAS:
            problems.append("%s 的 data 组件 %s 不存在" % (where, component))
    if problems:
        raise ValueError("契约描述缺失：" + "；".join(problems))


def _used_components():
    used = {spec.get("data") for spec in routes.ROUTE_SPECS if spec.get("data")}
    used.discard(None)
    changed = True
    while changed:
        changed = False
        blob = json.dumps({k: SCHEMAS.get(k) for k in used if k in SCHEMAS},
                          ensure_ascii=False)
        for name in SCHEMAS:
            if name in used:
                continue
            if ('#/components/schemas/%s"' % name) in blob:
                used.add(name)
                changed = True
    return used


def build(version):
    """构建期：由 ROUTE_SPECS 生成完整 OpenAPI 文档。"""
    _validate_specs(routes.ROUTE_SPECS)
    doc_paths = {}
    for spec in routes.ROUTE_SPECS:
        method = spec["m"].lower()
        template = spec["t"]
        required_q = set(spec.get("qreq") or [])
        params = [_param(name, "path", "string", "路径参数 " + name)
                  for name in _PLACEHOLDER.findall(template)]
        for item in spec.get("q") or []:
            params.append(_param(item[0], "query", item[1], item[2],
                                 required=item[0] in required_q))
        # 2.1.24 §1.3：可选请求头（X-Update-Expected）。只进契约文档，不进运行期白名单——
        # 未声明的头本来就不会被 handler 读取，多声明一个头不影响任何既有调用。
        for item in spec.get("headers") or []:
            params.append(_param(item[0], "header", item[1], item[2],
                                 required=bool(item[3]) if len(item) > 3 else False))
        status = STATUS_DEFAULT.get((spec["m"], template), 200)
        responses = {}
        if spec.get("raw"):
            if spec["t"] == "/health":
                # 2.0.10 / §2.5：裸 JSON，固定 200，字段固定两键
                responses[str(status)] = {
                    "description": "裸 JSON 探活（不带信封）",
                    "content": {"application/json": {
                        "schema": _obj({"ok": _s("boolean", enum=[True]),
                                        "version": _s("string")}, ["ok", "version"]),
                        "example": {"ok": True, "version": version}}}}
            else:
                responses[str(status)] = {
                    "description": "裸 JSON（不带信封）",
                    "content": {"application/json": {"schema": {"type": "object"}}}}
        else:
            ok_schema = _ok_envelope_for(spec.get("data"))
            responses[str(status)] = {"description": "成功信封",
                                      "content": {"application/json":
                                                  {"schema": ok_schema}}}
            if status != 200:
                responses["200"] = {"description": "幂等重放（同 operationId 同载荷）",
                                    "content": {"application/json":
                                                {"schema": ok_schema}}}
        for code, name in ERROR_STATUSES:
            responses.setdefault(str(code), {
                "description": name,
                "content": {"application/json":
                            {"schema": _ref("ErrorEnvelope")}}})
        # 2.1.20：路由级 errors 声明覆盖同状态码的通用描述，附 details 与示例。
        # 只补契约文档，不改变运行行为（错误仍由 events.py 抛出）。
        for code, name, desc, example in spec.get("errors") or []:
            responses[str(code)] = {
                "description": "%s：%s" % (name, desc),
                "content": {"application/json": {
                    "schema": _ref("ErrorEnvelope"),
                    "example": {"ok": False,
                                "error": {"code": name, "message": desc,
                                          "details": example}}}}}
        operation = {"operationId": spec["h"], "summary": spec["sum"],
                     "tags": [spec.get("cap") or "core"], "responses": responses}
        if params:
            operation["parameters"] = params
        if spec.get("body"):
            operation["requestBody"] = {"required": True,
                                        "content": {"application/json":
                                                    {"schema": _body_schema(spec)}}}
        if spec["auth"] == "session":
            operation["security"] = [{"WbSession": []}]
        elif spec["auth"] == "owner":
            operation["security"] = [{"WbSession": [], "WatchdogOwner": []}]
        else:
            operation["security"] = []
        doc_paths.setdefault(template, {})[method] = operation

    used = _used_components()
    schemas_out = {}
    for name in ["OkEnvelope", "ErrorEnvelope", "Error"] + sorted(used):
        if name in SCHEMAS and name not in schemas_out:
            schemas_out[name] = SCHEMAS[name]

    return {
        "openapi": "3.1.0",
        "info": {"title": API_TITLE, "version": version, "description": API_DESCRIPTION},
        "servers": [{"url": "http://127.0.0.1:{port}", "description": "本机回环"}],
        "paths": doc_paths,
        "components": {
            "securitySchemes": {
                "WbSession": {"type": "apiKey", "in": "header", "name": "X-Wb-Session-Id",
                              "description": "调用方会话标识（非空字符串）。只用来区分调用方，"
                                             "不是身份认证，不做校验。"},
                "WatchdogOwner": {"type": "apiKey", "in": "header",
                                  "name": "X-Watchdog-Owner",
                                  "description": "数据目录 owner.key 的一行内容"},
            },
            "schemas": schemas_out,
        },
    }


def asset_path():
    return os.path.join(paths.resource_dir(), "assets", "openapi.json")


def write_document(path, version):
    doc = build(version)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(doc, fh, ensure_ascii=False, indent=2, sort_keys=False)
        fh.write("\n")
    os.replace(tmp, path)
    return path


def _expected_operations():
    return set((spec["m"].lower(), spec["t"]) for spec in routes.ROUTE_SPECS)


def document(_version=None):
    """运行期：读包内静态契约并校验与本版注册完全一致。"""
    path = asset_path()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        raise errors.AppError(503, "CONTRACT_UNAVAILABLE", "契约文件缺失或损坏",
                              details={"path": "assets/openapi.json"})
    if not isinstance(doc, dict):
        raise errors.AppError(503, "CONTRACT_UNAVAILABLE", "契约文件格式非法")
    actual = set()
    for template, item in (doc.get("paths") or {}).items():
        if not isinstance(item, dict):
            continue
        for method in item:
            actual.add((str(method).lower(), template))
    expected = _expected_operations()
    extra = sorted("%s %s" % (m, t) for m, t in actual - expected)
    missing = sorted("%s %s" % (m, t) for m, t in expected - actual)
    if extra or missing:
        raise errors.AppError(503, "CONTRACT_UNAVAILABLE",
                              "契约与本版注册不一致，构建未同步",
                              details={"extra": extra[:20], "missing": missing[:20]})
    return doc
