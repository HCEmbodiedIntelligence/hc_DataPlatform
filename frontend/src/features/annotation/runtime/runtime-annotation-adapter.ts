import {
  isDomainError,
  type DomainError,
} from "../../../shared/api/domain-error";
import type { components } from "../../../shared/api/generated/platform";
import { request } from "../../../shared/api/http-client";
import { parseWire } from "../../../shared/api/validate";
import {
  checkedAnnotationRef,
  loadAnnotationPackage,
  sameAnnotationBinding,
  sameAnnotationDataRef,
} from "./annotation-package";
import {
  annotationRevisionThreadPageWireSchema,
  annotationRevisionThreadWireSchema,
  asDomainError,
  assertAutoAnnotationCapability,
  assertAutoAnnotationJobIdentity,
  assertTaskIdentity,
  contractMismatch,
  createClientMutationId,
  encoded,
  normalizeEpisodeOutcome,
  scopeForRequest,
  stepToTimelineNs,
  type AnnotationWorkbenchMode,
  type RuntimeAnnotationBundle,
  type RuntimeAnnotationCommands,
  type RuntimeAnnotationDraft,
  type RuntimeAnnotationHistory,
  type RuntimeAnnotationRevision,
  type RuntimeAnnotationRevisionThread,
  type RuntimeAnnotationRevisionThreadPage,
  type RuntimeAnnotationScope,
  type RuntimeAnnotationSubmission,
  type RuntimeAnnotationTag,
  type RuntimeAnnotationTask,
  type RuntimeAutoAnnotationCapability,
  type RuntimeAutoAnnotationJob,
  type RuntimeDatasetVersion,
  type RuntimeEpisodeOutcome,
  type RuntimeManifestDiscovery,
  type RuntimeReviewDecision,
  type RuntimeTagSchemaVersion,
} from "./contracts";
import {
  loadAnnotationLogicalData,
  requestAnnotationLogicalSnapshot,
} from "./logical-data";

export async function listRuntimeAnnotationTasks(
  scope: RuntimeAnnotationScope,
  signal?: AbortSignal,
): Promise<readonly RuntimeAnnotationTask[]> {
  const tasks = await request<components["schemas"]["AnnotationTask"][]>({
    method: "GET",
    path: `/projects/${encoded(scope.projectId)}/annotation-tasks`,
    scope: scopeForRequest(scope),
    ...(signal ? { signal } : {}),
  });
  tasks.forEach((task) => assertTaskIdentity(task, scope));
  return tasks;
}

export async function listRuntimeAnnotationRevisionThreads(
  scope: RuntimeAnnotationScope,
  input: {
    readonly status?: RuntimeAnnotationRevisionThread["status"];
    readonly origin?: RuntimeAnnotationRevisionThread["latest_revision"]["origin"];
    readonly after?: string;
    readonly limit?: number;
  } = {},
  signal?: AbortSignal,
): Promise<RuntimeAnnotationRevisionThreadPage> {
  const raw = await request<unknown>({
    method: "GET",
    path: "/annotations/revisions",
    scope: scopeForRequest(scope),
    query: {
      status: input.status,
      origin: input.origin,
      after: input.after,
      limit: input.limit ?? 25,
    },
    ...(signal ? { signal } : {}),
  });
  const page = parseWire(annotationRevisionThreadPageWireSchema, raw, {
    endpoint: "listAnnotationRevisionThreads",
  });
  for (const thread of page.items) {
    if (
      thread.project_id !== scope.projectId ||
      thread.region_code !== scope.regionCode
    ) {
      contractMismatch("修订索引包含当前项目或 Region 以外的任务。");
    }
  }
  return page;
}

export async function claimRuntimeAnnotationTask(
  scope: RuntimeAnnotationScope,
  task: RuntimeAnnotationTask,
): Promise<RuntimeAnnotationTask> {
  if (task.status !== "DRAFT" || task.assignee_id !== null) {
    contractMismatch("当前任务状态或分配关系不允许创建标注草稿。");
  }
  const result = await request<components["schemas"]["AnnotationTask"]>({
    method: "POST",
    path: `/annotation-tasks/${encoded(task.task_id)}/claim`,
    scope: scopeForRequest(scope),
  });
  assertTaskIdentity(result, scope, task.task_id);
  return result;
}

