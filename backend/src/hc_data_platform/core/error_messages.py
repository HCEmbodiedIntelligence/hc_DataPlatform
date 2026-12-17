"""User-facing Chinese error localization for HTTP and domain ProblemDetails responses."""

from __future__ import annotations

import re

from hc_data_platform.core.errors import ProblemDetails

_HAS_CJK = re.compile(r"[\u4e00-\u9fff]")
_LEAK_PATTERNS = re.compile(
    r'(Traceback|File "|psycopg|asyncpg|SELECT\s+.+FROM|INSERT\s+INTO|'
    r"UPDATE\s+.+SET|DELETE\s+FROM|TypeError:|ValueError:|KeyError:|AttributeError:|"
    r"RuntimeError:|Exception:|Error:)",
    re.IGNORECASE,
)

SAFE_SERVER_ERROR_TITLE = "服务暂时不可用"
SAFE_SERVER_ERROR_DETAIL = "服务暂时无法完成当前请求，请稍后重试；如持续出现请联系管理员。"
SAFE_MAINTENANCE_TITLE = "系统维护中"
SAFE_MAINTENANCE_DETAIL = "系统正在维护中，当前为只读模式，请待维护结束后再操作。"
SAFE_NOT_READY_TITLE = "服务暂不可用"
SAFE_NOT_READY_DETAIL = "平台依赖服务尚未就绪，请稍后刷新页面重试；如持续异常请联系管理员。"
SAFE_VALIDATION_TITLE = "请求参数校验失败"
SAFE_VALIDATION_DETAIL = "提交的参数格式或内容不符合要求，请核对填写项后重试。"

# Safe 502/503 product error codes permitted to surface their specific Chinese explanation.
SAFE_5XX_PRODUCT_CODES: dict[str, tuple[str, str]] = {
    "PLATFORM_LOG_BACKEND_UNAVAILABLE": (
        "运行日志服务暂不可用",
        "集中运行日志查询服务暂不可用，请稍后重试或联系管理员检查日志服务。",
    ),
    "PLATFORM_LOG_BACKEND_CONTRACT_INVALID": (
        "运行日志服务返回异常",
        "集中运行日志服务返回格式异常，请稍后重试或联系管理员检查日志服务配置。",
    ),
    "PLATFORM_LOG_QUERY_UNAVAILABLE": (
        "运行日志服务未配置",
        "当前环境尚未配置集中运行日志服务，请联系管理员完成配置后再查询。",
    ),
    "PLATFORM_LOG_NOT_CONFIGURED": (
        "运行日志服务未配置",
        "当前环境尚未配置集中运行日志服务，请联系管理员完成配置后再查询。",
    ),
}

