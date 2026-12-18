import { request } from "../../../shared/api/http-client";
import {
  adaptDatasetBootstrap,
  adaptDatasetFacets,
  adaptDatasetListEnvelope,
  adaptDatasetsPageCapabilities,
  adaptDatasetSummary,
  adaptDatasetVersionCapacity,
  adaptDatasetVersionSchemaSummary,
  adaptSourceProvenancePage,
  adaptVersionBootstrap,
  adaptVersionPage,
} from "./adapters";
import {
  datasetBootstrapWireSchema,
  datasetFacetsEnvelopeWireSchema,
  datasetListEnvelopeWireSchema,
  datasetsPageCapabilitiesEnvelopeWireSchema,
  datasetSummaryEnvelopeWireSchema,
  publishedDatasetManifestWireSchema,
} from "./schemas/primitives";
import {
  datasetVersionCapacityWireSchema,
  datasetVersionSchemaSummaryWireSchema,
  sourceProvenancePageWireSchema,
  versionPageEnvelopeWireSchema,
} from "./schemas/wire-schemas";
import {
  createDatasetRequestWireSchema,
  datasetEnvelopeWireSchema,
  type CreateDatasetRequestWire,
} from "./schemas/review-schemas";
import type { DatasetId } from "../../../entities/dataset";
import type { DatasetVersionId } from "../../../entities/dataset-version";
import {
  aggregateQuery,
  assertPathIdentity,
  contractMismatch,
  listQuery,
  parse,
  projectId,
  projectPath,
  versionSort,
  type DatasetListApiFilters,
  type PublishDatasetVersionCommand,
  type VersionListApiFilters,
} from "./queries-support";

export type {
  DatasetListApiFilters,
  EpisodeListApiFilters,
  EpisodeRevisionHistoryApiFilters,
  PublishDatasetVersionCommand,
  VersionListApiFilters,
} from "./queries-support";

export async function fetchDatasets(
  filters: DatasetListApiFilters,
  signal?: AbortSignal,
) {
  const endpoint = projectPath("/datasets");
  const raw = await request<unknown>({
    method: "GET",
    path: endpoint,
    query: listQuery(filters),
    signal,
  });
  return adaptDatasetListEnvelope(
    parse(datasetListEnvelopeWireSchema, raw, endpoint),
  );
}

export async function fetchDatasetsPageCapabilities(signal?: AbortSignal) {
  const endpoint = projectPath("/datasets:page-capabilities");
  const raw = await request<unknown>({ method: "GET", path: endpoint, signal });
  return adaptDatasetsPageCapabilities(
    parse(datasetsPageCapabilitiesEnvelopeWireSchema, raw, endpoint).data,
  );
}

export async function fetchDatasetSummary(
  filters: DatasetListApiFilters,
  signal?: AbortSignal,
) {
  const endpoint = projectPath("/datasets:summary");
  const raw = await request<unknown>({
    method: "GET",
    path: endpoint,
    query: aggregateQuery(filters),
    signal,
  });
  return adaptDatasetSummary(
    parse(datasetSummaryEnvelopeWireSchema, raw, endpoint).data,
  );
}

export async function fetchDatasetFacets(
  filters: DatasetListApiFilters,
  signal?: AbortSignal,
) {
  const endpoint = projectPath("/datasets:facets");
  const raw = await request<unknown>({
    method: "GET",
    path: endpoint,
    query: aggregateQuery(filters),
    signal,
  });
  return adaptDatasetFacets(
    parse(datasetFacetsEnvelopeWireSchema, raw, endpoint).data,
  );
}

export async function fetchDatasetBootstrap(
  datasetId: DatasetId,
  signal?: AbortSignal,
) {
  const endpoint = projectPath(
    `/datasets/${encodeURIComponent(datasetId)}/bootstrap`,
  );
  const raw = await request<unknown>({ method: "GET", path: endpoint, signal });
  const parsed = parse(datasetBootstrapWireSchema, raw, endpoint).data;
  if (parsed.dataset.dataset_id !== datasetId) {
    contractMismatch("Dataset Bootstrap 身份与固定 Path 不一致");
  }
  return adaptDatasetBootstrap(parsed);
}