export async function getRuntimeAnnotationTask(
  scope: RuntimeAnnotationScope,
  taskId: string,
  signal?: AbortSignal,
): Promise<RuntimeAnnotationTask> {
  const task = await request<components["schemas"]["AnnotationTask"]>({
    method: "GET",
    path: `/annotation-tasks/${encoded(taskId)}`,
    scope: scopeForRequest(scope),
    ...(signal ? { signal } : {}),
  });
  assertTaskIdentity(task, scope, taskId);
  return task;
}

async function getRuntimeAnnotationDraft(
  scope: RuntimeAnnotationScope,
  taskId: string,
  signal?: AbortSignal,
): Promise<RuntimeAnnotationDraft> {
  return request<components["schemas"]["AnnotationDraft"]>({
    method: "GET",
    path: `/annotation-tasks/${encoded(taskId)}/draft`,
    scope: scopeForRequest(scope),
    ...(signal ? { signal } : {}),
  });
}

async function getRuntimeAnnotationDraftOrNull(
  scope: RuntimeAnnotationScope,
  taskId: string,
  signal?: AbortSignal,
): Promise<RuntimeAnnotationDraft | null> {
  try {
    return await getRuntimeAnnotationDraft(scope, taskId, signal);
  } catch (error) {
    if (
      isDomainError(error) &&
      (error.code === "FORBIDDEN" ||
        error.code === "NOT_FOUND" ||
        error.code === "GONE")
    )
      return null;
    throw error;
  }
}

async function getRuntimeAnnotationHistory(
  scope: RuntimeAnnotationScope,
  taskId: string,
  signal?: AbortSignal,
): Promise<RuntimeAnnotationHistory> {
  return request<components["schemas"]["AnnotationHistory"]>({
    method: "GET",
    path: `/annotation-tasks/${encoded(taskId)}/history`,
    scope: scopeForRequest(scope),
    ...(signal ? { signal } : {}),
  });
}

async function getRuntimeTagSchema(
  scope: RuntimeAnnotationScope,
  task: RuntimeAnnotationTask,
  signal?: AbortSignal,
): Promise<RuntimeTagSchemaVersion> {
  return request<components["schemas"]["TagSchemaVersion"]>({
    method: "GET",
    path: `/projects/${encoded(scope.projectId)}/tag-schemas/${encoded(task.tag_schema_id)}/versions/${encoded(task.tag_schema_version)}`,
    scope: scopeForRequest(scope),
    ...(signal ? { signal } : {}),
  });
}

async function loadManifestForTask(
  scope: RuntimeAnnotationScope,
  task: RuntimeAnnotationTask,
  signal?: AbortSignal,
): Promise<RuntimeManifestDiscovery> {
  return request<components["schemas"]["ManifestDiscoveryV1"]>({
    method: "GET",
    path: `/projects/${encoded(scope.projectId)}/regions/${encoded(scope.regionCode)}/annotation-tasks/${encoded(task.task_id)}/manifest-discovery`,
    scope: scopeForRequest(scope),
    ...(signal ? { signal } : {}),
  });
}

async function getRuntimeDatasetVersion(
  scope: RuntimeAnnotationScope,
  task: RuntimeAnnotationTask,
  signal?: AbortSignal,
): Promise<RuntimeDatasetVersion> {
  if (checkedAnnotationRef(scope, task))
    return loadAnnotationPackage(scope, task, signal);
  if (task.base_lance_version == null)
    contractMismatch("缺少固定 Lance 数据版本。");
  return request<RuntimeDatasetVersion>({
    method: "GET",
    path: `/projects/${encoded(scope.projectId)}/datasets/${encoded(task.dataset_id)}/lance-versions/${encoded(task.base_lance_version)}`,
    scope: scopeForRequest(scope),
    ...(signal ? { signal } : {}),
  });
}

