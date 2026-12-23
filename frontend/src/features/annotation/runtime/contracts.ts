import { z } from "zod";
import {
  createDomainError,
  isDomainError,
  type DomainError,
} from "../../../shared/api/domain-error";
import type { components } from "../../../shared/api/generated/platform";
import type { Scope } from "../../../shared/scope/model";
import type { AnnotationLogicalData } from "./logical-data";
import type { AnnotationPackageView } from "./annotation-package";

export type RuntimeSubmissionKind = "ANNOTATION" | "DELETE_DATA";
export type RuntimeAnnotationTask = components["schemas"]["AnnotationTask"] & {
  readonly duration_sec?: number | null;
  readonly collection_task_name?: string | null;
  readonly source_file_name?: string | null;
  readonly source_display_name?: string | null;
  readonly current_submission_kind?: RuntimeSubmissionKind | null;
};
export type RuntimeAnnotationDraft = components["schemas"]["AnnotationDraft"];
export type RuntimeAnnotationHistory =
  components["schemas"]["AnnotationHistory"];
export type RuntimeAnnotationRevision =
  components["schemas"]["AnnotationRevision"];
export type RuntimeAnnotationRevisionThread =
  components["schemas"]["AnnotationRevisionThread"];
export type RuntimeAnnotationRevisionThreadPage =
  components["schemas"]["AnnotationRevisionThreadPage"];
export type RuntimeAnnotationSubmission =
  components["schemas"]["AnnotationSubmission"] & {
    readonly submission_kind?: RuntimeSubmissionKind;
    readonly submission_reason?: string;
  };
export type RuntimeEpisodeOutcome = "success" | "fail";
export function normalizeEpisodeOutcome(value: string | undefined): RuntimeEpisodeOutcome {
  return value === "fail" || value === "FAILURE" ? "fail" : "success";
}
export type RuntimeAnnotationTag = components["schemas"]["AnnotationTag"];
export type RuntimeAutoAnnotationCapability =
  components["schemas"]["AutoAnnotationCapability"];
export type RuntimeAutoAnnotationJob =
  components["schemas"]["AutoAnnotationJob"];
export type RuntimeTagSchemaVersion = components["schemas"]["TagSchemaVersion"];
export type RuntimeManifestDiscovery =
  components["schemas"]["ManifestDiscoveryV1"];
export interface LegacyDatasetVersionSummary {
  readonly schema_version?: string;
  readonly project_id: string;
  readonly dataset_id: string;
  readonly version: number;
  readonly frequency_hz: number;
  readonly schema_snapshot_id?: string;
  readonly schema_fingerprint?: string;
  readonly content_hash?: string;
  readonly dataset_uri?: string;
  readonly lance_version?: number;
  readonly storage_commit_id?: string;
  readonly committed_rollouts?: readonly string[];
  readonly created_at?: string;
}
export type RuntimeDatasetVersion =
  | LegacyDatasetVersionSummary
  | AnnotationPackageView;
export type RuntimeReviewDecision = components["schemas"]["ReviewDecision"];
export type RuntimeReviewCheckKind = components["schemas"]["ReviewCheckKind"];

export type AnnotationWorkbenchMode = "annotation" | "tag-review";

export const annotationStatusWireSchema = z.enum([
  "DRAFT",
  "SUBMITTED",
  "APPROVED",
  "NEEDS_REVISION",
  "REJECTED",
]);
export const revisionOriginWireSchema = z.enum(["ANNOTATION", "ANNOTATION_RESTORE"]);
export const annotationRevisionThreadWireSchema = z
  .object({
    task_id: z.string().min(1),
    project_id: z.string().min(1),
    region_code: z.string().min(1),
    dataset_id: z.string().min(1),
    dataset_version: z.number().int().positive(),
    rollout_id: z.string().min(1),
    status: annotationStatusWireSchema,
    latest_revision: z
      .object({
        revision: z.number().int().nonnegative(),
        origin: revisionOriginWireSchema,
        author_id: z.string().min(1),
        content_hash: z.string().regex(/^[0-9a-f]{64}$/u),
        created_at: z.iso.datetime({ offset: true }),
      }),
    submitted_revision: z.number().int().nonnegative().nullable().optional(),
    current_submission_id: z.string().min(1).nullable().optional(),
    current_episode_version: z.number().int().positive().nullable().optional(),
    approved_revision: z.number().int().nonnegative().nullable().optional(),
    approved_review_id: z.string().min(1).nullable().optional(),
    updated_at: z.iso.datetime({ offset: true }),
  });