CODE_MESSAGES: dict[str, tuple[str, str]] = {
    # Auth, session & scope
    "AUTHENTICATION_REQUIRED": ("未登录或登录已失效", "请先登录后再继续操作。"),
    "AUTHENTICATION_INVALID": ("身份凭证无效", "当前登录凭证无效或已过期，请重新登录。"),
    "AUTHENTICATION_UNAVAILABLE": ("认证服务暂不可用", "登录认证服务暂时不可用，请稍后重试。"),
    "INVALID_CREDENTIALS": ("账号或密码错误", "用户名或密码不正确，请核对后重试。"),
    "SESSION_EXPIRED": ("登录已过期", "当前会话已过期，请重新登录后再试。"),
    "FORBIDDEN": ("无操作权限", "当前账号没有执行该操作的权限，请联系管理员授权。"),
    "PERMISSION_DENIED": ("无操作权限", "当前账号没有执行该操作的权限，请联系管理员授权。"),
    "CAPABILITY_REQUIRED": ("无操作权限", "当前账号缺少执行该操作所需的权限，请联系管理员授权。"),
    "PLATFORM_CAPABILITY_REQUIRED": ("无平台管理权限", "当前账号缺少执行该平台运维操作的权限，请联系管理员授权。"),
    "SCOPE_DENIED": ("无权访问当前项目或区域", "当前账号未被授权访问所选项目或区域，请切换作用域或联系管理员。"),
    "ORGANIZATION_SCOPE_DENIED": ("无权访问当前组织", "当前所选组织与该项目未建立关联或您无权访问，请核对组织选择后重试。"),
    "ORGANIZATION_SCOPE_REQUIRED": ("缺少组织信息", "请先选择所属组织后再执行该操作。"),
    "DASHBOARD_PRINCIPAL_SCOPE_DENIED": ("无权查看该看板数据", "当前账号未被授权查看所选项目或区域的工作台数据，请联系管理员核对权限。"),
    # Validation & contracts
    "REQUEST_VALIDATION_FAILED": (SAFE_VALIDATION_TITLE, SAFE_VALIDATION_DETAIL),
    "MANIFEST_INVALID": ("上传清单格式有误", "上传清单格式或字段值不符合要求，请核对清单文件后重试。"),
    "PLATFORM_LOG_TIME_WINDOW_INVALID": ("日志查询时间范围无效", "开始时间须早于结束时间且查询跨度不能超过限制，请调整时间范围后重试。"),
    "PLATFORM_LOG_LIMIT_INVALID": ("日志查询条数无效", "日志返回条数超出允许范围，请调整后重试。"),
    # Concurrency, idempotency & conflicts
    "ETAG_MISMATCH": ("数据已被其他人更新", "当前记录在您打开后已被修改，请刷新页面获取最新内容后再试。"),
    "PRECONDITION_FAILED": ("操作前提未满足", "当前记录状态或版本已发生变化，请刷新页面确认最新状态后再试。"),
    "IDEMPOTENCY_CONFLICT": ("重复提交冲突", "相同的请求编号已用于其他参数提交，请刷新页面或重新发起操作。"),
    "PLATFORM_MAINTENANCE_FENCING_TOKEN_STALE": ("维护状态已变更", "当前维护操作与最新状态不一致，请刷新维护控制台后再试。"),
    "PLATFORM_MAINTENANCE": (SAFE_MAINTENANCE_TITLE, SAFE_MAINTENANCE_DETAIL),
    # Not found & availability
    "MANUAL_ISSUE_NOT_FOUND": ("问题记录不存在", "未在当前项目和区域内找到该问题记录，请刷新列表后确认。"),
    "PLATFORM_MAINTENANCE_OPERATION_NOT_FOUND": ("维护操作不存在", "未在当前环境中找到该维护操作记录，请刷新列表后确认。"),
    "FEATURE_UNAVAILABLE": ("当前版本暂不支持此功能", "该功能在当前运行环境中暂未开放，请联系管理员确认配置。"),
    "RATE_LIMITED": ("操作过于频繁", "当前请求过于频繁，请稍等片刻后再试。"),
    "INTERNAL_SERVER_ERROR": (SAFE_SERVER_ERROR_TITLE, SAFE_SERVER_ERROR_DETAIL),
    **SAFE_5XX_PRODUCT_CODES,
}

STATUS_MESSAGES: dict[int, tuple[str, str]] = {
    400: ("请求参数有误", "提交的请求内容格式有误，请核对填写项后重试。"),
    401: ("未登录或登录已失效", "当前未登录或登录状态已过期，请重新登录后再试。"),
    403: ("无操作权限", "您没有执行该操作或访问当前资源的权限，请联系管理员授权。"),
    404: ("目标资源不存在", "未找到请求的数据或页面记录，请刷新列表确认是否已被删除或移动。"),
    405: ("不支持的请求方式", "当前操作方式不受支持，请刷新页面后重试。"),
    408: ("请求处理超时", "服务器等待请求超时，请检查网络状况后重试。"),
    409: ("资源状态冲突", "当前资源状态与操作要求冲突或已被他人修改，请刷新页面核对最新状态后再试。"),
    410: ("资源已不可用", "所请求的资源已被移除或归档，请刷新页面后再试。"),
    412: ("数据版本校验失败", "数据在您编辑期间已被更新，请刷新页面获取最新版本后再操作。"),
    413: ("请求内容过大", "上传或提交的数据超出单次限制，请缩小文件或分批提交后重试。"),
    415: ("不支持的数据格式", "提交的文件或请求格式不受支持，请检查文件类型后重试。"),
    422: (SAFE_VALIDATION_TITLE, SAFE_VALIDATION_DETAIL),
    428: ("缺少必要的前置校验", "请先刷新页面获取最新状态标识（如版本校验头）后再提交。"),
    429: ("请求过于频繁", "当前操作过于频繁，请稍候片刻再重试。"),
    500: (SAFE_SERVER_ERROR_TITLE, SAFE_SERVER_ERROR_DETAIL),
    501: ("功能暂未开放", "该功能在当前环境中暂未开放，请留意版本说明或联系管理员。"),
    502: ("下游服务响应异常", "关联服务暂时返回异常，请稍后重试；如持续出现请联系管理员。"),
    503: ("服务暂不可用", "服务暂时不可用或正在维护中，请稍后重试。"),
    504: ("服务响应超时", "下游服务处理超时，请稍后重试。"),
}