function withQueueMetadata(task: RuntimeAnnotationTask, listed?: RuntimeAnnotationTask): RuntimeAnnotationTask {
  if (!listed || !sameAnnotationBinding(task, listed)) return task;
  const projection = {
    collection_task_id: listed.collection_task_id ?? task.collection_task_id,
    collection_task_code: listed.collection_task_code ?? task.collection_task_code,
    collection_task_name: listed.collection_task_name ?? task.collection_task_name,
    source_file_name: listed.source_file_name ?? task.source_file_name,
    source_display_name: listed.source_display_name ?? task.source_display_name,
    duration_sec: listed.duration_sec ?? task.duration_sec,
    display_label: listed.display_label ?? task.display_label,
    uploaded_at: listed.uploaded_at ?? task.uploaded_at,
    upload_batches: listed.upload_batches ?? task.upload_batches,
  };
  if (projection.collection_task_id === task.collection_task_id &&
      projection.collection_task_code === task.collection_task_code &&
      projection.collection_task_name === task.collection_task_name &&
      projection.source_file_name === task.source_file_name &&
      projection.source_display_name === task.source_display_name &&
      projection.duration_sec === task.duration_sec &&
      projection.display_label === task.display_label &&
      projection.uploaded_at === task.uploaded_at &&
      projection.upload_batches === task.upload_batches) return task;
  return { ...task, ...projection };
}

export async function loadRuntimeAnnotationBundle(
  scope: RuntimeAnnotationScope,
  taskId: string,
  mode: AnnotationWorkbenchMode,
  signal?: AbortSignal,
  knownTasks?: readonly RuntimeAnnotationTask[],
  listRequest?: Promise<readonly RuntimeAnnotationTask[]>,
): Promise<RuntimeAnnotationBundle> {
  // Task-id requests start together. A navigator hint also starts immutable
  // schema/package reads immediately; history remains authoritative for edits.
  const historyRequest = getRuntimeAnnotationHistory(scope, taskId, signal);
  const logicalRequest = requestAnnotationLogicalSnapshot(scope, taskId, signal);
  void logicalRequest.catch(() => undefined);
  const hint = knownTasks?.find(task => task.task_id === taskId);
  const taskReady = hint ? Promise.resolve(hint) : historyRequest.then(value => value.task);
  const [history, tasks, draft, details] = await Promise.all([
    historyRequest,
    knownTasks ?? listRequest ?? listRuntimeAnnotationTasks(scope, signal),
    mode === "annotation" ? getRuntimeAnnotationDraftOrNull(scope, taskId, signal) : Promise.resolve(null),
    taskReady.then(async task => {
      assertTaskIdentity(task, scope, taskId);
      const manifestRequest = (checkedAnnotationRef(scope, task)
        ? Promise.resolve(null) : loadManifestForTask(scope, task, signal))
        .then(manifest => ({ manifest, manifestIssue: null as DomainError | null }))
        .catch((error: unknown) => ({ manifest: null, manifestIssue: asDomainError(error, "数据清单加载失败。") }));
      const versionRequest = getRuntimeDatasetVersion(scope, task, signal);
      const [schema, manifestResult, datasetVersion, logical] = await Promise.all([
        getRuntimeTagSchema(scope, task, signal), manifestRequest,
        versionRequest,
        versionRequest.then(version => loadAnnotationLogicalData(
          scope, task, index => stepToTimelineNs(index, version.frequency_hz), signal, logicalRequest,
        )),
      ]);
      return { schema, manifestResult, datasetVersion, logical };
    }),
  ]);
  const task = withQueueMetadata(history.task, tasks.find(item => item.task_id === taskId));
  assertTaskIdentity(task, scope, taskId);
  const { schema, manifestResult, datasetVersion, logical } = details;
  if (
    (hint !== undefined && !sameAnnotationBinding(hint, task)) ||
    history.task.task_id !== task.task_id ||
    schema.project_id !== task.project_id ||
    schema.schema_id !== task.tag_schema_id ||
    schema.version !== task.tag_schema_version ||
    ("data" in datasetVersion
      ? !sameAnnotationDataRef(datasetVersion.data, task.data_ref)
      : datasetVersion.project_id !== task.project_id ||
        datasetVersion.dataset_id !== task.dataset_id ||
        datasetVersion.version !== task.base_lance_version) ||
    !sameAnnotationBinding(task, history.task) ||
    history.revisions.some(
      (revision) => !sameAnnotationBinding(task, revision),
    ) ||
    history.submissions.some(
      (submission) => !sameAnnotationBinding(task, submission),
    ) ||
    history.reviews.some(
      (review) => !sameAnnotationDataRef(task.data_ref, review.data_ref),
    ) ||
    (draft !== null &&
      (!sameAnnotationBinding(task, draft) ||
        draft.task_id !== task.task_id ||
        draft.tag_schema_id !== task.tag_schema_id ||
        draft.tag_schema_version !== task.tag_schema_version))
  ) {
    contractMismatch("标注任务、草稿、历史或标签结构的固定身份不一致。");
  }
  return {
    task,
    logical,
    datasetVersion,
    draft,
    history,
    schema,
    manifest:
      "data" in datasetVersion
        ? datasetVersion.manifest
        : manifestResult.manifest,
    manifestIssue:
      "data" in datasetVersion ? null : manifestResult.manifestIssue,
    tasks: tasks.map(candidate => candidate.task_id === task.task_id ? task : candidate),
  };
}

