import { http, HttpResponse } from "msw";
import { getDatasetScenario } from "../scenarios/datasets";
import {
  approveResultFixture,
  datasetBootstrapFixture,
  datasetFixtureScope,
  datasetFacetsFixture,
  datasetIds,
  datasetListFixture,
  datasetSummaryFixture,
  datasetVersionCapacityFixture,
  datasetVersionSchemaFixture,
  datasetWire,
  datasetsPageCapabilitiesFixture,
  episodePageFixture,
  episodeRevisionFixture,
  manifestFixture,
  operationalInventoryFixture,
  readyVersionWire,
  returnResultFixture,
  requiredStorageFixture,
  responseMeta,
  returnedVersionWire,
  reviewingVersionWire,
  sourceProvenanceFixture,
  versionBootstrapFixture,
  versionPageFixture,
  versionSchemaFixture,
} from "../fixtures/datasets/core";
import { exportAndReviewHandlers } from "./datasets/export-review-handlers";
import {
  api,
  error,
  handlerState,
  idempotency,
  mockExportJob,
  readFailure,
  recordIdempotency,
  resetDatasetHandlerState,
  validate,
  validateKnownPath,
  validateQuery,
  waitScenario,
} from "./datasets/handler-support";

export const datasetHandlers = [
  http.post(
    /.*\/projects\/[^/]+\/datasets:display-labels$/u,
    async ({ request }) => {
      const body = (await request.json()) as {
        references: { kind: string; id: string; dataset_id?: string }[];
      };
      return HttpResponse.json({
        items: body.references.flatMap((ref) => {
          const dataset = datasetListFixture.items.find(
            (item) => item.dataset_id === ref.id,
          );
          if (ref.kind !== "dataset" || !dataset) return [];
          return [
            {
              ...ref,
              dataset_id: null,
              label: dataset.name,
              description_label: "数据集说明",
            },
          ];
        }),
      });
    },
  ),
  http.get("*/datasets/export-formats", ({ request }) => {
    if (
      new URL(request.url).searchParams.get("project_id") !==
      datasetFixtureScope.project_id
    )
      return error(403, "FORBIDDEN", "导出项目与当前 Scope 不一致");
    return HttpResponse.json({
      items: [
        {
          format: "lance_snapshot",
          implementation_version: "lance-snapshot/v1",
          display_name: "Lance 数据文件",
          description: "导出所选 Episode 的对齐 Step，并保留 rollout_id。",
          required_inputs: ["frozen-manifest/v1", "synchronized-steps/v1"],
          available: true,
          missing_inputs: [],
        },
        {
          format: "lerobot_v3",
          implementation_version: "lerobot-materialized-v4-holobrain",
          display_name: "LeRobot v3",
          description:
            "所选历史 Episode 的数值与媒体文件，生成 LeRobot v3 目录。",
          required_inputs: ["frozen-manifest/v1", "synchronized-steps/v1"],
          available: true,
          missing_inputs: [],
        },
      ],
    });
  }),
  http.get(`${api}/datasets\\:page-capabilities`, ({ request, params }) => {
    const invalid = validate(request, params);
    if (invalid) return invalid;
    const failed = readFailure();
    if (failed) return failed;
    return HttpResponse.json(datasetsPageCapabilitiesFixture);
  }),
  http.get(`${api}/datasets\\:summary`, ({ request, params }) => {
    const invalid = validate(request, params);
    if (invalid) return invalid;
    if (getDatasetScenario() === "partial-error")
      return error(500, "SERVER_ERROR", "Summary 区域不可用");
    const empty =
      getDatasetScenario() === "empty" ||
      getDatasetScenario() === "filtered-empty";
    return HttpResponse.json(
      empty
        ? {
            ...datasetSummaryFixture,
            data: {
              ...datasetSummaryFixture.data,
              dataset_count: "0",
              episode_count: "0",
              pending_review_version_count: "0",
              returned_version_count: "0",
              actionable_draft_count: "0",
            },
          }
        : datasetSummaryFixture,
    );
  }),
  http.get(`${api}/datasets\\:facets`, ({ request, params }) => {
    const invalid = validate(request, params);
    if (invalid) return invalid;
    if (getDatasetScenario() === "partial-error")
      return error(500, "SERVER_ERROR", "Facets 区域不可用");
    return HttpResponse.json(datasetFacetsFixture);
  }),
  http.get(`${api}/datasets`, async ({ request, params }) => {
    const invalid =
      validate(request, params) ??
      validateQuery(request, [
        "q",
        "robot_model_id",
        "robot_id",
        "collection_task_id",
        "task",
        "tag",
        "scene",
        "asset_state",
        "workflow_state",
        "storage_class",
        "channels",
        "channel_match",
        "created_from",
        "created_to",
        "sort",
        "after",
        "before",
        "limit",
      ]);
    if (invalid) return invalid;
    const url = new URL(request.url);
    if (
      ![
        "activity_at:desc,dataset_id:desc",
        "created_at:desc,dataset_id:desc",
        "name:asc,dataset_id:asc",
      ].includes(url.searchParams.get("sort") ?? "")
    )
      return error(400, "INVALID_FILTER", "sort 缺少稳定 ID tie-breaker");
    if (!["20", "50", "100"].includes(url.searchParams.get("limit") ?? ""))
      return error(400, "INVALID_FILTER", "limit 不在白名单");
    await waitScenario();
    const failed = readFailure();
    if (failed) return failed;
    const s = getDatasetScenario();
    if (s === "contract-mismatch")
      return HttpResponse.json({
        ...datasetListFixture,
        leaked_signed_url: "https://fixture.invalid/leak",
      });
    if (s === "unknown-enum")
      return HttpResponse.json({
        ...datasetListFixture,
        items: [
          {
            ...datasetListFixture.items[0],
            current_version: {
              ...datasetListFixture.items[0].current_version,
              kind: "FUTURE_KIND",
            },
          },
        ],
      });
    if (
      s === "empty" ||
      s === "filtered-empty" ||
      url.searchParams.get("q") === "missing" ||
      (url.searchParams.has("tag") &&
        !datasetWire.labels.some((label) =>
          label
            .toLowerCase()
            .includes((url.searchParams.get("tag") ?? "").toLowerCase()),
        )) ||
      (url.searchParams.has("task") &&
        url.searchParams.get("task") !== episodePageFixture.items[0]?.task) ||
      (url.searchParams.has("collection_task_id") &&
        url.searchParams.get("collection_task_id") !==
          datasetListFixture.items[0]?.collection_task_id)
    )
      return HttpResponse.json({ ...datasetListFixture, items: [] });
    if (
      url.searchParams.has("task") ||
      url.searchParams.has("collection_task_id")
    ) {
      return HttpResponse.json({
        ...datasetListFixture,
        items: [datasetListFixture.items[0]],
      });
    }
    if (s === "cursor-pagination") {
      const secondWindow = url.searchParams.get("after") === "cursor_fx_next";
      return HttpResponse.json({
        ...datasetListFixture,
        items: secondWindow
          ? [datasetListFixture.items[1]]
          : [datasetListFixture.items[0]],
        page_info: secondWindow
          ? {
              ...datasetListFixture.page_info,
              before: "cursor_fx_previous",
              has_previous: true,
            }
          : {
              ...datasetListFixture.page_info,
              after: "cursor_fx_next",
              has_next: true,
            },
      });
    }
    return HttpResponse.json(datasetListFixture);
  }),
  http.post(`${api}/datasets`, async ({ request, params }) => {
    const invalid = validate(request, params, true);
    if (invalid) return invalid;
    await waitScenario();
    if (getDatasetScenario() === "validation-error")
      return error(422, "VALIDATION_ERROR", "字段校验失败", {
        field_errors: [
          { path: "/name", code: "REQUIRED", message: "名称必填" },
        ],
        operation_errors: [{ code: "CREATE_INVALID", message: "无法创建" }],
      });
    const bodyText = await request.clone().text();
    const key = request.headers.get("Idempotency-Key")!;
    const previous = idempotency.get(key);
    if (previous && previous !== bodyText)
      return error(409, "IDEMPOTENCY_MISMATCH", "同一幂等键的 Body 不同");
    idempotency.set(key, bodyText);
    return HttpResponse.json(
      { data: datasetWire, meta: responseMeta("req_fx_dataset_create") },
      {
        status: previous ? 200 : 201,
        headers: previous ? { "Idempotency-Replayed": "true" } : {},
      },
    );
  }),
  http.get(
    `${api}/datasets/:datasetId/bootstrap`,
    async ({ request, params }) => {
      const invalid = validate(request, params) ?? validateKnownPath(params);
      if (invalid) return invalid;
      await waitScenario();
      const failed = readFailure(true);
      if (failed) return failed;
      return HttpResponse.json(datasetBootstrapFixture);
    },
  ),
  http.get(`${api}/datasets/:datasetId/versions`, ({ request, params }) => {
    const invalid =
      validate(request, params) ??
      validateKnownPath(params) ??
      validateQuery(request, [
        "q",
        "version_kind",
        "version_status",
        "sort",
        "after",
        "before",
        "limit",
      ]);
    if (invalid) return invalid;
    if (getDatasetScenario() === "partial-error")
      return error(500, "SERVER_ERROR", "Versions 区域不可用");
    const versionStatus = new URL(request.url).searchParams.get(
      "version_status",
    );
    const items =
      versionStatus === "READY"
        ? [readyVersionWire]
        : versionStatus === "REVIEWING"
          ? [reviewingVersionWire]
          : versionStatus === "RETURNED"
            ? [returnedVersionWire]
            : versionPageFixture.items;
    return HttpResponse.json(
      getDatasetScenario() === "empty"
        ? { ...versionPageFixture, items: [] }
        : { ...versionPageFixture, items },
    );
  }),
  http.get(
    `${api}/datasets/:datasetId/versions/:versionId/episodes`,
    ({ request, params }) => {
      const invalid =
        validate(request, params) ??
        validateKnownPath(params) ??
        validateQuery(request, [
          "snapshot_token",
          "q",
          "task",
          "robot_id",
          "success_state",
          "started_from",
          "started_to",
          "included",
          "review_status",
          "has_finding",
          "change_type",
          "sort",
          "after",
          "before",
          "limit",
        ]);
      if (invalid) return invalid;
      const requestedTask = new URL(request.url).searchParams.get("task");
      return HttpResponse.json(
        getDatasetScenario() === "empty" ||
          (requestedTask !== null &&
            requestedTask !== episodePageFixture.items[0]?.task)
          ? { ...episodePageFixture, items: [] }
          : {
              ...episodePageFixture,
              items: episodePageFixture.items.map((item) => ({
                ...item,
                version_id: String(params.versionId),
              })),
            },
      );
    },
  ),
  http.get(
    `${api}/datasets/:datasetId/versions/:versionId/schema-summary`,
    ({ request, params }) => {
      const invalid = validate(request, params);
      if (invalid) return invalid;
      if (getDatasetScenario() === "partial-error")
        return error(500, "SERVER_ERROR", "数据结构区域不可用");
      return HttpResponse.json({
        ...datasetVersionSchemaFixture,
        data: {
          ...datasetVersionSchemaFixture.data,
          dataset_id: String(params.datasetId),
          version_id: String(params.versionId),
        },
      });
    },
  ),
  http.get(
    `${api}/datasets/:datasetId/versions/:versionId/source-provenance`,
    ({ request, params }) => {
      const invalid = validate(request, params);
      if (invalid) return invalid;
      if (getDatasetScenario() === "partial-error")
        return error(500, "SERVER_ERROR", "Sources 区域不可用");
      return HttpResponse.json({
        ...sourceProvenanceFixture,
        items: sourceProvenanceFixture.items.map((item) => ({
          ...item,
          dataset_id: String(params.datasetId),
          version_id: String(params.versionId),
        })),
      });
    },
  ),
  http.get(
    `${api}/datasets/:datasetId/versions/:versionId/capacity-facts`,
    ({ request, params }) => {
      const invalid = validate(request, params);
      if (invalid) return invalid;
      if (getDatasetScenario() === "partial-error")
        return error(500, "SERVER_ERROR", "Capacity 区域不可用");
      const data = {
        ...datasetVersionCapacityFixture.data,
        dataset_id: String(params.datasetId),
        version_id: String(params.versionId),
      };
      return HttpResponse.json(
        getDatasetScenario() === "unknown-enum"
          ? {
              ...datasetVersionCapacityFixture,
              data: { ...data, state: "FUTURE_STATE" },
            }
          : { ...datasetVersionCapacityFixture, data },
      );
    },
  ),
  http.get(
    `${api}/datasets/:datasetId/versions/:versionId/bootstrap`,
    async ({ request, params }) => {
      const invalid = validate(request, params) ?? validateKnownPath(params);
      if (invalid) return invalid;
      await waitScenario();
      const failed = readFailure(true);
      if (failed) return failed;
      const requestedVersionId = String(params.versionId);
      let version: Record<string, unknown> = {
        ...versionBootstrapFixture.data.version,
        version_id: requestedVersionId,
      };
      if (requestedVersionId === datasetIds.returned)
        version = returnedVersionWire;
      if (
        requestedVersionId === datasetIds.reviewing &&
        handlerState.reviewOutcome === "APPROVED"
      ) {
        version = {
          ...reviewingVersionWire,
          version_token: approveResultFixture.output_version.version_token,
          etag: '"version-review-rv-5"',
          delivery_status: "GENERATING",
          approved_review_decision_id: approveResultFixture.review_decision.id,
          allowed_actions: [],
        };
      }
      if (
        requestedVersionId === datasetIds.reviewing &&
        handlerState.reviewOutcome === "RETURNED"
      ) {
        version = {
          ...returnedVersionWire,
          version_id: datasetIds.reviewing,
          display_version: reviewingVersionWire.display_version,
          created_at: reviewingVersionWire.created_at,
          version_token: returnResultFixture.data.output_version.version_token,
          returned_from_version_id: datasetIds.reviewing,
        };
      }
      if (getDatasetScenario() === "unknown-enum")
        version = { ...version, status: "FUTURE_REVIEW_STATE" };
      return HttpResponse.json({
        ...versionBootstrapFixture,
        data: {
          ...versionBootstrapFixture.data,
          version_id: requestedVersionId,
          version,
        },
      });
    },
  ),
  http.get(
    `${api}/datasets/:datasetId/versions/:versionId/episode-revisions/:revisionId`,
    ({ request, params }) => {
      const invalid = validate(request, params);
      if (invalid) return invalid;
      if (!new URL(request.url).searchParams.get("snapshot_token"))
        return error(400, "SNAPSHOT_REQUIRED", "缺少 snapshot_token");
      return HttpResponse.json({
        ...episodeRevisionFixture,
        data: {
          ...episodeRevisionFixture.data,
          version_id: String(params.versionId),
          revision_id: String(params.revisionId),
        },
      });
    },
  ),
  http.get(
    `${api}/datasets/:datasetId/versions/:versionId/manifest`,
    ({ request, params }) => {
      const invalid = validate(request, params);
      if (invalid) return invalid;
      if (getDatasetScenario() === "partial-error")
        return error(500, "SERVER_ERROR", "数据清单区域不可用");
      return HttpResponse.json({
        ...manifestFixture,
        version_id: String(params.versionId),
      });
    },
  ),
  http.get(
    `${api}/datasets/:datasetId/versions/:versionId/schema`,
    ({ request, params }) => {
      const invalid = validate(request, params) ?? validateKnownPath(params);
      if (invalid) return invalid;
      const snapshotToken = new URL(request.url).searchParams.get(
        "snapshot_token",
      );
      if (!snapshotToken)
        return error(400, "SNAPSHOT_REQUIRED", "缺少 snapshot_token");
      return HttpResponse.json({
        ...versionSchemaFixture,
        data: {
          ...versionSchemaFixture.data,
          dataset_id: String(params.datasetId),
          version_id: String(params.versionId),
          snapshot_token: snapshotToken,
        },
      });
    },
  ),
  http.get(
    `${api}/datasets/:datasetId/versions/:versionId/required-storage`,
    ({ request, params }) => {
      const invalid = validate(request, params) ?? validateKnownPath(params);
      if (invalid) return invalid;
      if (!new URL(request.url).searchParams.get("snapshot_token"))
        return error(400, "SNAPSHOT_REQUIRED", "缺少 snapshot_token");
      return HttpResponse.json({
        ...requiredStorageFixture,
        items: requiredStorageFixture.items.map((item) => ({
          ...item,
          dataset_id: String(params.datasetId),
          version_id: String(params.versionId),
        })),
      });
    },
  ),
  http.get(
    `${api}/datasets/:datasetId/versions/:versionId/operational-inventory`,
    ({ request, params }) => {
      const invalid = validate(request, params) ?? validateKnownPath(params);
      if (invalid) return invalid;
      const operationalRevision = new URL(request.url).searchParams.get(
        "operational_revision",
      );
      if (!operationalRevision)
        return error(
          400,
          "OPERATIONAL_REVISION_REQUIRED",
          "缺少 operational_revision",
        );
      return HttpResponse.json({
        ...operationalInventoryFixture,
        items: operationalInventoryFixture.items.map((item) => ({
          ...item,
          dataset_id: String(params.datasetId),
          version_id: String(params.versionId),
          operational_revision: operationalRevision,
        })),
      });
    },
  ),
  ...exportAndReviewHandlers,
];

export { resetDatasetHandlerState };
export default datasetHandlers;
