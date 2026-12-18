import { createDomainError } from "../../../shared/api/domain-error";
import { request } from "../../../shared/api/http-client";
import type { DatasetId } from "../../../entities/dataset";
import type { DatasetVersionId } from "../../../entities/dataset-version";
import type { EpisodeId, EpisodeRevisionId } from "../../../entities/episode";
import {
  adaptApproveReviewResult,
  adaptEpisodePage,
  adaptEpisodeRevisionHistoryPage,
  adaptOperationalInventoryPage,
  adaptRequiredStoragePage,
  adaptReturnReviewResult,
  adaptVersionBootstrap,
  adaptVersionSchema,
} from "./adapters";
import { publishedDatasetManifestWireSchema } from "./schemas/primitives";
import {
  episodePageEnvelopeWireSchema,
  episodeRevisionHistoryWireSchema,
  episodeRevisionWireSchema,
  operationalInventoryPageWireSchema,
  requiredStoragePageWireSchema,
  versionBootstrapWireSchema,
  versionSchemaWireSchema,
} from "./schemas/wire-schemas";
import {
  approveReviewCommandWireSchema,
  approveReviewResultWireSchema,
  deletionPreflightWireSchema,
  jobAcceptedWireSchema,
  returnReviewCommandWireSchema,
  returnReviewResultWireSchema,
  reviewChecksWireSchema,
  versionManifestWireSchema,
  type ApproveReviewCommandWire,
  type ReturnReviewCommandWire,
} from "./schemas/review-schemas";
import {
  assertPathIdentity,
  contractMismatch,
  episodeSort,
  parse,
  projectId,
  projectPath,
  type EpisodeListApiFilters,
  type EpisodeRevisionHistoryApiFilters,
} from "./queries-support";

export function episodeListQuery(filters: EpisodeListApiFilters) {
  return {
    snapshotToken: filters.snapshotToken,
    q: filters.q,
    task: filters.collectionTaskId ?? filters.task,
    robotId: filters.robotId,
    successState: filters.successState?.toUpperCase(),
    startedFrom: filters.startedFrom,
    startedTo: filters.startedTo,
    included: filters.included,
    reviewStatus: filters.reviewStatus,
    hasFinding: filters.hasFinding,
    changeType: filters.changeType,
    sort: episodeSort[filters.sort ?? "ordinal-asc"] ?? filters.sort,
    after: filters.after,
    before: filters.before,
    limit: filters.limit ?? 20,
  };
}

export async function fetchVersionEpisodes(
  datasetId: DatasetId,
  versionId: DatasetVersionId,
  filters: EpisodeListApiFilters,
  signal?: AbortSignal,
) {
  const endpoint = projectPath(
    `/datasets/${encodeURIComponent(datasetId)}/versions/${encodeURIComponent(versionId)}/episodes`,
  );
  const raw = await request<unknown>({
    method: "GET",
    path: endpoint,
    signal,
    query: episodeListQuery(filters),
  });
  const parsed = parse(episodePageEnvelopeWireSchema, raw, endpoint);
  parsed.items.forEach((item) => {
    assertPathIdentity(
      item.dataset_id,
      item.version_id,
      datasetId,
      versionId,
      endpoint,
    );
  });
  return adaptEpisodePage(parsed);
}

export async function fetchVersionBootstrap(
  datasetId: DatasetId,
  versionId: DatasetVersionId,
  signal?: AbortSignal,
) {
  const endpoint = projectPath(
    `/datasets/${encodeURIComponent(datasetId)}/versions/${encodeURIComponent(versionId)}/bootstrap`,
  );
  const raw = await request<unknown>({ method: "GET", path: endpoint, signal });
  const parsed = parse(versionBootstrapWireSchema, raw, endpoint).data;
  assertPathIdentity(
    parsed.dataset_id,
    parsed.version_id,
    datasetId,
    versionId,
    endpoint,
  );
  return adaptVersionBootstrap(parsed);
}

