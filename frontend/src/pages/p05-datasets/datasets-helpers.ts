import { isDomainError } from "../../shared/api/domain-error";
import type { MetricState, PageStateKind } from "../../shared/ui";
import type { DatasetsSearch } from "./query-codec";

export function nextIdempotencyKey(): string {
  return (
    globalThis.crypto?.randomUUID?.() ??
    `dataset-create-${Date.now()}-${Math.random().toString(36).slice(2)}`
  );
}

export function hasFilters(search: DatasetsSearch): boolean {
  return Boolean(
    search.collectionTaskId ||
      search.q ||
      search.robotModelId ||
      search.robotId ||
      search.task ||
      search.scene ||
      search.assetState ||
      search.workflowState ||
      search.storageClass ||
      search.datasetCreatedFrom ||
      search.datasetCreatedTo,
  );
}

export function stateFromError(error: unknown): PageStateKind {
  if (!isDomainError(error)) return "error";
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

export function requestId(error: unknown): string | null {
  return isDomainError(error) ? error.requestId : null;
}

export function datasetCountLabel(
  value: string | undefined,
  state: MetricState,
): string {
  if (state === "loading") return "数据集总数加载中";
  if (state === "forbidden") return "无权查看数据集总数";
  if (state === "error") return "数据集总数暂不可用";
  if (state === "unknown") return "数据集总数未知";
  return value === undefined ? "数据集总数未知" : `共 ${value} 个数据集`;
}

export function safeMutationError(error: unknown): string | null {
  if (!error) return null;
  if (!isDomainError(error))
    return "创建未完成；没有乐观创建 Dataset 或 Version。";
  const message =
    error.code === "VALIDATION_ERROR"
      ? "输入未通过服务端校验，请核对后重试。"
      : error.code === "FORBIDDEN" || error.code === "UNAUTHENTICATED"
        ? "当前授权不允许创建数据集。"
        : error.code === "VERSION_CONFLICT" ||
            error.code === "PRECONDITION_FAILED"
          ? "创建意图发生冲突，请关闭后重新发起。"
          : "创建未完成；没有乐观创建 Dataset 或 Version。";
  return error.requestId ? `${message} 请求 ID：${error.requestId}` : message;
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
