# -*- coding: utf-8 -*-
# 管什么：统一的错误码枚举与本进程异常类型 AppError（携带 http 状态、code、details）。
# 不管什么：不做 HTTP 渲染、不写日志、不判断上游语义。
"""错误码与异常。码值即 HTTP 契约里的 error.code，原样向上透传。"""

from __future__ import annotations


class AppError(Exception):
    """业务错误：http 状态 + 稳定错误码 + 可选 details。"""

    def __init__(self, http: int, code: str, message: str, details=None):
        super().__init__(message)
        self.http = int(http)
        self.code = code
        self.message = message
        self.details = details if details is not None else {}

    def to_body(self, request_id: str | None = None) -> dict:
        """错误信封。

        2.0.10：新增顶层 traceId（HTTP 调用追踪值），与顶层 requestId 同值；
        requestId 原样保留作为兼容别名（反馈 WDS-01）。
        """
        body = {"ok": False, "error": {"code": self.code, "message": self.message}}
        if self.details:
            body["error"]["details"] = self.details
        if request_id:
            body["requestId"] = request_id
            body["traceId"] = request_id
        return body


# 400
INVALID_REQUEST = "INVALID_REQUEST"
# 401 / 403
CLIENT_AUTH_REQUIRED = "CLIENT_AUTH_REQUIRED"
ACCESS_DENIED = "ACCESS_DENIED"
# 404
REQUEST_NOT_FOUND = "REQUEST_NOT_FOUND"
LEASE_NOT_FOUND = "LEASE_NOT_FOUND"
SESSION_NOT_FOUND = "SESSION_NOT_FOUND"
WORKSPACE_GONE = "WORKSPACE_GONE"
# 409
SESSION_BUSY = "SESSION_BUSY"
STALE_GENERATION = "STALE_GENERATION"
IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
CONFIG_CONFLICT = "CONFIG_CONFLICT"
CLAIM_EXPIRED = "CLAIM_EXPIRED"
CREATE_IN_PROGRESS = "CREATE_IN_PROGRESS"
CREATE_RESULT_UNKNOWN = "CREATE_RESULT_UNKNOWN"
# 2.1.22 恢复链：通知尚未到终态
NOTIFICATION_NOT_READY = "NOTIFICATION_NOT_READY"
# 410
LEGACY_ENDPOINT_RETIRED = "LEGACY_ENDPOINT_RETIRED"
# 502
DSH_REJECTED = "DSH_REJECTED"
DSH_PROTOCOL_UNSUPPORTED = "DSH_PROTOCOL_UNSUPPORTED"
DSH_PROTOCOL_ERROR = "DSH_PROTOCOL_ERROR"
# 503
DSH_OFFLINE = "DSH_OFFLINE"
DSH_AUTH_REQUIRED = "DSH_AUTH_REQUIRED"
DSH_UNCONFIGURED = "DSH_UNCONFIGURED"
STORE_UNAVAILABLE = "STORE_UNAVAILABLE"
# 504
DELIVERY_UNKNOWN = "DELIVERY_UNKNOWN"
# 2.1.22：登记后未开始投递即重启，明确失败原因（不自动重发）
DELIVERY_NOT_STARTED = "DELIVERY_NOT_STARTED"
CREATE_RESULT_UNKNOWN_504 = "CREATE_RESULT_UNKNOWN"

# 2.0.7 新增码（接口与日志）
STALE_TURN = "STALE_TURN"
SESSION_NOT_ATTACHED = "SESSION_NOT_ATTACHED"
STALE_INSTANCE = "STALE_INSTANCE"
CONTROL_BUSY = "CONTROL_BUSY"
COMMAND_RESULT_UNKNOWN = "COMMAND_RESULT_UNKNOWN"
CAPABILITY_UNAVAILABLE = "CAPABILITY_UNAVAILABLE"
CONTRACT_UNAVAILABLE = "CONTRACT_UNAVAILABLE"
INVALID_CURSOR = "INVALID_CURSOR"
INVALID_FILTER = "INVALID_FILTER"
LOG_CURSOR_EXPIRED = "LOG_CURSOR_EXPIRED"
SELFTEST_BUSY = "SELFTEST_BUSY"
RATE_LIMITED = "RATE_LIMITED"
PAYLOAD_TOO_LARGE = "PAYLOAD_TOO_LARGE"
UNKNOWN_ROUTE = "UNKNOWN_ROUTE"
INTERNAL_ERROR = "INTERNAL_ERROR"
DIAGNOSTIC_UNAVAILABLE = "DIAGNOSTIC_UNAVAILABLE"

# 2.0.9 新增码（契约 / 错误入口 / 提示词）
ROUTE_NOT_FOUND = "ROUTE_NOT_FOUND"       # 404 未知路径
METHOD_NOT_ALLOWED = "METHOD_NOT_ALLOWED"  # 405 已知路径、方法不对
UNKNOWN_PARAMETER = "UNKNOWN_PARAMETER"   # 400 未知字段/查询参数
PROMPT_UNAVAILABLE = "PROMPT_UNAVAILABLE"  # 503 随包教材缺失或不可读
# 2.1.0 新增码
EVENT_TOO_LARGE = "EVENT_TOO_LARGE"        # 413 单条事件超过 maxBytes
UPDATE_CHECK_UNAVAILABLE = "UPDATE_CHECK_UNAVAILABLE"   # 503 更新检查网络不可达
UPDATE_MANIFEST_INVALID = "UPDATE_MANIFEST_INVALID"     # 502 清单/签名/域名/格式错误
# 2.1.9 运行根安全护栏（方案 §3）
UNSAFE_RUN_ROOT = "UNSAFE_RUN_ROOT"           # 409 候选根是盘符根/用户根/工作区根
VERSION_EXE_MISSING = "VERSION_EXE_MISSING"   # 409 有版本目录但里面没有可执行文件
NO_INSTALLED_VERSION = "NO_INSTALLED_VERSION" # 409 根下没有任何版本目录
BACKUP_FAILED = "BACKUP_FAILED"            # 500 备份复制失败
TARGET_AMBIGUOUS = "TARGET_AMBIGUOUS"      # 409 标题命中多个目标
TARGET_NOT_FOUND = "TARGET_NOT_FOUND"      # 404 标题无命中
OUTCOME_INVALID = "OUTCOME_INVALID"       # 500 兜底：落库的 outcome 不在枚举内

# 2.0.8 新增码（模型目录 / 角色 / 建会话选型）
INVALID_ROLE = "INVALID_ROLE"
INVALID_SELECTION = "INVALID_SELECTION"
ROLE_UNCONFIGURED = "ROLE_UNCONFIGURED"
SELECT_REJECTED = "SELECT_REJECTED"
SELECT_RESULT_UNKNOWN = "SELECT_RESULT_UNKNOWN"
SESSION_PREPARING = "SESSION_PREPARING"
FIRST_SEND_REQUIRED = "FIRST_SEND_REQUIRED"
CATALOG_UNAVAILABLE = "CATALOG_UNAVAILABLE"


def invalid(message: str, **details) -> AppError:
    return AppError(400, INVALID_REQUEST, message, details or None)


def conflict(code: str, message: str, **details) -> AppError:
    return AppError(409, code, message, details or None)