export async function saveRuntimeAnnotationDraft(
  scope: RuntimeAnnotationScope,
  task: RuntimeAnnotationTask,
  draft: RuntimeAnnotationDraft,
  tags: readonly RuntimeAnnotationTag[],
  episodeOutcome?: RuntimeEpisodeOutcome,
): Promise<RuntimeAnnotationRevision> {
  if (
    (task.status !== "DRAFT" && task.status !== "NEEDS_REVISION") ||
    draft.task_id !== task.task_id ||
    draft.revision !== task.current_revision ||
    draft.etag !== task.etag
  ) {
    contractMismatch("当前任务状态、草稿修订或并发版本不允许保存修改。");
  }
  const body = {
    client_mutation_id: createClientMutationId("save"),
    expected_revision: task.current_revision,
    operations: draft.operations,
    tags: [...tags],
    episode_outcome: episodeOutcome ?? normalizeEpisodeOutcome(draft.episode_outcome),
  } satisfies components["schemas"]["SaveDraftRequest"];
  const revision = await request<components["schemas"]["AnnotationRevision"]>({
    method: "POST",
    path: `/annotation-tasks/${encoded(task.task_id)}/revisions`,
    scope: scopeForRequest(scope),
    ifMatch: task.etag,
    body,
  });
  if (
    revision.task_id !== task.task_id ||
    revision.tag_schema_id !== task.tag_schema_id ||
    revision.tag_schema_version !== task.tag_schema_version
  ) {
    contractMismatch("保存后的修订与当前任务或标签结构不一致。");
  }
  return revision;
}

/** Refresh task facts without replacing the loaded video and robot sources. */
export async function refreshRuntimeAnnotationBundle(
  scope: RuntimeAnnotationScope,
  bundle: RuntimeAnnotationBundle,
  mode: AnnotationWorkbenchMode = "annotation",
): Promise<RuntimeAnnotationBundle> {
  const [history, draft] = await Promise.all([
    getRuntimeAnnotationHistory(scope, bundle.task.task_id),
    mode === "annotation" ? getRuntimeAnnotationDraftOrNull(scope, bundle.task.task_id) : Promise.resolve(null),
  ]);
  const task = withQueueMetadata(history.task, bundle.task);
  assertTaskIdentity(task, scope, bundle.task.task_id);
  if (
    !sameAnnotationBinding(bundle.task, task) ||
    task.tag_schema_id !== bundle.task.tag_schema_id ||
    task.tag_schema_version !== bundle.task.tag_schema_version ||
    (draft !== null && (draft.task_id !== task.task_id ||
    !sameAnnotationBinding(task, draft) ||
    draft.tag_schema_id !== task.tag_schema_id ||
    draft.tag_schema_version !== task.tag_schema_version ||
    draft.revision !== task.current_revision ||
    draft.etag !== task.etag)) ||
    history.revisions.some((revision) => !sameAnnotationBinding(task, revision)) ||
    history.submissions.some((submission) => !sameAnnotationBinding(task, submission)) ||
    history.reviews.some((review) => !sameAnnotationDataRef(task.data_ref, review.data_ref))
  ) {
    contractMismatch("任务、草稿或历史版本不一致，请重新加载任务。");
  }
  return {
    ...bundle,
    task,
    draft,
    history,
    tasks: bundle.tasks.map((candidate) => candidate.task_id === task.task_id ? task : candidate),
  };
}

