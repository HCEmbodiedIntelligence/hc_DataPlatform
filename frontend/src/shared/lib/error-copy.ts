const STATUS_COPY: Readonly<Record<number, string>> = {
  400: "提交的参数格式有误，请检查后重试",
  401: "登录状态已失效，请重新登录",
  403: "当前账号没有此操作权限，请联系管理员开通",
  404: "找不到对应数据，可能已被移除，请刷新页面查看",
  409: "数据状态刚发生变化，请刷新页面后重试",
  410: "目标数据已失效或被删除，请刷新页面查看",
  412: "数据版本已更新，请刷新后核对再提交",
  413: "上传内容超出大小限制，请拆分后重试",
  422: "提交的信息未通过格式校验，请核对后重试",
  429: "操作过于频繁，请稍候再试",
  500: "服务暂时开小差，请稍后刷新重试",
  502: "服务连接异常，请稍后刷新重试",
  503: "服务正在维护或繁忙，请稍候再试",
  504: "服务响应超时，请稍后刷新重试",
};

const CODE_COPY: Readonly<Record<string, string>> = {
  VALIDATION_ERROR: "提交的信息未通过格式校验，请核对后重试",
  UNAUTHENTICATED: "登录状态已失效，请重新登录",
  FORBIDDEN: "当前账号没有此操作权限，请联系管理员开通",
  NOT_FOUND: "找不到对应数据，可能已被移除，请刷新页面查看",
  VERSION_CONFLICT: "数据状态刚发生变化，请刷新页面后重试",
  PRECONDITION_FAILED: "数据版本已更新，请刷新后核对再提交",
  GONE: "目标数据已失效或被删除，请刷新页面查看",
  RATE_LIMITED: "操作过于频繁，请稍候再试",
  SERVER_ERROR: "服务暂时开小差，请稍后刷新重试",
  NETWORK_ERROR: "网络连接异常，请检查网络后重试",
  CONTRACT_MISMATCH: "页面与服务版本不匹配，请刷新页面后重试",
  TIMEOUT: "服务响应超时，请稍后刷新重试",
  ABORTED: "请求已取消或连接中断，请重试",
  CONFLICT: "数据状态刚发生变化，请刷新页面后重试",
  SERVICE_UNAVAILABLE: "服务正在维护或繁忙，请稍候再试",
};

const CJK_CHAR = /[\u4e00-\u9fff]/u;
const TECH_LEAK =
  /(?:traceback|stack trace|\bat\s+\S+:\d+|(?:typeerror|syntaxerror|referenceerror|rangeerror):|\bhttp\s*[45]\d\d\b|failed to fetch|networkerror|err_connection|econnrefused|internal server error|unauthorized|bad gateway|service unavailable|gateway timeout)/iu;

export function sanitizeErrorText(
  raw: string | null | undefined,
  status?: number | null,
  code?: string | null,
  fallback?: string,
): string {
  const statusMsg = status != null ? STATUS_COPY[status] : undefined;
  const codeMsg = code ? CODE_COPY[code] : undefined;
  const defaultMsg =
    fallback ?? statusMsg ?? codeMsg ?? "操作未能完成，请稍后重试";

  if (typeof raw !== "string") return defaultMsg;
  const trimmed = raw.trim();
  if (!trimmed) return defaultMsg;

  // Reject stacks, HTTP xxx status leaks, and raw English-only messages.
  if (TECH_LEAK.test(trimmed) || !CJK_CHAR.test(trimmed)) {
    return defaultMsg;
  }
  return trimmed;
}

export function friendlyErrorMessage(
  error: unknown,
  fallback?: string,
): string {
  if (typeof error === "string") {
    return sanitizeErrorText(error, null, null, fallback);
  }
  if (typeof error === "object" && error !== null) {
    const candidate = error as {
      message?: unknown;
      httpStatus?: unknown;
      status?: unknown;
      code?: unknown;
    };
    const status =
      typeof candidate.httpStatus === "number"
        ? candidate.httpStatus
        : typeof candidate.status === "number"
          ? candidate.status
          : null;
    const code = typeof candidate.code === "string" ? candidate.code : null;
    const raw = typeof candidate.message === "string" ? candidate.message : null;
    return sanitizeErrorText(raw, status, code, fallback);
  }
  return sanitizeErrorText(null, null, null, fallback);
}