export async function fetchEpisodeRevision(
  datasetId: DatasetId,
  versionId: DatasetVersionId,
  revisionId: EpisodeRevisionId,
  snapshotToken: string,
  signal?: AbortSignal,
) {
  const endpoint = projectPath(
    `/datasets/${encodeURIComponent(datasetId)}/versions/${encodeURIComponent(versionId)}/episode-revisions/${encodeURIComponent(revisionId)}`,
  );
  const raw = await request<unknown>({
    method: "GET",
    path: endpoint,
    query: { snapshotToken },
    signal,
  });
  const parsed = parse(episodeRevisionWireSchema, raw, endpoint).data;
  assertPathIdentity(
    parsed.dataset_id,
    parsed.version_id,
    datasetId,
    versionId,
    endpoint,
  );
  if (parsed.revision_id !== revisionId) {
    contractMismatch("Episode Revision 身份与固定 Path 不一致");
  }
  return parsed;
}

export async function fetchEpisodeRevisionHistory(
  datasetId: DatasetId,
  episodeId: EpisodeId,
  filters: EpisodeRevisionHistoryApiFilters,
  signal?: AbortSignal,
) {
  const endpoint = projectPath(
    `/datasets/${encodeURIComponent(datasetId)}/episodes/${encodeURIComponent(episodeId)}/revision-history`,
  );
  const raw = await request<unknown>({
    method: "GET",
    path: endpoint,
    query: {
      after: filters.after,
      before: filters.before,
      limit: filters.limit ?? 20,
    },
    signal,
  });
  const parsed = parse(episodeRevisionHistoryWireSchema, raw, endpoint);
  parsed.items.forEach((item) => {
    if (item.dataset_id !== datasetId || item.episode_id !== episodeId) {
      contractMismatch(
        "Episode 历史包含其他 Dataset 或 Episode 的修订",
        parsed.request_id,
      );
    }
  });
  return adaptEpisodeRevisionHistoryPage(parsed);
}

export async function fetchVersionManifest(
  datasetId: DatasetId,
  versionId: DatasetVersionId,
  cursors: { after?: string; before?: string; limit?: number },
  signal?: AbortSignal,
) {
  const endpoint = projectPath(
    `/datasets/${encodeURIComponent(datasetId)}/versions/${encodeURIComponent(versionId)}/manifest`,
  );
  const raw = await request<unknown>({
    method: "GET",
    path: endpoint,
    query: cursors,
    signal,
  });
  const parsed = parse(versionManifestWireSchema, raw, endpoint);
  assertPathIdentity(
    parsed.dataset_id,
    parsed.version_id,
    datasetId,
    versionId,
    endpoint,
  );
  return parsed;
}

export async function fetchVersionSchema(
  datasetId: DatasetId,
  versionId: DatasetVersionId,
  snapshotToken: string,
  signal?: AbortSignal,
) {
  const endpoint = projectPath(
    `/datasets/${encodeURIComponent(datasetId)}/versions/${encodeURIComponent(versionId)}/schema`,
  );
  const parsed = parse(
    versionSchemaWireSchema,
    await request<unknown>({
      method: "GET",
      path: endpoint,
      query: { snapshotToken },
      signal,
    }),
    endpoint,
  ).data;
  assertPathIdentity(
    parsed.dataset_id,
    parsed.version_id,
    datasetId,
    versionId,
    endpoint,
  );
  if (parsed.snapshot_token !== snapshotToken)
    contractMismatch("数据版本的数据结构固定标识不一致");
  return adaptVersionSchema(parsed);
}

