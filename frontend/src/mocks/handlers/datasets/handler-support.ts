import { delay, HttpResponse } from "msw";
import {
  getDatasetScenario,
  resetDatasetScenario,
} from "../../scenarios/datasets";
import {
  datasetFixtureScope,
  datasetIds,
} from "../../fixtures/datasets/core";

export const api = "*/projects/:projectId";
export const returnReviewPath =
  /.*\/projects\/(?<projectId>[^/]+)\/datasets\/(?<datasetId>[^/]+)\/versions\/(?<versionId>[^/]+):return$/u;
export const approveReviewPath =
  /.*\/projects\/(?<projectId>[^/]+)\/datasets\/(?<datasetId>[^/]+)\/versions\/(?<versionId>[^/]+):approve$/u;
export const exportCancelPath =
  /.*\/datasets\/(?<datasetId>[^/]+)\/versions\/(?<versionId>[^/]+)\/exports\/(?<jobId>[^/]+):cancel$/u;
export const exportRetryPath =
  /.*\/datasets\/(?<datasetId>[^/]+)\/versions\/(?<versionId>[^/]+)\/exports\/(?<jobId>[^/]+):retry$/u;

export const idempotency = new Map<string, string>();
export const datasetJobIds = new Set([
  "job_fx_manifest_materialization",
  "job_fx_version_diff",
]);

export type MockExportStatus =
  | "PENDING"
  | "RUNNING"
  | "SUCCEEDED"
  | "FAILED"
  | "CANCELLED";
export type MockExportFormat = "lance_snapshot" | "lerobot_v3";
export type MockExportJob = {
  job_id: string;
  project_id: string;
  dataset_id: string;
  dataset_version: string;
  format: MockExportFormat;
  attempt_id: string;
  status: MockExportStatus;
  stage: string;
  progress: { phase: string; completed_phases: number; total_phases: number };
  cancellation_requested: boolean;
  result?: null | {
    format: MockExportFormat;
    project_id: string;
    dataset_id: string;
    dataset_version: string;
    manifest_content_hash: string;
    attempt_id: string;
    artifact_content_hash: string;
    row_count: number;
    media_type: string;
  };
  error_code?: string | null;
  error_message?: string | null;
  created_at: string;
  updated_at: string;
};

export const exportJobs = new Map<string, MockExportJob>();
export const exportPolls = new Map<string, number>();

export const handlerState: {
  jobPoll: number;
  reviewOutcome: "APPROVED" | "RETURNED" | null;
  exportSequence: number;
} = {
  jobPoll: 0,
  reviewOutcome: null,
  exportSequence: 0,
};

export function error(
  status: number,
  code: string,
  message: string,
  extras: Record<string, unknown> = {},
) {
  return HttpResponse.json(
    {
      error: {
        code,
        message,
        field_errors: [],
        operation_errors: [],
        blocked_reasons: [],
        request_id: `req_fx_${code.toLowerCase()}`,
        retryable: status >= 500,
        ...extras,
      },
    },
    { status },
  );
}