_SUFFIX_FALLBACKS: tuple[tuple[tuple[str, ...], tuple[str, str]], ...] = (
    (("_NOT_FOUND",), ("目标记录不存在", "未在当前项目或作用域内找到对应记录，请刷新列表后确认。")),
    (("_DENIED", "_FORBIDDEN", "_UNAUTHORIZED"), ("无权执行该操作", "当前账号没有执行该操作的权限或无权访问所选作用域，请联系管理员。")),
    (("_EXPIRED",), ("状态已过期", "当前凭证或链接已过期，请重新登录或刷新后重试。")),
    (("_STALE", "_MISMATCH", "_CONFLICT", "_ALREADY_EXISTS"), ("状态冲突或数据已变更", "当前记录与最新状态不一致或已存在冲突记录，请刷新页面核对后再试。")),
    (("_LOCKED", "_IN_USE", "_BUSY"), ("资源正在使用中", "目标资源当前正被其他任务占用或已锁定，请等待完成后再试。")),
    (("_TERMINAL", "_CLOSED", "_DISCARDED"), ("当前状态不可操作", "该记录已处于终态或已作废，无法继续执行此操作。")),
    (("_INVALID", "_REQUIRED", "_MISSING"), ("参数或格式不符合要求", "提交的参数、文件格式或必填项不符合要求，请核对后重试。")),
    (("_UNAVAILABLE", "_NOT_CONFIGURED"), ("关联服务暂不可用", "当前操作依赖的服务暂未就绪或未配置，请稍后重试或联系管理员。")),
    (("_TIMEOUT",), ("处理超时", "请求处理超时，请稍后重试。")),
    (("_TOO_LARGE", "_LIMIT_EXCEEDED", "_EXCEEDED"), ("超出数量或大小限制", "操作规模或文件大小超出平台限制，请分批或缩减后重试。")),
)


def has_chinese(text: str | None) -> bool:
    return bool(text and _HAS_CJK.search(text))


def looks_unsafe_error_text(text: str | None) -> bool:
    return bool(text and _LEAK_PATTERNS.search(text))


def safe_http_status_title(status: int) -> str:
    pair = STATUS_MESSAGES.get(status)
    return pair[0] if pair is not None else "请求处理失败"


def safe_http_status_detail(status: int) -> str:
    pair = STATUS_MESSAGES.get(status)
    return pair[1] if pair is not None else "请求未成功完成，请核对操作内容后重试。"


def _fallback_for(code: str, status: int) -> tuple[str, str]:
    mapped = CODE_MESSAGES.get(code)
    if mapped is not None:
        return mapped
    for suffixes, pair in _SUFFIX_FALLBACKS:
        if any(code.endswith(suffix) for suffix in suffixes):
            return pair
    return STATUS_MESSAGES.get(status, (SAFE_SERVER_ERROR_TITLE, SAFE_SERVER_ERROR_DETAIL))


def localize_problem(problem: ProblemDetails) -> ProblemDetails:
    """Ensure user-facing title and detail are clear Chinese without mutating code or status."""
    fallback_title, fallback_detail = _fallback_for(problem.code, problem.status)

    detail_ok = has_chinese(problem.detail) and not looks_unsafe_error_text(problem.detail)
    new_detail = problem.detail if detail_ok else fallback_detail

    title_ok = has_chinese(problem.title) and not looks_unsafe_error_text(problem.title)
    new_title = problem.title if title_ok else fallback_title

    if new_title == problem.title and new_detail == problem.detail:
        return problem
    return problem.model_copy(update={"title": new_title, "detail": new_detail})