/** Start a new draft from the approved snapshot; historic reviews stay immutable. */
export async function reopenRuntimeAnnotationTask(
  scope: RuntimeAnnotationScope,
  task: RuntimeAnnotationTask,
): Promise<RuntimeAnnotationRevision> {
  assertTaskIdentity(task, scope, task.task_id);
  if (
    task.status !== "APPROVED" ||
    task.approved_revision !== task.current_revision
  ) {
    contractMismatch("只有标注完成的当前版本可以重新打开修改，请刷新任务状态。");
  }
  const source = await request<RuntimeAnnotationRevision>({
    method: "GET",
    path: `/annotation-tasks/${encoded(task.task_id)}/revisions/${task.current_revision}`,
    scope: scopeForRequest(scope),
  });
  if (
    source.task_id !== task.task_id ||
    source.revision !== task.current_revision ||
    !sameAnnotationBinding(task, source) ||
    source.tag_schema_id !== task.tag_schema_id ||
    source.tag_schema_version !== task.tag_schema_version
  ) {
    contractMismatch("已完成的标注版本与当前任务不一致，请刷新后重试。");
  }
  const body = {
    client_mutation_id: createClientMutationId("reopen"),
    expected_revision: task.current_revision,
    // Operations are incremental. The new draft inherits all existing ranges.
    operations: [],
    tags: [...source.tags],
    episode_outcome: normalizeEpisodeOutcome(source.episode_outcome),
  } satisfies components["schemas"]["SaveDraftRequest"];
  const revision = await request<RuntimeAnnotationRevision>({
    method: "POST",
    path: `/annotation-tasks/${encoded(task.task_id)}/revisions`,
    scope: scopeForRequest(scope),
    ifMatch: task.etag,
    body,
  });
  if (
    revision.task_id !== task.task_id ||
    revision.revision !== task.current_revision + 1 ||
    revision.parent_revision !== task.current_revision ||
    !sameAnnotationBinding(task, revision) ||
    revision.tag_schema_id !== task.tag_schema_id ||
    revision.tag_schema_version !== task.tag_schema_version
  ) {
    contractMismatch("重新打开标注后未返回预期的新草稿版本。");
  }
  return revision;
}

export async function restoreRuntimeAnnotationRevision(
  scope: RuntimeAnnotationScope,
  task: RuntimeAnnotationTask,
  targetRevision: number,
): Promise<RuntimeAnnotationRevision> {
  if (task.status !== "DRAFT" && task.status !== "NEEDS_REVISION") {
    contractMismatch("当前任务状态不允许写入数据修订。");
  }
  if (!Number.isSafeInteger(targetRevision) || targetRevision < 0) {
    contractMismatch("回退目标修订必须是非负整数。");
  }
  if (targetRevision >= task.current_revision) {
    contractMismatch("回退目标必须早于当前标注修订。");
  }
  const body = {
    client_mutation_id: createClientMutationId("restore"),
    expected_revision: task.current_revision,
    target_revision: targetRevision,
  } satisfies components["schemas"]["RestoreRevisionRequest"];
  const revision = await request<components["schemas"]["AnnotationRevision"]>({
    method: "POST",
    path: `/annotation-tasks/${encoded(task.task_id)}/revisions:restore`,
    scope: scopeForRequest(scope),
    ifMatch: task.etag,
    body,
  });
  if (
    revision.task_id !== task.task_id ||
    revision.tag_schema_id !== task.tag_schema_id ||
    revision.tag_schema_version !== task.tag_schema_version ||
    revision.parent_revision !== task.current_revision ||
    revision.origin !== "ANNOTATION_RESTORE"
  ) {
    contractMismatch("回退后的修订与任务、父修订或标签结构不一致。");
  }
  return revision;
}