export async function fetchRequiredStorage(
  datasetId: DatasetId,
  versionId: DatasetVersionId,
  snapshotToken: string,
  cursors: Readonly<{ after?: string; before?: string; limit?: 20 | 50 | 100 }>,
  signal?: AbortSignal,
) {
  const endpoint = projectPath(
    `/datasets/${encodeURIComponent(datasetId)}/versions/${encodeURIComponent(versionId)}/required-storage`,
  );
  const parsed = parse(
    requiredStoragePageWireSchema,
    await request<unknown>({
      method: "GET",
      path: endpoint,
      query: { snapshotToken, ...cursors, sort: "role:asc,object_id:asc" },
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
  return adaptRequiredStoragePage(parsed);
}

export async function fetchOperationalInventory(
  datasetId: DatasetId,
  versionId: DatasetVersionId,
  operationalRevision: string,
  cursors: Readonly<{ after?: string; before?: string; limit?: 20 | 50 | 100 }>,
  signal?: AbortSignal,
) {
  const endpoint = projectPath(
    `/datasets/${encodeURIComponent(datasetId)}/versions/${encodeURIComponent(versionId)}/operational-inventory`,
  );
  const parsed = parse(
    operationalInventoryPageWireSchema,
    await request<unknown>({
      method: "GET",
      path: endpoint,
      query: {
        operationalRevision,
        ...cursors,
        sort: "created_at:desc,inventory_id:desc",
      },
      signal,
    }),
    endpoint,
  );
  parsed.items.forEach((item) => {
    assertPathIdentity(
      item.dataset_id,
      item.version_id,
      datasetId,
      versionId,
      endpoint,
    );
    if (item.operational_revision !== operationalRevision)
      contractMismatch("运营库存 revision 不一致", parsed.request_id);
  });
  return adaptOperationalInventoryPage(parsed);
}


export async function runReviewChecks(
  datasetId: DatasetId,
  versionId: DatasetVersionId,
  etag: string,
) {
  const endpoint = projectPath(
    `/datasets/${encodeURIComponent(datasetId)}/versions/${encodeURIComponent(versionId)}/review-checks`,
  );
  const raw = await request<unknown>({
    method: "POST",
    path: endpoint,
    ifMatch: etag,
    body: { expected_status: "REVIEWING" },
  });
  const parsed = parse(reviewChecksWireSchema, raw, endpoint).data;
  if (
    parsed.dataset_id !== datasetId ||
    parsed.output_version_id !== versionId
  ) {
    contractMismatch("Review Checks 身份与固定 Path 不一致");
  }
  return parsed;
}

export async function approveVersionReview(
  datasetId: DatasetId,
  versionId: DatasetVersionId,
  command: ApproveReviewCommandWire,
  etag: string,
  idempotencyKey: string,
) {
  const body = approveReviewCommandWireSchema.parse(command);
  const endpoint = projectPath(
    `/datasets/${encodeURIComponent(datasetId)}/versions/${encodeURIComponent(versionId)}:approve`,
  );
  const raw = await request<unknown>({
    method: "POST",
    path: endpoint,
    body,
    ifMatch: etag,
    idempotencyKey,
  });
  const parsed = parse(approveReviewResultWireSchema, raw, endpoint);
  if (parsed.output_version.id !== versionId) {
    contractMismatch("Approve 响应指向了其他 Version", parsed.request_id);
  }
  return adaptApproveReviewResult(parsed);
}

export async function returnVersionReview(
  datasetId: DatasetId,
  versionId: DatasetVersionId,
  command: ReturnReviewCommandWire,
  expectedSourceDraftId: string,
  etag: string,
  idempotencyKey: string,
) {
  const body = returnReviewCommandWireSchema.parse(command);
  const endpoint = projectPath(
    `/datasets/${encodeURIComponent(datasetId)}/versions/${encodeURIComponent(versionId)}:return`,
  );
  const raw = await request<unknown>({
    method: "POST",
    path: endpoint,
    body,
    ifMatch: etag,
    idempotencyKey,
  });
  const parsed = parse(returnReviewResultWireSchema, raw, endpoint).data;
  if (
    parsed.output_version.id !== versionId ||
    parsed.supersedes_draft_id !== expectedSourceDraftId
  ) {
    contractMismatch("Return 响应的 Version 或前序 Draft lineage 不一致");
  }
  const matchesRequest =
    parsed.findings.length === body.findings.length &&
    parsed.findings.every((finding, index) => {
      const requested = body.findings[index];
      return (
        requested !== undefined &&
        finding.output_revision_id === requested.output_revision_id &&
        finding.episode_stream_id === requested.episode_stream_id &&
        finding.start_ns === requested.start_ns &&
        finding.end_ns === requested.end_ns &&
        finding.finding_type === requested.finding_type &&
        finding.severity === requested.severity &&
        finding.note === requested.note
      );
    });
  if (!matchesRequest)
    contractMismatch("Return 响应 Findings 与已确认命令不一致");
  return adaptReturnReviewResult(parsed);
}

export async function preflightDeletion(input: {
  datasetId: DatasetId;
  versionId?: DatasetVersionId;
  etag: string;
  reason: string;
  idempotencyKey: string;
}) {
  const suffix = input.versionId
    ? `/datasets/${encodeURIComponent(input.datasetId)}/versions/${encodeURIComponent(input.versionId)}/deletion-checks`
    : `/datasets/${encodeURIComponent(input.datasetId)}/deletion-checks`;
  const endpoint = projectPath(suffix);
  const raw = await request<unknown>({
    method: "POST",
    path: endpoint,
    ifMatch: input.etag,
    idempotencyKey: input.idempotencyKey,
    body: { intent: "DELETE", reason: input.reason, expected_etag: input.etag },
  });
  return parse(deletionPreflightWireSchema, raw, endpoint);
}

export async function createVersionDiffJob(input: {
  datasetId: DatasetId;
  versionId: DatasetVersionId;
  compareTo: DatasetVersionId;
  snapshotToken: string;
  etag: string;
  idempotencyKey: string;
}) {
  const endpoint = projectPath(
    `/datasets/${encodeURIComponent(input.datasetId)}/versions/${encodeURIComponent(input.versionId)}/diff-jobs`,
  );
  const raw = await request<unknown>({
    method: "POST",
    path: endpoint,
    ifMatch: input.etag,
    idempotencyKey: input.idempotencyKey,
    body: { compare_to: input.compareTo, snapshot_token: input.snapshotToken },
  });
  return parse(jobAcceptedWireSchema, raw, endpoint).job.job_id;
}

export async function resolveViewerEpisode(
  datasetId: DatasetId,
  versionId: DatasetVersionId,
  episodeId: EpisodeId,
  signal?: AbortSignal,
) {
  const bootstrap = await fetchVersionBootstrap(datasetId, versionId, signal);
  let episodes = await fetchVersionEpisodes(
    datasetId,
    versionId,
    { snapshotToken: bootstrap.snapshotToken, limit: 100 },
    signal,
  );
  let episode = episodes.items.find((item) => item.episodeId === episodeId);
  const visitedCursors = new Set<string>();
  while (!episode && episodes.pageInfo.hasNextPage) {
    const after = episodes.pageInfo.after;
    if (!after || visitedCursors.has(after)) {
      contractMismatch("Episode 分页未返回可继续读取的游标");
    }
    visitedCursors.add(after);
    episodes = await fetchVersionEpisodes(
      datasetId,
      versionId,
      { snapshotToken: bootstrap.snapshotToken, limit: 100, after },
      signal,
    );
    episode = episodes.items.find((item) => item.episodeId === episodeId);
  }
  if (!episode)
    throw createDomainError({
      code: "NOT_FOUND",
      message: "Episode 不在这个固定版本中",
      fieldErrors: [],
      operationErrors: [],
      blockedReasons: [],
      requestId: episodes.requestId,
      retryable: false,
      httpStatus: 404,
    });
  const revision = await fetchEpisodeRevision(
    datasetId,
    versionId,
    episode.selectedRevisionId,
    bootstrap.snapshotToken,
    signal,
  );
  if (revision.episode_id !== episodeId)
    throw createDomainError({
      code: "CONTRACT_MISMATCH",
      message: "Episode Revision 身份不一致",
      fieldErrors: [],
      operationErrors: [],
      blockedReasons: [],
      requestId: null,
      retryable: false,
      httpStatus: null,
    });
  return { bootstrap, episode, revision };
}