export function validate(
  request: Request,
  params: Record<string, string | readonly string[] | undefined>,
  write = false,
  etag = false,
): Response | null {
  if (params.projectId !== datasetFixtureScope.project_id)
    return error(404, "NOT_FOUND", "资源不属于当前 Scope");
  if (!request.headers.get("X-Client-Version"))
    return error(400, "MISSING_HEADER", "缺少 X-Client-Version");
  if (
    request.headers.get("X-Organization-Id") !==
    datasetFixtureScope.organization_id
  )
    return error(400, "SCOPE_HEADER_MISMATCH", "Organization Header 不一致");
  if (request.headers.get("X-Project-Id") !== datasetFixtureScope.project_id)
    return error(400, "SCOPE_HEADER_MISMATCH", "Project Header 不一致");
  if (request.headers.get("X-Region-Code") !== datasetFixtureScope.region_code)
    return error(400, "SCOPE_HEADER_MISMATCH", "Region Header 不一致");
  const url = new URL(request.url);
  if (url.searchParams.has("after") && url.searchParams.has("before"))
    return error(400, "INVALID_CURSOR", "after 与 before 互斥");
  if (write && !request.headers.get("Idempotency-Key"))
    return error(400, "IDEMPOTENCY_KEY_REQUIRED", "缺少 Idempotency-Key");
  if (etag && !request.headers.get("If-Match"))
    return error(428, "PRECONDITION_REQUIRED", "缺少 If-Match");
  return null;
}
export function validateKnownPath(
  params: Record<string, string | readonly string[] | undefined>,
): Response | null {
  if (
    params.datasetId &&
    ![datasetIds.dataset, datasetIds.empty].includes(
      String(params.datasetId) as
        | typeof datasetIds.dataset
        | typeof datasetIds.empty,
    )
  ) {
    return error(404, "DATASET_NOT_FOUND", "Dataset 不存在");
  }
  if (
    params.versionId &&
    ![datasetIds.reviewing, datasetIds.returned, datasetIds.ready].includes(
      String(params.versionId) as
        | typeof datasetIds.reviewing
        | typeof datasetIds.returned
        | typeof datasetIds.ready,
    )
  ) {
    return error(404, "VERSION_NOT_FOUND", "Version 不存在");
  }
  if (params.episodeId && params.episodeId !== datasetIds.episode)
    return error(404, "EPISODE_NOT_FOUND", "Episode 不存在");
  if (params.revisionId && params.revisionId !== datasetIds.revision)
    return error(404, "REVISION_NOT_FOUND", "Revision 不存在");
  return null;
}
export function validateQuery(
  request: Request,
  allowed: readonly string[],
): Response | null {
  const allowedKeys = new Set(allowed);
  for (const key of new URL(request.url).searchParams.keys()) {
    if (!allowedKeys.has(key))
      return error(400, "UNKNOWN_QUERY_PARAMETER", `不支持的 Query: ${key}`);
  }
  return null;
}
export function validateExportScope(
  request: Request,
  params: Record<string, string | readonly string[] | undefined>,
): Response | null {
  if (!request.headers.get("X-Client-Version"))
    return error(400, "MISSING_HEADER", "缺少 X-Client-Version");
  if (
    request.headers.get("X-Organization-Id") !==
    datasetFixtureScope.organization_id
  )
    return error(400, "SCOPE_HEADER_MISMATCH", "Organization Header 不一致");
  if (request.headers.get("X-Project-Id") !== datasetFixtureScope.project_id)
    return error(400, "SCOPE_HEADER_MISMATCH", "Project Header 不一致");
  if (request.headers.get("X-Region-Code") !== datasetFixtureScope.region_code)
    return error(400, "SCOPE_HEADER_MISMATCH", "Region Header 不一致");
  const projectId = new URL(request.url).searchParams.get("project_id");
  if (projectId !== null && projectId !== datasetFixtureScope.project_id)
    return error(404, "NOT_FOUND", "导出任务不属于当前项目");
  return validateKnownPath(params);
}
export function mockExportJob(
  datasetId: string,
  versionId: string,
  format: MockExportFormat,
): MockExportJob {
  handlerState.exportSequence += 1;
  const attemptId = `attempt_fx_${handlerState.exportSequence}`;
  const jobId = `export:v1:${datasetFixtureScope.project_id}:${encodeURIComponent(
    `${datasetId}/${versionId}/${format}/${attemptId}`,
  )}`;
  const createdAt = new Date(
    Date.UTC(2026, 7, 26, 2, handlerState.exportSequence),
  ).toISOString();
  return {
    job_id: jobId,
    project_id: datasetFixtureScope.project_id,
    dataset_id: datasetId,
    dataset_version: versionId,
    format,
    attempt_id: attemptId,
    status: "PENDING",
    stage: "QUEUED",
    progress: { phase: "等待执行", completed_phases: 0, total_phases: 4 },
    cancellation_requested: false,
    result: null,
    error_code: null,
    error_message: null,
    created_at: createdAt,
    updated_at: createdAt,
  };
}
export function resolveExportJobId(raw: string): string {
  if (exportJobs.has(raw)) return raw;
  try {
    return decodeURIComponent(raw);
  } catch {
    return raw;
  }
}
export async function recordIdempotency(request: Request): Promise<Response | null> {
  const key = request.headers.get("Idempotency-Key");
  if (!key)
    return error(400, "IDEMPOTENCY_KEY_REQUIRED", "缺少 Idempotency-Key");
  const body = await request.clone().text();
  const previous = idempotency.get(key);
  if (previous !== undefined && previous !== body)
    return error(409, "IDEMPOTENCY_CONFLICT", "同一幂等键不能提交不同 Body");
  idempotency.set(key, body);
  return null;
}
export async function waitScenario() {
  if (getDatasetScenario() === "first-loading") await delay(2_000);
  if (getDatasetScenario() === "submitting") await delay(1_200);
}
export function readFailure(detail = false): Response | null {
  const s = getDatasetScenario();
  if (s === "forbidden") return error(403, "FORBIDDEN", "无权限");
  if (s === "fatal-error" && !detail)
    return error(500, "SERVER_ERROR", "Fixture 服务错误");
  if (s === "not-found" && detail) return error(404, "NOT_FOUND", "资源不存在");
  if (s === "gone" && detail) return error(410, "GONE", "资源已失效");
  if (s === "rate-limited") return error(429, "RATE_LIMITED", "稍后重试");
  return null;
}
export async function validateReturnBody(request: Request): Promise<Response | null> {
  const body = (await request
    .clone()
    .json()
    .catch(() => null)) as Record<string, unknown> | null;
  if (
    !body ||
    body.expected_status !== "REVIEWING" ||
    !Array.isArray(body.findings) ||
    body.findings.length < 1
  )
    return error(422, "VALIDATION_ERROR", "至少需要一条 Finding", {
      field_errors: [
        { path: "/findings", code: "MIN_ITEMS", message: "至少一条" },
      ],
      operation_errors: [
        { code: "REVIEW_RETURN_INVALID", message: "退回命令无效" },
      ],
    });
  return null;
}


export function resetDatasetHandlerState() {
  idempotency.clear();
  handlerState.jobPoll = 0;
  handlerState.reviewOutcome = null;
  exportJobs.clear();
  exportPolls.clear();
  handlerState.exportSequence = 0;
  resetDatasetScenario();
}
