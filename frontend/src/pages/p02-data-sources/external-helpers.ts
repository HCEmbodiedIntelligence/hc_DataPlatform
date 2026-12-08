import { isDomainError } from "../../shared/api/domain-error";
import type { DangerConflict, PageStateKind } from "../../shared/ui";
import type { RobotProvisioningPhase } from "./components/SourceEditorDialog";
import type { DataSourcesSearch } from "./query-codec";

export interface FilterDraft {
  readonly q: string;
  readonly sourceType: string;
  readonly administrativeState: string;
  readonly connectivity: string;
  readonly credentialState: string;
  readonly sort: DataSourcesSearch["sort"];
  readonly limit: DataSourcesSearch["limit"];
}

export interface ProvisionedRobotAttempt {
  readonly signature: string;
  readonly robotId: string;
  readonly robotEtag: string;
  readonly boundModelVersionId: string | null;
}

export function filterDraft(search: DataSourcesSearch): FilterDraft {
  return {
    q: search.q ?? "",
    sourceType: search.sourceType[0] ?? "",
    administrativeState: search.administrativeState[0] ?? "",
    connectivity: search.connectivity[0] ?? "",
    credentialState: search.credentialState[0] ?? "",
    sort: search.sort,
    limit: search.limit,
  };
}

export function stateFromError(error: unknown): PageStateKind {
  if (!isDomainError(error)) return "contract-mismatch";
  switch (error.code) {
    case "FORBIDDEN":
    case "UNAUTHENTICATED":
      return "forbidden";
    case "NOT_FOUND":
      return "not-found";
    case "GONE":
      return "gone";
    case "VERSION_CONFLICT":
    case "PRECONDITION_FAILED":
      return "conflict";
    case "RATE_LIMITED":
      return "rate-limited";
    case "NETWORK_ERROR":
      return "offline";
    case "CONTRACT_MISMATCH":
      return "contract-mismatch";
    default:
      return "error";
  }
}

export function listState(
  query: {
    readonly isPending: boolean;
    readonly isError: boolean;
    readonly isFetching: boolean;
    readonly error: unknown;
    readonly data?: { readonly items: readonly unknown[] };
  },
  filtered: boolean,
): PageStateKind | "ready" {
  if (query.isPending) return "loading";
  if (query.isError) return stateFromError(query.error);
  if (query.data?.items.length === 0)
    return filtered ? "filtered-empty" : "empty";
  return query.isFetching ? "refreshing" : "ready";
}

export function requestId(error: unknown): string | null {
  return isDomainError(error) ? error.requestId : null;
}

export function safeOperationError(error: unknown): string | null {
  if (!error) return null;
  if (!isDomainError(error)) return "操作未完成；服务端事实没有被乐观推进。";
  const message =
    error.code === "VERSION_CONFLICT" || error.code === "PRECONDITION_FAILED"
      ? "资源版本已变化，请重新加载后再提交。"
      : error.code === "FORBIDDEN" || error.code === "UNAUTHENTICATED"
        ? "当前授权不允许执行此操作。"
        : error.code === "VALIDATION_ERROR"
          ? "输入未通过服务端校验，请核对后重试。"
          : "操作未完成；服务端事实没有被乐观推进。";
  return error.requestId ? `${message} 请求 ID：${error.requestId}` : message;
}

export function provisioningErrorMessage(
  error: unknown,
  phase: RobotProvisioningPhase,
  robotId?: string,
): string {
  const phaseLabel =
    phase === "instance"
      ? "创建机器人实例"
      : phase === "model"
        ? "绑定机器人模型"
        : "创建机器人数据源";
  const detail = isDomainError(error)
    ? error.problemCode === "ROBOT_SERIAL_CONFLICT"
      ? "该真实机器人序列号已存在，请选择并关联已有实例。"
      : error.message
    : error instanceof Error && error.message.trim()
      ? error.message
      : "服务暂时不可用。";
  const request =
    isDomainError(error) && error.requestId
      ? ` 请求 ID：${error.requestId}`
      : "";
  const recovery = robotId
    ? `机器人实例 ${robotId} 已保留；再次提交会继续使用该实例，也可以改为“选择已有实例”后重试。`
    : "请检查输入后重试，系统没有创建数据源。";
  return `${phaseLabel}未完成：${detail}${request} ${recovery}`;
}

export function conflictFrom(error: unknown): DangerConflict | null {
  if (!isDomainError(error)) return null;
  if (error.httpStatus === 409 || error.code === "VERSION_CONFLICT") {
    return { status: 409, code: error.code };
  }
  if (error.httpStatus === 412 || error.code === "PRECONDITION_FAILED") {
    return { status: 412, code: error.code };
  }
  return null;
}

export function sourceSummaryValue(
  value: string | undefined,
  state: "ready" | "loading" | "error" | "unknown",
) {
  if (state === "loading") return "加载中";
  if (state === "error") return "暂不可用";
  if (state === "unknown") return "未知";
  return value ?? "—";
}

export const sourceTypeLabels: Readonly<Record<string, string>> = {
  ROBOT: "机器人",
  EDGE_AGENT: "边缘代理",
  OSS_IMPORT: "OSS 导入",
};

export const administrativeStateLabels: Readonly<Record<string, string>> = {
  ENABLED: "已启用",
  DISABLED: "已停用",
};

export const connectivityLabels: Readonly<Record<string, string>> = {
  ONLINE: "在线",
  DEGRADED: "降级",
  OFFLINE: "离线",
  AUTH_FAILED: "认证失败",
  CONFIG_ERROR: "配置错误",
};

export const credentialStateLabels: Readonly<Record<string, string>> = {
  CONFIGURED: "凭据已配置",
  MISSING: "凭据缺失",
  ROTATION_DUE: "凭据待轮换",
  EXPIRED: "凭据已过期",
  REVOKED: "凭据已撤销",
  INVALID: "凭据无效",
};

export const sortLabels: Readonly<Record<DataSourcesSearch["sort"], string>> = {
  "updatedAt:desc": "最近更新",
  "name:asc": "按名称",
  "lastTestAt:desc": "最近测试",
};

export function compactFilterSummary(search: DataSourcesSearch): string {
  const parts = [
    search.q ? `关键词“${search.q}”` : null,
    sourceTypeLabels[search.sourceType[0] ?? ""],
    administrativeStateLabels[search.administrativeState[0] ?? ""],
    connectivityLabels[search.connectivity[0] ?? ""],
    credentialStateLabels[search.credentialState[0] ?? ""],
  ].filter((part): part is string => Boolean(part));

  if (parts.length === 0) parts.push("全部数据源");
  parts.push(sortLabels[search.sort], `${search.limit} 条/页`);
  return parts.join(" · ");
}
