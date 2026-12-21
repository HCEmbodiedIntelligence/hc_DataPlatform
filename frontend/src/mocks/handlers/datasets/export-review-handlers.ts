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
  handlerState,
  recordIdempotency,
  returnReviewPath,
  validate,
  validateKnownPath,
  validateReturnBody,
  waitScenario,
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
