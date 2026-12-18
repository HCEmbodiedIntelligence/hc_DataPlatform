import { isDomainError } from "../../shared/api/domain-error";
import type { components } from "../../shared/api/generated/platform";
import type { CursorPageInfo } from "../../shared/ui";
import { lifecycleObjectRoles, lifecyclePolicyStates } from "./query-codec";

export type LifecyclePolicy = components["schemas"]["LifecyclePolicy"];
export type LifecycleAuditEvent = components["schemas"]["LifecycleAuditEvent"];
export type LifecyclePolicyAction = components["schemas"]["LifecyclePolicyAction"];
export type LifecyclePolicyCommand = components["schemas"]["CreateLifecyclePolicy"];
export type ObjectRole = components["schemas"]["ObjectRole"];

export type ConfirmAction = Readonly<{
  kind: "enable" | "pause" | "delete";
  policy: LifecyclePolicy;
}>;

export interface PolicyFormValues extends LifecyclePolicyCommand {}

export const categoryLabels = {
  RAW: "原始采集数据",
  ANNOTATION_COMPLETE: "标注完成",
  PENDING_ANNOTATION: "待标注",
  ISSUE_DATA: "问题数据",
} as const;

export const roleLabels: Record<ObjectRole, string> = {
  RAW: "原始采集数据",
  MANIFEST: "数据清单",
  PUBLISHED_MANIFEST: "已发布数据清单",
  REBUILDABLE_DERIVATIVE: "可重建衍生物",
  OTHER: "其他",
};

export const actionLabels: Record<LifecyclePolicyAction, string> = {
  CLEAN_INVENTORY_DETAILS: "自动精简 · 容量盘点历史明细",
  CLEAN_INVENTORY_HISTORY: "自动回收 · 容量历史汇总",
  RETAIN: "保留",
  REVIEW_EXPIRATION: "到期复核",
  ARCHIVE: "归档",
  TRANSITION_TO_COLD: "迁移到冷存储",
  CLEAN_REBUILDABLE_CACHE: "清理可重建缓存",
  CLEAN_PROCESSING_CACHE: "自动回收 · 解析中间缓存",
  CLEAN_SUPERSEDED_MCAP_BATCHES: "自动回收 · 旧解析批次",
  CLEAN_RECORDING_PREVIEWS: "自动回收 · 原始录制预览",
  CLEAN_EPISODE_PREVIEWS: "自动回收 · 成片播放预览",
  CLEAN_EXPORT_ARCHIVES: "自动回收 · 数据导出包",
  CLEAN_PROCESSING_STAGING: "自动回收 · 处理暂存与源文件缓存",
  CLEAN_MEDIA_STAGING: "自动回收 · 媒体生成暂存",
  CLEAN_OSS_TEST_COPIES: "自动回收 · 接入测试副本",
};

export const stateLabels = {
  DRAFT: "草稿",
  ENABLED: "已启用",
  PAUSED: "已暂停",
} as const;

export const stateOptions = lifecyclePolicyStates.map((value) => ({
  value,
  label: value === "ALL" ? "全部状态" : stateLabels[value],
}));

export const roleOptions = lifecycleObjectRoles.map((value) => ({
  value,
  label: value === "ALL" ? "全部对象" : roleLabels[value],
}));

export const categoryOptions = Object.entries(categoryLabels).map(
  ([value, label]) => ({ value, label }),
);

export const actionOptions = Object.entries(actionLabels).map(
  ([value, label]) => ({ value, label }),
);

export const formRoleOptions = Object.entries(roleLabels).map(
  ([value, label]) => ({ value, label }),
);

export const protectedRoles = new Set<ObjectRole>([
  "RAW",
  "MANIFEST",
  "PUBLISHED_MANIFEST",
]);

export function mutationErrorMessage(error: unknown): string {
  if (!isDomainError(error)) return "操作未完成，服务端状态没有被乐观推进。";
  if (error.code === "PRECONDITION_FAILED")
    return "策略已被其他操作更新，请刷新后重试。";
  if (error.code === "VERSION_CONFLICT")
    return "策略名称、启用目标或幂等键发生冲突。";
  return error.message;
}

export function toPageInfo(
  pageInfo: components["schemas"]["PageInfo"],
): CursorPageInfo {
  return {
    hasNextPage: pageInfo.has_next_page,
    hasPreviousPage: pageInfo.has_previous_page,
    startCursor: pageInfo.start_cursor ?? null,
    endCursor: pageInfo.end_cursor ?? null,
  };
}

export function formatCleanupBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KiB`;
  if (bytes < 1024 * 1024 * 1024)
    return `${(bytes / (1024 * 1024)).toFixed(2)} MiB`;
  return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} GiB`;
}
