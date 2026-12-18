import type { z } from "zod";
import type { DatasetId } from "../../../entities/dataset";
import type { DatasetVersionId } from "../../../entities/dataset-version";
import { createDomainError } from "../../../shared/api/domain-error";
import { type QueryValue } from "../../../shared/api/http-client";
import { parseWire } from "../../../shared/api/validate";
import { getShellState } from "../../../shared/scope/shell-store";
import { CONTRACT_VERSION } from "./schemas/primitives";

export type DatasetListApiFilters = Readonly<{
  collectionTaskId?: string;
  q?: string;
  robotModelId?: string;
  robotId?: string;
  task?: string;
  tag?: string;
  scene?: string;
  assetState?: string;
  workflowState?: "pendingReview" | "returned" | "actionableDraft";
  storageClass?: string;
  channels?: readonly string[];
  channelMatch?: "all" | "any";
  datasetCreatedFrom?: string;
  datasetCreatedTo?: string;
  sort?: "activityDesc" | "createdDesc" | "nameAsc";
  after?: string;
  before?: string;
  limit?: 20 | 50 | 100;
}>;

export type VersionListApiFilters = Readonly<{
  q?: string;
  versionKind?: "raw" | "cleaned";
  versionStatus?: "reviewing" | "returned" | "ready";
  sort?: string;
  after?: string;
  before?: string;
  limit?: 10 | 20 | 50;
}>;

export type EpisodeListApiFilters = Readonly<{
  snapshotToken?: string;
  collectionTaskId?: string;
  q?: string;
  task?: string;
  robotId?: string;
  successState?: string;
  startedFrom?: string;
  startedTo?: string;
  included?: boolean;
  reviewStatus?: readonly string[];
  hasFinding?: boolean;
  changeType?: readonly string[];
  sort?: string;
  after?: string;
  before?: string;
  limit?: 10 | 20 | 50 | 100;
}>;

export type EpisodeRevisionHistoryApiFilters = Readonly<{
  after?: string;
  before?: string;
  limit?: 10 | 20 | 50;
}>;

export type PublishDatasetVersionCommand = Readonly<{
  datasetId: DatasetId;
  datasetVersion: string;
  baseLanceVersion: string;
}>;

export const datasetSort = {
  activityDesc: "activity_at:desc,dataset_id:desc",
  createdDesc: "created_at:desc,dataset_id:desc",
  nameAsc: "name:asc,dataset_id:asc",
} as const;

export const versionSort: Readonly<Record<string, string>> = {
  "created-desc": "created_at:desc,version_id:desc",
  "created-asc": "created_at:asc,version_id:asc",
  "version-desc": "display_version:desc,version_id:desc",
  "version-asc": "display_version:asc,version_id:asc",
};

export const episodeSort: Readonly<Record<string, string>> = {
  "ordinal-asc": "ordinal:asc,episode_id:asc",
  "started-desc": "started_at_ns:desc,episode_id:desc",
  "started-asc": "started_at_ns:asc,episode_id:asc",
};

export function projectId(): string {
  const value = getShellState().scope?.projectId;
  if (value) return value;
  throw createDomainError({
    code: "FORBIDDEN",
    message: "请先选择项目范围",
    fieldErrors: [],
    operationErrors: [],
    blockedReasons: [],
    requestId: null,
    retryable: false,
    httpStatus: 403,
  });
}

export function projectPath(suffix: string): string {
  return `/projects/${encodeURIComponent(projectId())}${suffix}`;
}

export function requestId(raw: unknown): string | null {
  if (typeof raw !== "object" || raw === null) return null;
  if ("request_id" in raw && typeof raw.request_id === "string")
    return raw.request_id;
  if (
    "meta" in raw &&
    typeof raw.meta === "object" &&
    raw.meta !== null &&
    "request_id" in raw.meta
  ) {
    const value = raw.meta.request_id;
    return typeof value === "string" ? value : null;
  }
  return null;
}

export function parse<T>(schema: z.ZodType<T>, raw: unknown, endpoint: string): T {
  const parsed = parseWire(schema, raw, {
    endpoint,
    schemaVersion: CONTRACT_VERSION,
    requestId: requestId(raw),
  });
  const record =
    typeof parsed === "object" && parsed !== null
      ? (parsed as Record<string, unknown>)
      : null;
  const data =
    record && typeof record.data === "object" && record.data !== null
      ? (record.data as Record<string, unknown>)
      : null;
  const scope = (record?.scope ?? data?.scope) as
    | Record<string, unknown>
    | undefined;
  const expected = getShellState().scope;
  if (
    expected &&
    scope &&
    (scope.organization_id !== expected.organizationId ||
      scope.project_id !== expected.projectId ||
      scope.region_code !== expected.regionCode)
  ) {
    throw createDomainError({
      code: "CONTRACT_MISMATCH",
      message: `响应 Scope 与当前授权范围不一致: ${endpoint}`,
      fieldErrors: [],
      operationErrors: [],
      blockedReasons: [],
      requestId: requestId(raw),
      retryable: false,
      httpStatus: null,
    });
  }
  return parsed;
}

export function contractMismatch(
  message: string,
  requestIdValue: string | null = null,
): never {
  throw createDomainError({
    code: "CONTRACT_MISMATCH",
    message,
    fieldErrors: [],
    operationErrors: [],
    blockedReasons: [],
    requestId: requestIdValue,
    retryable: false,
    httpStatus: null,
  });
}

export function assertPathIdentity(
  actualDatasetId: string,
  actualVersionId: string,
  datasetId: DatasetId,
  versionId: DatasetVersionId,
  endpoint: string,
): void {
  if (actualDatasetId === datasetId && actualVersionId === versionId) return;
  throw createDomainError({
    code: "CONTRACT_MISMATCH",
    message: `响应资源身份与固定 Path 不一致: ${endpoint}`,
    fieldErrors: [],
    operationErrors: [],
    blockedReasons: [],
    requestId: null,
    retryable: false,
    httpStatus: null,
  });
}

export function aggregateQuery(
  filters: DatasetListApiFilters,
): Record<string, QueryValue | readonly QueryValue[]> {
  return {
    q: filters.q,
    robotModelId: filters.robotModelId,
    robotId: filters.robotId,
    collectionTaskId: filters.collectionTaskId,
    task: filters.task,
    tag: filters.tag,
    scene: filters.scene,
    assetState: filters.assetState,
    workflowState: filters.workflowState,
    storageClass: filters.storageClass,
    channels: filters.channels,
    channelMatch: filters.channelMatch,
    createdFrom: filters.datasetCreatedFrom,
    createdTo: filters.datasetCreatedTo,
  };
}

export function listQuery(
  filters: DatasetListApiFilters,
): Record<string, QueryValue | readonly QueryValue[]> {
  return {
    ...aggregateQuery(filters),
    sort: datasetSort[filters.sort ?? "activityDesc"],
    after: filters.after,
    before: filters.before,
    limit: filters.limit ?? 20,
  };
}