export async function loadRuntimeAutoAnnotationCapability(
  scope: RuntimeAnnotationScope,
  signal?: AbortSignal,
): Promise<RuntimeAutoAnnotationCapability> {
  const capability = await request<RuntimeAutoAnnotationCapability>({
    method: "GET",
    path: "/capabilities/auto-annotation",
    scope: scopeForRequest(scope),
    ...(signal ? { signal } : {}),
  });
  assertAutoAnnotationCapability(capability);
  return capability;
}

export async function createRuntimeAutoAnnotationJob(
  scope: RuntimeAnnotationScope,
  task: RuntimeAnnotationTask,
  input: {
    readonly provider: string;
    readonly model: string;
    readonly startStep: number;
    readonly endStep: number;
  },
): Promise<RuntimeAutoAnnotationJob> {
  if (task.status !== "DRAFT" && task.status !== "NEEDS_REVISION") {
    contractMismatch("当前任务状态不允许启动自动标注写入。");
  }
  const body = {
    revision: task.current_revision,
    provider: input.provider,
    model: input.model,
    input_selection: {
      start_step: input.startStep,
      end_step: input.endStep,
      modalities: [],
    },
  } satisfies components["schemas"]["AutoAnnotationRequest"];
  const job = await request<RuntimeAutoAnnotationJob>({
    method: "POST",
    path: `/annotation-tasks/${encoded(task.task_id)}/auto-annotation`,
    scope: scopeForRequest(scope),
    idempotencyKey: createClientMutationId("auto-annotation"),
    body,
  });
  assertAutoAnnotationJobIdentity(job, scope, task.task_id);
  if (job.source_revision !== task.current_revision) {
    contractMismatch("自动标注任务没有固定当前不可变修订。");
  }
  return job;
}

export async function getRuntimeAutoAnnotationJob(
  scope: RuntimeAnnotationScope,
  taskId: string,
  jobId: string,
  signal?: AbortSignal,
): Promise<RuntimeAutoAnnotationJob> {
  const job = await request<RuntimeAutoAnnotationJob>({
    method: "GET",
    path: `/annotation-tasks/${encoded(taskId)}/auto-annotation-jobs/${encoded(jobId)}`,
    scope: scopeForRequest(scope),
    ...(signal ? { signal } : {}),
  });
  assertAutoAnnotationJobIdentity(job, scope, taskId);
  return job;
}

async function mutateRuntimeAutoAnnotationJob(
  scope: RuntimeAnnotationScope,
  taskId: string,
  jobId: string,
  action: "cancel" | "retry",
): Promise<RuntimeAutoAnnotationJob> {
  const job = await request<RuntimeAutoAnnotationJob>({
    method: "POST",
    path: `/annotation-tasks/${encoded(taskId)}/auto-annotation-jobs/${encoded(jobId)}:${action}`,
    scope: scopeForRequest(scope),
  });
  assertAutoAnnotationJobIdentity(job, scope, taskId);
  return job;
}

export function cancelRuntimeAutoAnnotationJob(
  scope: RuntimeAnnotationScope,
  taskId: string,
  jobId: string,
): Promise<RuntimeAutoAnnotationJob> {
  return mutateRuntimeAutoAnnotationJob(scope, taskId, jobId, "cancel");
}

export function retryRuntimeAutoAnnotationJob(
  scope: RuntimeAnnotationScope,
  taskId: string,
  jobId: string,
): Promise<RuntimeAutoAnnotationJob> {
  return mutateRuntimeAutoAnnotationJob(scope, taskId, jobId, "retry");
}

