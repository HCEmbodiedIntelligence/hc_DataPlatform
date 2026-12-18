import { Space, Typography } from "antd";
import type {
  CollectionTask,
  CreateCollectionTask,
} from "../../../features/collection-tasks/api";
import { isDomainError } from "../../../shared/api/domain-error";
import type { CollectionTaskSearch } from "../query-codec";

export interface SaveRequest {
  readonly mode: "create" | "edit";
  readonly command: CreateCollectionTask;
  readonly taskId?: string;
  readonly etag?: string;
  readonly idempotencyKey?: string;
}

export type LifecycleAction = "close" | "cancel" | "reopen" | "delete";

export interface LifecycleTarget {
  readonly task: CollectionTask;
  readonly action: LifecycleAction;
}

export interface LifecycleRequest extends LifecycleTarget {}

export function problemDescription(error: unknown, fallback: string) {
  if (!isDomainError(error)) return fallback;
  return (
    <Space orientation="vertical" size={4}>
      <span>{error.message}</span>
      {error.problemCode ? (
        <Typography.Text code translate="no">
          问题代码：{error.problemCode}
        </Typography.Text>
      ) : null}
      <span>
        {error.retryable ? "服务端允许重试。" : "请先核对作用域或资源状态。"}
      </span>
    </Space>
  );
}

export function newIdempotencyKey(prefix: "create" | LifecycleAction): string {
  const identifier =
    globalThis.crypto?.randomUUID?.() ??
    `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
  return `${prefix}-${identifier}`;
}

export function matchesCurrentWindow(
  task: CollectionTask,
  search: CollectionTaskSearch,
): boolean {
  const query = search.query.toLocaleLowerCase("zh-CN");
  const notes = search.notes.toLocaleLowerCase("zh-CN");
  const identityMatches =
    !query ||
    task.name.toLocaleLowerCase("zh-CN").includes(query) ||
    task.task_code.toLocaleLowerCase("zh-CN").includes(query);
  const notesMatch =
    !notes ||
    [
      task.description,
      task.collection_description,
      ...Object.values(task.upload_day_notes ?? {}),
    ].some((note) => note?.toLocaleLowerCase("zh-CN").includes(notes));
  return identityMatches && notesMatch;
}
