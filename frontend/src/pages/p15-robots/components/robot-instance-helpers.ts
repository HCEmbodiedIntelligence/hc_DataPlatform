import type { RobotLifecycle } from "../../../entities/robot";
import { isDomainError } from "../../../shared/api/domain-error";

export const lifecycleLabels: Readonly<Record<RobotLifecycle, string>> = {
  DRAFT: "草稿",
  ACTIVE: "已启用",
  MAINTENANCE: "维护中",
  DISABLED: "已停用",
  RETIRED: "已退役",
  UNKNOWN: "未知",
};

export const lifecycleTransitions: Readonly<
  Record<
    RobotLifecycle,
    readonly Exclude<RobotLifecycle, "DRAFT" | "UNKNOWN">[]
  >
> = {
  DRAFT: ["ACTIVE", "RETIRED"],
  ACTIVE: ["MAINTENANCE", "DISABLED", "RETIRED"],
  MAINTENANCE: ["ACTIVE", "DISABLED", "RETIRED"],
  DISABLED: ["ACTIVE", "RETIRED"],
  RETIRED: [],
  UNKNOWN: [],
};

export function operationError(error: unknown): string | null {
  if (!error) return null;
  if (isDomainError(error)) {
    const message =
      error.problemCode === "ROBOT_SERIAL_CONFLICT"
        ? "该序列号已对应另一台机器人，请查看并关联已有实例。"
        : error.message;
    return error.requestId ? `${message} 请求 ID：${error.requestId}` : message;
  }
  return error instanceof Error ? error.message : "操作未完成，请稍后重试。";
}

export function modelLabel(
  versionId: string | null,
  versions: ReadonlyMap<string, string>,
): string {
  if (!versionId) return "未绑定";
  return versions.get(versionId) ?? versionId;
}