export async function applyRuntimeAutoAnnotationJob(
  scope: RuntimeAnnotationScope,
  task: RuntimeAnnotationTask,
  job: RuntimeAutoAnnotationJob,
): Promise<RuntimeAnnotationRevision> {
  if (
    (task.status !== "DRAFT" && task.status !== "NEEDS_REVISION") ||
    job.status !== "SUCCEEDED" ||
    job.source_revision !== task.current_revision
  ) {
    contractMismatch("当前任务或自动标注结果状态不允许应用新修订。");
  }
  const body = {
    expected_revision: job.source_revision,
  } satisfies components["schemas"]["ApplyAutoAnnotationRequest"];
  const revision = await request<RuntimeAnnotationRevision>({
    method: "POST",
    path: `/annotation-tasks/${encoded(task.task_id)}/auto-annotation-jobs/${encoded(job.job_id)}:apply`,
    scope: scopeForRequest(scope),
    ifMatch: task.etag,
    body,
  });
  if (
    revision.task_id !== task.task_id ||
    revision.parent_revision !== task.current_revision ||
    revision.revision !== task.current_revision + 1
  ) {
    contractMismatch("应用自动标注结果后没有追加预期的不可变修订。");
  }
  return revision;
}

export async function submitRuntimeAnnotationRevision(
  scope: RuntimeAnnotationScope,
  task: RuntimeAnnotationTask,
  revision: number,
): Promise<RuntimeAnnotationSubmission> {
  if (
    (task.status !== "DRAFT" && task.status !== "NEEDS_REVISION") ||
    revision !== task.current_revision
  ) {
    contractMismatch("当前任务状态或草稿修订不允许提交审核。");
  }
  const body = {
    expected_revision: revision,
  } satisfies components["schemas"]["SubmitRequest"];
  const submission = await request<RuntimeAnnotationSubmission>({
    method: "POST",
    path: `/annotation-tasks/${encoded(task.task_id)}/submit`,
    scope: scopeForRequest(scope),
    ifMatch: task.etag,
    idempotencyKey: createClientMutationId("submit"),
    body,
  });
  if (
    submission.task_id !== task.task_id ||
    !Number.isInteger(submission.episode_version) ||
    submission.episode_version < 1 ||
    submission.revision !== revision ||
    submission.tag_schema_id !== task.tag_schema_id ||
    submission.tag_schema_version !== task.tag_schema_version
  ) {
    contractMismatch("提交版本与当前任务、修订或标签结构不一致。");
  }
  return submission;
}

export async function reviewRuntimeAnnotationRevision(
  scope: RuntimeAnnotationScope,
  task: RuntimeAnnotationTask,
  submission: RuntimeAnnotationSubmission,
  decision: RuntimeReviewDecision,
  comment: string,
): Promise<RuntimeAnnotationTask> {
  if (
    task.status !== "SUBMITTED" ||
    task.current_submission_id !== submission.submission_id ||
    task.submitted_revision !== submission.revision ||
    (decision !== "APPROVE" && comment.trim().length === 0)
  ) {
    contractMismatch("当前任务、审核意见或提交版本不允许创建审核决定。");
  }
  const body = {
    revision: submission.revision,
    submission_id: submission.submission_id,
    decision,
    comment,
  } satisfies components["schemas"]["ReviewRequest"];
  const reviewedTask = await request<components["schemas"]["AnnotationTask"]>({
    method: "POST",
    path: `/annotation-tasks/${encoded(task.task_id)}/reviews`,
    scope: scopeForRequest(scope),
    ifMatch: task.etag,
    body,
  });
  assertTaskIdentity(reviewedTask, scope, task.task_id);
  return reviewedTask;
}

export function createRuntimeAnnotationCommands(
  scope: RuntimeAnnotationScope,
): RuntimeAnnotationCommands {
  return {
    saveDraft: (task, draft, tags, episodeOutcome) =>
      saveRuntimeAnnotationDraft(scope, task, draft, tags, episodeOutcome),
    submit: (task, revision) =>
      submitRuntimeAnnotationRevision(scope, task, revision),
    review: (task, submission, decision, comment) =>
      reviewRuntimeAnnotationRevision(
        scope,
        task,
        submission,
        decision,
        comment,
      ),
    claim: (task) => claimRuntimeAnnotationTask(scope, task),
    reopen: (task) => reopenRuntimeAnnotationTask(scope, task),
    restoreRevision: (task, targetRevision) =>
      restoreRuntimeAnnotationRevision(scope, task, targetRevision),
  };
}

