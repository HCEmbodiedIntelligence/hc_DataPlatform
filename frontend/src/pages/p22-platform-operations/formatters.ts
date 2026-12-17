import type {
  PlatformLogEvent,
  PlatformLogFilters,
  PlatformOperationsBackup,
  PlatformOperationsNode,
  PlatformReleaseHistory,
} from "../../features/platform-operations/api";

export const serviceOptions = [
  { value: "", label: "全部服务" },
  { value: "hc-data-platform-api", label: "API" },
  { value: "hc-data-platform-worker", label: "主任务 Worker" },
  { value: "hc-data-platform-media-worker", label: "媒体 Worker" },
  { value: "hc-data-platform-frontend", label: "前端" },
  { value: "hc-data-platform-gateway", label: "网关" },
] as const;

export const severityOptions = [
  { value: "", label: "全部级别" },
  ...["TRACE", "DEBUG", "INFO", "WARN", "ERROR", "FATAL"].map((value) => ({
    value,
    label: value,
  })),
] as const;

export const correlationOptions = [
  { value: "requestId", label: "请求 ID" },
  { value: "operationId", label: "操作 ID" },
  { value: "workflowId", label: "工作流 ID" },
] as const;

export type CorrelationKind = (typeof correlationOptions)[number]["value"];
export type LogFilterForm = Readonly<{
  occurredFrom: string;
  occurredTo: string;
  service: string;
  severity: string;
  eventCode: string;
  correlationKind: CorrelationKind;
  correlationValue: string;
}>;

export const preflightLabels = {
  RELEASE_IDENTITY: "版本身份",
  NODE_CONVERGENCE: "节点收敛",
  NODE_READINESS: "运行就绪",
  CONFIG_CONVERGENCE: "配置一致",
  VERIFIED_BACKUP: "可恢复备份",
  VERIFIED_RESTORE: "恢复演练",
  CENTRAL_LOG_SEARCH: "日志可检索",
} as const;

export const roleLabels: Readonly<
  Record<PlatformOperationsNode["role"], string>
> = {
  frontend: "前端",
  api: "API",
  worker: "主任务 Worker",
  "media-worker": "媒体 Worker",
  "maintenance-controller": "维护控制器",
};

export const serviceLabels: Readonly<
  Record<PlatformLogEvent["service"], string>
> = {
  "hc-data-platform-api": "API",
  "hc-data-platform-worker": "主任务 Worker",
  "hc-data-platform-media-worker": "媒体 Worker",
  "hc-data-platform-frontend": "前端",
  "hc-data-platform-gateway": "网关",
};

export const stableScopeId =
  /^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,126}[A-Za-z0-9])?$/u;

export function localInputValue(date: Date): string {
  const offset = date.getTimezoneOffset() * 60_000;
  return new Date(date.getTime() - offset).toISOString().slice(0, 16);
}

export function defaultLogFilterForm(): LogFilterForm {
  const occurredTo = new Date();
  return {
    occurredFrom: localInputValue(new Date(occurredTo.getTime() - 60 * 60_000)),
    occurredTo: localInputValue(occurredTo),
    service: "",
    severity: "",
    eventCode: "",
    correlationKind: "requestId",
    correlationValue: "",
  };
}

export function toLogFilters(form: LogFilterForm): PlatformLogFilters {
  const correlationValue = form.correlationValue.trim();
  return {
    occurredFrom: new Date(form.occurredFrom).toISOString(),
    occurredTo: new Date(form.occurredTo).toISOString(),
    ...(form.service
      ? { service: form.service as PlatformLogEvent["service"] }
      : {}),
    ...(form.severity
      ? { severity: form.severity as PlatformLogEvent["severity"] }
      : {}),
    ...(form.eventCode.trim() ? { eventCode: form.eventCode.trim() } : {}),
    ...(correlationValue ? { [form.correlationKind]: correlationValue } : {}),
    limit: 100,
  };
}

export function formatInstant(value: string): string {
  return new Intl.DateTimeFormat("zh-CN", {
    dateStyle: "medium",
    timeStyle: "medium",
    hour12: false,
  }).format(new Date(value));
}

export function shortDigest(value: string): string {
  if (value === "unreleased") return "当前开发版";
  const digest = value.replace(/^sha256:/u, "");
  return `${digest.slice(0, 12)}…${digest.slice(-6)}`;
}

export function shortReference(value: string): string {
  return `…${value.slice(-10)}`;
}

export function statusTone(status: PlatformOperationsBackup["status"]) {
  if (status === "INTEGRITY_VERIFIED" || status === "RESTORE_VERIFIED")
    return "success";
  if (status === "FAILED" || status === "CORRUPT") return "danger";
  if (status === "EXPIRED") return "neutral";
  return "info";
}

export function severityTone(severity: PlatformLogEvent["severity"]) {
  if (severity === "ERROR" || severity === "FATAL") return "danger";
  if (severity === "WARN") return "warning";
  if (severity === "INFO") return "info";
  return "neutral";
}

export function releaseTone(
  state: PlatformReleaseHistory["items"][number]["state"],
) {
  if (state === "COMPLETED" || state === "APPROVED") return "success";
  if (
    state === "FAILED" ||
    state === "ROLLED_BACK" ||
    state === "PREFLIGHT_BLOCKED"
  )
    return "danger";
  if (state === "AWAITING_APPROVAL" || state === "CONTRACT_PENDING")
    return "warning";
  return "info";
}

export const preflightReasonLabels: Readonly<Record<string, string>> = {
  RELEASE_IDENTITY_VERIFIED: "版本清单与镜像签名已校验",
  RELEASE_IDENTITY_UNVERIFIED: "未检测到发布清单（单机 / DSW 运行模式正常现象）",
  REQUIRED_ROLES_CONVERGED: "核心角色进程已收敛至同一版本",
  REQUIRED_ROLES_NOT_CONVERGED: "集群角色心跳未齐（单机 / DSW 不要求多节点）",
  ACTIVE_NODES_READY: "在线服务节点均就绪",
  ACTIVE_NODES_NOT_READY: "部分实例未就绪或心跳过期",
  CONFIG_REVISION_CONVERGED: "运行时配置修订已同步一致",
  CONFIG_REVISION_DIVERGED: "部分节点配置修订尚未同步",
  CURRENT_RELEASE_BACKUP_VERIFIED: "当前版本已完成校验备份",
  CURRENT_RELEASE_BACKUP_MISSING: "暂无当前版本自动集群备份（单机仅影响自动升级）",
  CURRENT_RELEASE_RESTORE_VERIFIED: "当前版本已通过恢复演练验证",
  CURRENT_RELEASE_RESTORE_EVIDENCE_MISSING: "暂无当前版本自动恢复演练凭证（单机可忽略）",
  CENTRAL_LOG_SEARCH_CONFIGURED: "集中日志检索已接入",
  CENTRAL_LOG_SEARCH_UNAVAILABLE: "未接入集中日志索引（单机仍可查看本地日志）",
};

export function formatPreflightReason(reasonCode: string): string {
  return (
    preflightReasonLabels[reasonCode] ?? reasonCode.replaceAll("_", " ")
  );
}