export const annotationRevisionThreadPageWireSchema = z
  .object({
    items: z.array(annotationRevisionThreadWireSchema),
    page_info: z
      .object({
        has_next_page: z.boolean(),
        has_previous_page: z.boolean(),
        start_cursor: z.string().min(1).nullable().optional(),
        end_cursor: z.string().min(1).nullable().optional(),
      }),
    snapshot_at: z.iso.datetime({ offset: true }),
  });

export interface RuntimeAnnotationScope {
  readonly projectId: string;
  readonly regionCode: string;
  readonly organizationId: string;
}

export function runtimeAnnotationScopeFromShell(
  scope: Scope | null,
): RuntimeAnnotationScope | null {
  if (!scope?.projectId || !scope.regionCode) return null;
  return {
    organizationId: scope.organizationId,
    projectId: scope.projectId,
    regionCode: scope.regionCode,
  };
}

export interface RuntimeAnnotationBundle {
  /** Always present in runtime-loaded bundles; omitted only by legacy visual fixtures. */
  readonly logical?: AnnotationLogicalData;
  readonly task: RuntimeAnnotationTask;
  readonly datasetVersion: RuntimeDatasetVersion;
  readonly draft: RuntimeAnnotationDraft | null;
  readonly history: RuntimeAnnotationHistory;
  readonly schema: RuntimeTagSchemaVersion;
  readonly manifest: RuntimeManifestDiscovery | null;
  readonly manifestIssue: DomainError | null;
  readonly tasks: readonly RuntimeAnnotationTask[];
}

export interface RuntimeAnnotationCommands {
  readonly saveDraft: (
    task: RuntimeAnnotationTask,
    draft: RuntimeAnnotationDraft,
    tags: readonly RuntimeAnnotationTag[],
    episodeOutcome?: RuntimeEpisodeOutcome,
    operations?: readonly components["schemas"]["AnnotationOperation"][],
  ) => Promise<RuntimeAnnotationRevision>;
  readonly submit: (
    task: RuntimeAnnotationTask,
    revision: number,
    options?: {
      readonly submissionKind?: RuntimeSubmissionKind;
      readonly reason?: string;
    },
  ) => Promise<RuntimeAnnotationSubmission>;
  readonly review: (
    task: RuntimeAnnotationTask,
    submission: RuntimeAnnotationSubmission,
    decision: RuntimeReviewDecision,
    comment: string,
  ) => Promise<RuntimeAnnotationTask>;
  readonly claim: (
    task: RuntimeAnnotationTask,
  ) => Promise<RuntimeAnnotationTask>;
  readonly reopen: (
    task: RuntimeAnnotationTask,
  ) => Promise<RuntimeAnnotationRevision>;
  readonly restoreRevision: (
    task: RuntimeAnnotationTask,
    targetRevision: number,
  ) => Promise<RuntimeAnnotationRevision>;
}

const DEFAULT_STEP_RATE_HZ = 30;
const NS_PER_SECOND = 1_000_000_000n;
const RATE_PRECISION = 1_000_000n;

export function encoded(value: string | number): string {
  return encodeURIComponent(String(value));
}

export function scopeForRequest(scope: RuntimeAnnotationScope): Scope {
  return {
    organizationId: scope.organizationId,
    projectId: scope.projectId,
    regionCode: scope.regionCode,
  };
}

export function asDomainError(error: unknown, message: string): DomainError & Error {
  if (isDomainError(error)) return error;
  return createDomainError({
    code: "SERVER_ERROR",
    message,
    fieldErrors: [],
    operationErrors: [],
    blockedReasons: [],
    requestId: null,
    retryable: true,
    httpStatus: null,
  });
}