export async function fetchDatasetVersions(
  datasetId: DatasetId,
  filters: VersionListApiFilters,
  signal?: AbortSignal,
) {
  const endpoint = projectPath(
    `/datasets/${encodeURIComponent(datasetId)}/versions`,
  );
  const raw = await request<unknown>({
    method: "GET",
    path: endpoint,
    signal,
    query: {
      q: filters.q,
      versionKind: filters.versionKind?.toUpperCase(),
      versionStatus: filters.versionStatus?.toUpperCase(),
      sort: versionSort[filters.sort ?? "created-desc"],
      after: filters.after,
      before: filters.before,
      limit: filters.limit ?? 20,
    },
  });
  const parsed = parse(versionPageEnvelopeWireSchema, raw, endpoint);
  parsed.items.forEach((item) => {
    if (item.dataset_id !== datasetId) {
      contractMismatch(
        "Version 列表包含其他 Dataset 的资源",
        parsed.request_id,
      );
    }
  });
  return adaptVersionPage(parsed);
}

export async function publishDatasetVersion(
  command: PublishDatasetVersionCommand,
) {
  const endpoint = "/datasets/publications";
  const raw = await request<unknown>({
    method: "POST",
    path: endpoint,
    body: {
      project_id: projectId(),
      dataset_id: command.datasetId,
      dataset_version: command.datasetVersion,
      base_lance_version: command.baseLanceVersion,
    },
  });
  const manifest = parse(publishedDatasetManifestWireSchema, raw, endpoint);
  if (
    manifest.dataset_id !== command.datasetId ||
    manifest.dataset_version !== command.datasetVersion ||
    manifest.base_lance_version !== command.baseLanceVersion
  ) {
    contractMismatch("发布结果与请求的数据集版本身份不一致");
  }
  return manifest;
}

export async function fetchDatasetVersionSchemaSummary(
  datasetId: DatasetId,
  versionId: DatasetVersionId,
  signal?: AbortSignal,
) {
  const endpoint = projectPath(
    `/datasets/${encodeURIComponent(datasetId)}/versions/${encodeURIComponent(versionId)}/schema-summary`,
  );
  const parsed = parse(
    datasetVersionSchemaSummaryWireSchema,
    await request<unknown>({ method: "GET", path: endpoint, signal }),
    endpoint,
  ).data;
  assertPathIdentity(
    parsed.dataset_id,
    parsed.version_id,
    datasetId,
    versionId,
    endpoint,
  );
  return adaptDatasetVersionSchemaSummary(parsed);
}

export async function fetchDatasetVersionSourceProvenance(
  datasetId: DatasetId,
  versionId: DatasetVersionId,
  filters: Readonly<{
    q?: string;
    sourceId?: string;
    sort?: string;
    after?: string;
    before?: string;
    limit?: 10 | 20 | 50;
  }>,
  signal?: AbortSignal,
) {
  const endpoint = projectPath(
    `/datasets/${encodeURIComponent(datasetId)}/versions/${encodeURIComponent(versionId)}/source-provenance`,
  );
  const sort: Readonly<Record<string, string>> = {
    "registered-desc": "registered_at:desc,provenance_id:desc",
    "registered-asc": "registered_at:asc,provenance_id:asc",
    "source-name-asc": "source_display_name:asc,provenance_id:asc",
  };
  const parsed = parse(
    sourceProvenancePageWireSchema,
    await request<unknown>({
      method: "GET",
      path: endpoint,
      query: {
        ...filters,
        sort: sort[filters.sort ?? "registered-desc"],
        limit: filters.limit ?? 20,
      },
      signal,
    }),
    endpoint,
  );
  parsed.items.forEach((item) =>
    assertPathIdentity(
      item.dataset_id,
      item.version_id,
      datasetId,
      versionId,
      endpoint,
    ),
  );
  return adaptSourceProvenancePage(parsed);
}

export async function fetchDatasetVersionCapacity(
  datasetId: DatasetId,
  versionId: DatasetVersionId,
  signal?: AbortSignal,
) {
  const endpoint = projectPath(
    `/datasets/${encodeURIComponent(datasetId)}/versions/${encodeURIComponent(versionId)}/capacity-facts`,
  );
  const parsed = parse(
    datasetVersionCapacityWireSchema,
    await request<unknown>({ method: "GET", path: endpoint, signal }),
    endpoint,
  ).data;
  assertPathIdentity(
    parsed.dataset_id,
    parsed.version_id,
    datasetId,
    versionId,
    endpoint,
  );
  return adaptDatasetVersionCapacity(parsed);
}


export async function createDataset(
  input: CreateDatasetRequestWire,
  idempotencyKey: string,
) {
  const body = createDatasetRequestWireSchema.parse(input);
  const endpoint = projectPath("/datasets");
  const raw = await request<unknown>({
    method: "POST",
    path: endpoint,
    body,
    idempotencyKey,
  });
  return parse(datasetEnvelopeWireSchema, raw, endpoint).data;
}

