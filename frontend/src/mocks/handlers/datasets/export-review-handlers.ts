import { http, HttpResponse } from "msw";
import { getDatasetScenario } from "../../scenarios/datasets";
import { datasetFixtureScope, datasetIds } from "../../fixtures/datasets/core";
import {
  approveResultFixture,
  asyncJobAcceptedFixture,
  deletionPreflightFixture,
  readyVersionWire,
  responseMeta,
  returnResultFixture,
  returnedVersionWire,
  reviewChecksFixture,
  reviewingVersionWire,
  sharedJobFixture,
} from "../../fixtures/datasets/core";
import {
  api,
  approveReviewPath,
  datasetJobIds,
  error,
  exportCancelPath,
  exportJobs,
  exportPolls,
  exportRetryPath,
  handlerState,
  mockExportJob,
  recordIdempotency,
  resolveExportJobId,
  returnReviewPath,
  validate,
  validateExportScope,
  validateKnownPath,
  validateReturnBody,
  waitScenario,
  type MockExportFormat,
  type MockExportJob,
} from "./handler-support";

export const exportAndReviewHandlers = [
  http.post(
    `${api}/datasets/:datasetId/versions/:versionId/review-checks`,
    ({ request, params }) => {
      const invalid =
        validate(request, params, false, true) ?? validateKnownPath(params);
      if (invalid) return invalid;
      if (handlerState.reviewOutcome)
        return error(
          409,
          "VERSION_STATE_CONFLICT",
          "Version 已存在最终 Review 决定",
        );
      if (getDatasetScenario() === "permission-revoked")
        return error(403, "FORBIDDEN", "权限已撤销");
      if (getDatasetScenario() === "preflight-blocked")
        return HttpResponse.json({
          ...reviewChecksFixture,
          data: {
            ...reviewChecksFixture.data,
            blockers: [{ code: "ACTIVE_JOB", message: "存在运行中的任务" }],
          },
        });
      if (getDatasetScenario() === "token-expired")
        return HttpResponse.json({
          ...reviewChecksFixture,
          data: {
            ...reviewChecksFixture.data,
            review_token_expires_at: "2026-08-01T00:00:00Z",
          },
        });
      return HttpResponse.json(reviewChecksFixture);
    },
  ),
  http.post(approveReviewPath, async ({ request, params }) => {
    const invalid =
      validate(request, params, true, true) ?? validateKnownPath(params);
    if (invalid) return invalid;
    await waitScenario();
    const s = getDatasetScenario();
    if (s === "etag-conflict" || s === "conflict")
      return error(412, "PRECONDITION_FAILED", "ETag 已变化");
    if (s === "permission-revoked")
      return error(403, "FORBIDDEN", "预检后权限已撤销");
    if (s === "atomic-failure")
      return error(500, "SERVER_ERROR", "原子事务已整体回滚");
    const replayConflict = await recordIdempotency(request);
    if (replayConflict) return replayConflict;
    handlerState.reviewOutcome = "APPROVED";
    return HttpResponse.json(
      {
        ...approveResultFixture,
        output_version: {
          ...approveResultFixture.output_version,
          id: String(params.versionId),
        },
        review_decision: {
          ...approveResultFixture.review_decision,
          output_version_id: String(params.versionId),
        },
      },
      { status: 202 },
    );
  }),
  http.post(returnReviewPath, async ({ request, params }) => {
    const invalid =
      validate(request, params, true, true) ?? validateKnownPath(params);
    if (invalid) return invalid;
    await waitScenario();
    const bodyInvalid = await validateReturnBody(request);
    if (bodyInvalid) return bodyInvalid;
    const s = getDatasetScenario();
    if (s === "etag-conflict" || s === "conflict")
      return error(412, "PRECONDITION_FAILED", "ETag 已变化", {
        latest_resource_ref: {
          dataset_id: datasetIds.dataset,
          version_id: datasetIds.reviewing,
          etag: '"version-review-rv-5"',
        },
      });
    if (s === "permission-revoked")
      return error(403, "FORBIDDEN", "预检后权限已撤销");
    if (s === "atomic-failure")
      return error(500, "SERVER_ERROR", "原子事务已整体回滚");
    const replayConflict = await recordIdempotency(request);
    if (replayConflict) return replayConflict;
    const body = (await request.clone().json()) as {
      findings: Array<Record<string, string>>;
    };
    const findings = body.findings.map((finding, index) => ({
      ...returnResultFixture.data.findings[0],
      ...finding,
      id: `review_finding_fx_${index + 1}`,
    }));
    if (s === "return-partial-response")
      return HttpResponse.json({
        ...returnResultFixture,
        data: { ...returnResultFixture.data, successor_draft_id: undefined },
      });
    handlerState.reviewOutcome = "RETURNED";
    return HttpResponse.json({
      ...returnResultFixture,
      data: {
        ...returnResultFixture.data,
        output_version: {
          ...returnResultFixture.data.output_version,
          id: String(params.versionId),
        },
        review_decision: {
          ...returnResultFixture.data.review_decision,
          output_version_id: String(params.versionId),
        },
        findings,
        review_finding_ids: findings.map((finding) => finding.id),
        returned_from_version_id: String(params.versionId),
      },
    });
  }),
  http.post(
    `${api}/datasets/:datasetId/deletion-checks`,
    ({ request, params }) => {
      const invalid =
        validate(request, params, true, true) ?? validateKnownPath(params);
      if (invalid) return invalid;
      return HttpResponse.json({
        ...deletionPreflightFixture,
        resource_type: "DATASET",
        resource_id: String(params.datasetId),
      });
    },
  ),
  http.post(
    `${api}/datasets/:datasetId/versions/:versionId/deletion-checks`,
    ({ request, params }) => {
      const invalid =
        validate(request, params, true, true) ?? validateKnownPath(params);
      if (invalid) return invalid;
      return HttpResponse.json({
        ...deletionPreflightFixture,
        resource_id: String(params.versionId),
      });
    },
  ),
  http.post(
    `${api}/datasets/:datasetId/versions/:versionId/diff-jobs`,
    ({ request, params }) => {
      const invalid =
        validate(request, params, true, true) ?? validateKnownPath(params);
      if (invalid) return invalid;
      return HttpResponse.json(asyncJobAcceptedFixture, { status: 202 });
    },
  ),
  http.post(
    "*/datasets/:datasetId/versions/:versionId/exports",
    async ({ request, params }) => {
      const invalid =
        validateExportScope(request, params) ??
        (await recordIdempotency(request));
      if (invalid) return invalid;
      const body = (await request
        .clone()
        .json()
        .catch(() => null)) as {
        project_id?: string;
        format?: string;
      } | null;
      if (body?.project_id !== datasetFixtureScope.project_id)
        return error(404, "NOT_FOUND", "导出项目与当前 Scope 不一致");
      if (body.format !== "lance_snapshot" && body.format !== "lerobot_v3")
        return error(422, "VALIDATION_ERROR", "不支持的导出格式");
      const job = mockExportJob(
        String(params.datasetId),
        String(params.versionId),
        body.format,
      );
      exportJobs.set(job.job_id, job);
      exportPolls.set(job.job_id, 0);
      return HttpResponse.json(job, { status: 202 });
    },
  ),
  http.get(
    "*/datasets/:datasetId/versions/:versionId/exports/:jobId/download",
    ({ request, params }) => {
      const invalid = validateExportScope(request, params);
      if (invalid) return invalid;
      const jobId = resolveExportJobId(String(params.jobId));
      const job = exportJobs.get(jobId);
      if (!job) return error(404, "NOT_FOUND", "导出任务不存在");
      if (job.status !== "SUCCEEDED" || !job.result)
        return error(409, "EXPORT_NOT_READY", "导出产物尚未生成");
      return HttpResponse.json({
        job_id: job.job_id,
        format: job.format,
        download_url: `https://download.fixture.invalid/${encodeURIComponent(job.job_id)}.zip`,
        expires_at: "2026-08-26T03:30:00Z",
        artifact_content_hash: job.result.artifact_content_hash,
        media_type: job.result.media_type,
      });
    },
  ),
  http.get(
    "*/datasets/:datasetId/versions/:versionId/exports/:jobId",
    ({ request, params }) => {
      const invalid = validateExportScope(request, params);
      if (invalid) return invalid;
      const jobId = resolveExportJobId(String(params.jobId));
      const current = exportJobs.get(jobId);
      if (!current) return error(404, "NOT_FOUND", "导出任务不存在");
      if (["SUCCEEDED", "FAILED", "CANCELLED"].includes(current.status))
        return HttpResponse.json(current);
      const poll = (exportPolls.get(jobId) ?? 0) + 1;
      exportPolls.set(jobId, poll);
      const failed = getDatasetScenario() === "job-failed";
      const next: MockExportJob = failed
        ? {
            ...current,
            status: "FAILED",
            stage: "PACKAGE_FAILED",
            progress: {
              phase: "生成数据包失败",
              completed_phases: 2,
              total_phases: 4,
            },
            error_code: "EXPORT_PACKAGE_FAILED",
            error_message: "Fixture 模拟的导出任务失败。",
            updated_at: "2026-08-26T02:03:00Z",
          }
        : poll < 2
          ? {
              ...current,
              status: "RUNNING",
              stage: "BUILDING_PACKAGE",
              progress: {
                phase: "生成数据包",
                completed_phases: 2,
                total_phases: 4,
              },
              updated_at: "2026-08-26T02:02:00Z",
            }
          : {
              ...current,
              status: "SUCCEEDED",
              stage: "COMPLETED",
              progress: {
                phase: "导出完成",
                completed_phases: 4,
                total_phases: 4,
              },
              result: {
                format: current.format,
                project_id: current.project_id,
                dataset_id: current.dataset_id,
                dataset_version: current.dataset_version,
                manifest_content_hash: "d".repeat(64),
                attempt_id: current.attempt_id,
                artifact_content_hash: "e".repeat(64),
                row_count: 1,
                media_type: "application/zip",
              },
              updated_at: "2026-08-26T02:04:00Z",
            };
      exportJobs.set(jobId, next);
      return HttpResponse.json(next);
    },
  ),
  http.post(exportCancelPath, ({ request, params }) => {
    const invalid = validateExportScope(request, params);
    if (invalid) return invalid;
    const jobId = resolveExportJobId(String(params.jobId));
    const current = exportJobs.get(jobId);
    if (!current) return error(404, "NOT_FOUND", "导出任务不存在");
    const cancelled: MockExportJob = {
      ...current,
      status: "CANCELLED",
      stage: "CANCELLED",
      cancellation_requested: true,
      updated_at: "2026-08-26T02:02:30Z",
    };
    exportJobs.set(jobId, cancelled);
    return HttpResponse.json(cancelled);
  }),
  http.post(exportRetryPath, async ({ request, params }) => {
    const invalid =
      validateExportScope(request, params) ??
      (await recordIdempotency(request));
    if (invalid) return invalid;
    const jobId = resolveExportJobId(String(params.jobId));
    const current = exportJobs.get(jobId);
    if (!current) return error(404, "NOT_FOUND", "导出任务不存在");
    const retried = mockExportJob(
      current.dataset_id,
      current.dataset_version,
      current.format,
    );
    exportJobs.set(retried.job_id, retried);
    exportPolls.set(retried.job_id, 0);
    return HttpResponse.json(retried, { status: 202 });
  }),
  http.get("*/api/v1/jobs/:jobId", ({ request, params }) => {
    const jobId = String(params.jobId);
    if (!datasetJobIds.has(jobId)) return undefined;
    if (!request.headers.get("X-Client-Version"))
      return error(400, "MISSING_HEADER", "缺少 X-Client-Version");
    handlerState.jobPoll += 1;
    const status =
      getDatasetScenario() === "job-failed"
        ? "FAILED"
        : handlerState.jobPoll === 1
          ? "QUEUED"
          : handlerState.jobPoll === 2
            ? "RUNNING"
            : "SUCCEEDED";
    return HttpResponse.json({
      ...sharedJobFixture,
      job_id: jobId,
      status,
      resource_version: String(Math.min(handlerState.jobPoll, 3)),
    });
  }),
];