export function contractMismatch(message: string): never {
  throw createDomainError({
    code: "CONTRACT_MISMATCH",
    message,
    fieldErrors: [],
    operationErrors: [],
    blockedReasons: [],
    requestId: null,
    retryable: false,
    httpStatus: null,
  });
}

export function assertTaskIdentity(
  task: RuntimeAnnotationTask,
  scope: RuntimeAnnotationScope,
  expectedTaskId?: string,
): void {
  if (
    task.project_id !== scope.projectId ||
    (expectedTaskId !== undefined && task.task_id !== expectedTaskId) ||
    (task.region_code !== null &&
      task.region_code !== undefined &&
      task.region_code !== scope.regionCode)
  ) {
    contractMismatch("标注任务身份与当前项目、Region 或任务请求不一致。");
  }
}

export function assertAutoAnnotationCapability(
  capability: RuntimeAutoAnnotationCapability,
): void {
  const providerNames = capability.providers.map((item) => item.provider);
  if (
    capability.enabled !== capability.providers.length > 0 ||
    new Set(providerNames).size !== providerNames.length ||
    capability.providers.some(
      (provider) =>
        provider.models.length === 0 ||
        new Set(provider.models).size !== provider.models.length,
    )
  ) {
    contractMismatch("自动标注能力返回了不一致的 Provider 配置。");
  }
}

export function assertAutoAnnotationJobIdentity(
  job: RuntimeAutoAnnotationJob,
  scope: RuntimeAnnotationScope,
  taskId: string,
): void {
  const successful = job.status === "SUCCEEDED" || job.status === "APPLIED";
  if (
    job.project_id !== scope.projectId ||
    job.region_code !== scope.regionCode ||
    job.task_id !== taskId ||
    successful !==
      (job.tags !== null &&
        job.tags !== undefined &&
        job.operations !== null &&
        job.operations !== undefined &&
        job.usage !== null &&
        job.usage !== undefined) ||
    (job.status === "APPLIED") !==
      (job.applied_revision !== null && job.applied_revision !== undefined)
  ) {
    contractMismatch("自动标注任务与当前作用域、任务或状态不一致。");
  }
}

export function createClientMutationId(prefix: string): string {
  const suffix =
    globalThis.crypto?.randomUUID?.() ??
    `${Date.now()}-${Math.random().toString(16).slice(2)}`;
  return `${prefix}-${suffix}`;
}

export function normalizeStepRateHz(value: number | null | undefined): number {
  return typeof value === "number" && Number.isFinite(value) && value > 0
    ? value
    : DEFAULT_STEP_RATE_HZ;
}

function scaledStepRate(value: number | null | undefined): bigint {
  return BigInt(
    Math.max(
      1,
      Math.round(normalizeStepRateHz(value) * Number(RATE_PRECISION)),
    ),
  );
}

export function stepToTimelineNs(
  step: number,
  frequencyHz: number = DEFAULT_STEP_RATE_HZ,
): string {
  const normalized = Number.isFinite(step) ? Math.max(0, Math.trunc(step)) : 0;
  return (
    (BigInt(normalized) * NS_PER_SECOND * RATE_PRECISION) /
    scaledStepRate(frequencyHz)
  ).toString();
}

export function timelineNsToStep(
  value: string,
  frequencyHz: number = DEFAULT_STEP_RATE_HZ,
): number {
  return Number(
    (BigInt(value) * scaledStepRate(frequencyHz)) /
      (NS_PER_SECOND * RATE_PRECISION),
  );
}

export function annotationTaskStatusLabel(
  status: RuntimeAnnotationTask["status"],
  submissionKind?: RuntimeSubmissionKind | null,
): string {
  if (status === "SUBMITTED" && submissionKind === "DELETE_DATA") {
    return "待审核·删除";
  }
  if (status === "REJECTED" && submissionKind === "DELETE_DATA") {
    return "已删除";
  }
  const labels: Readonly<Record<RuntimeAnnotationTask["status"], string>> = {
    DRAFT: "待标注",
    SUBMITTED: "待审核",
    APPROVED: "标注完成",
    NEEDS_REVISION: "待修改",
    REJECTED: "已拒绝",
  };
  return labels[status];
}

