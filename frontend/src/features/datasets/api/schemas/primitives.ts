import { z } from "zod";

export const CONTRACT_VERSION = "dataset-version-review.v1alpha1" as const;

export const datasetIdWireSchema = z
  .string()
  .regex(/^dataset_[A-Za-z0-9][A-Za-z0-9_-]{1,95}$/);
export const versionIdWireSchema = z
  .string()
  .regex(/^version_[A-Za-z0-9][A-Za-z0-9_-]{1,95}$/)
  .refine((value) => value !== "version_current" && value !== "version_latest");
export const episodeIdWireSchema = z
  .string()
  .regex(/^episode_[A-Za-z0-9][A-Za-z0-9_-]{1,95}$/);
export const revisionIdWireSchema = z
  .string()
  .regex(/^revision_[A-Za-z0-9][A-Za-z0-9_-]{1,95}$/);
export const episodeStreamIdWireSchema = z
  .string()
  .regex(/^stream_[A-Za-z0-9][A-Za-z0-9_-]{1,95}$/);
export const reviewDecisionIdWireSchema = z
  .string()
  .regex(/^review_decision_[A-Za-z0-9][A-Za-z0-9_-]{1,95}$/);
export const reviewFindingIdWireSchema = z
  .string()
  .regex(/^review_finding_[A-Za-z0-9][A-Za-z0-9_-]{1,95}$/);
export const draftIdWireSchema = z
  .string()
  .regex(/^draft_[A-Za-z0-9][A-Za-z0-9_-]{1,95}$/);
export const decimalIntegerWireSchema = z.string().regex(/^(0|[1-9][0-9]*)$/);
export const decimalNsWireSchema = decimalIntegerWireSchema;
export const isoDateTimeWireSchema = z.string().datetime({ offset: true });
export const sha256WireSchema = z.string().regex(/^[a-f0-9]{64}$/i);
export const etagWireSchema = z.string().min(3).max(256);

export const scopeWireSchema = z
  .object({
    organization_id: z.string().min(1),
    project_id: z.string().min(1),
    region_code: z.string().min(1),
  });

export const blockedReasonWireSchema = z
  .object({
    code: z.string().min(1).max(128),
    message: z.string().min(1).max(1000),
  });

export const allowedActionWireSchema = z
  .object({
    action: z.string().min(1).max(128),
    allowed: z.boolean(),
    blocked_reasons: z.array(blockedReasonWireSchema),
  });

export const pageInfoWireSchema = z
  .object({
    after: z.string().min(1).nullable(),
    before: z.string().min(1).nullable(),
    has_next: z.boolean(),
    has_previous: z.boolean(),
    limit: z.number().int().positive().max(500).optional(),
    total_count: decimalIntegerWireSchema.nullable().optional(),
  });

export const actorSummaryWireSchema = z
  .object({
    id: z.string().min(1),
    display_name: z.string().min(1),
  });

export const datasetWireSchema = z
  .object({
    scope: scopeWireSchema,
    dataset_id: datasetIdWireSchema,
    folder_path: z.array(z.string().min(1).max(128)).max(16),
    name: z.string().min(1).max(256),
    description: z.string().max(4096),
    labels: z.array(z.string().min(1).max(96)).max(64),
    availability: z.string().min(1),
    owner: actorSummaryWireSchema,
    created_at: isoDateTimeWireSchema,
    updated_at: isoDateTimeWireSchema,
    etag: etagWireSchema,
    allowed_actions: z.array(allowedActionWireSchema),
  });

export const currentReadyVersionWireSchema = z
  .object({
    version_id: versionIdWireSchema,
    display_version: z.string().min(1).max(64),
    kind: z.string().min(1),
    status: z.literal("READY"),
    published_at: isoDateTimeWireSchema,
    manifest_sha256: sha256WireSchema,
  });

export const datasetListItemWireSchema = z
  .object({
    scope: scopeWireSchema,
    dataset_id: datasetIdWireSchema,
    folder_path: z.array(z.string().min(1).max(128)).max(16),
    collection_task_id: z.string().min(1).max(128).nullable().optional(),
    name: z.string().min(1).max(256),
    availability: z.string().min(1),
    dataset_created_at: isoDateTimeWireSchema,
    dataset_activity_at: isoDateTimeWireSchema,
    current_version: currentReadyVersionWireSchema.nullable(),
    episode_count: decimalIntegerWireSchema,
    pending_review_version_count: decimalIntegerWireSchema,
    returned_version_count: decimalIntegerWireSchema,
    actionable_draft_count: decimalIntegerWireSchema,
    allowed_actions: z.array(allowedActionWireSchema),
  });

export const datasetSummaryWireSchema = z
  .object({
    scope: scopeWireSchema,
    dataset_count: decimalIntegerWireSchema,
    episode_count: decimalIntegerWireSchema,
    pending_review_version_count: decimalIntegerWireSchema,
    returned_version_count: decimalIntegerWireSchema,
    actionable_draft_count: decimalIntegerWireSchema,
    normalized_filters: z.record(z.string(), z.unknown()),
  });

export const facetValueWireSchema = z
  .object({ value: z.string().min(1), count: decimalIntegerWireSchema });

export const datasetFacetsWireSchema = z
  .object({
    scope: scopeWireSchema,
    normalized_filters: z.record(z.string(), z.unknown()),
    robots: z.array(facetValueWireSchema),
    robot_models: z.array(facetValueWireSchema),
    tasks: z.array(facetValueWireSchema),
    tags: z.array(facetValueWireSchema),
    scenes: z.array(facetValueWireSchema),
    asset_states: z.array(facetValueWireSchema),
    storage_classes: z.array(facetValueWireSchema),
    channels: z.array(facetValueWireSchema),
  });

export const datasetsPageCapabilitiesWireSchema = z
  .object({
    scope: scopeWireSchema,
    authorization_revision: z.string().min(1),
    allowed_actions: z.array(z.string().min(1)),
    blocked_reasons: z.array(blockedReasonWireSchema),
  });

export const datasetListEnvelopeWireSchema = z
  .object({
    items: z.array(datasetListItemWireSchema),
    page_info: pageInfoWireSchema,
    snapshot_at: isoDateTimeWireSchema,
    snapshot_id: z.string().min(1),
    scope: scopeWireSchema,
    request_id: z.string().min(1),
    contract_version: z.literal(CONTRACT_VERSION),
  });

export const datasetDetailSummaryWireSchema = z
  .object({
    episode_count: decimalIntegerWireSchema,
    effective_duration_ns: decimalNsWireSchema,
    source_bytes: decimalIntegerWireSchema,
    required_physical_bytes: decimalIntegerWireSchema,
    actual_oss_bytes: decimalIntegerWireSchema.nullable(),
    pending_review_version_count: decimalIntegerWireSchema,
    returned_version_count: decimalIntegerWireSchema,
    actionable_draft_count: decimalIntegerWireSchema,
    calculated_at: isoDateTimeWireSchema,
    calculation_state: z.string().min(1),
  });

export const datasetBootstrapDataWireSchema = z
  .object({
    scope: scopeWireSchema,
    dataset: datasetWireSchema,
    current_ready_version: currentReadyVersionWireSchema.nullable(),
    working_version_id: versionIdWireSchema.nullable().optional(),
    suggested_version_id: versionIdWireSchema.nullable(),
    summary: datasetDetailSummaryWireSchema,
  });

export const publishedDatasetManifestWireSchema = z
  .object({
    schema_version: z.literal("published-dataset-manifest/v1"),
    data_stage: z.enum(["annotated", "dataset"]).optional(),
    project_id: z.string().min(1),
    dataset_id: datasetIdWireSchema,
    dataset_version: z.string().min(1),
    base_lance_version: z.string().min(1),
    created_at: isoDateTimeWireSchema,
    content_hash: sha256WireSchema,
    annotations_uri: z.string().min(1),
    annotations_content_sha256: sha256WireSchema,
    training_manifest_uri: z.string().min(1),
    training_manifest_content_sha256: sha256WireSchema,
    rollouts: z.array(z.unknown()),
    excluded_rollouts: z.array(z.unknown()),
  });

export const responseMetaWireSchema = z
  .object({
    request_id: z.string().min(1),
    trace_id: z.string().min(1),
    correlation_id: z.string().min(1),
    generated_at: isoDateTimeWireSchema,
    as_of: isoDateTimeWireSchema.nullable(),
    projection_version: z.string().min(1),
    event_cursor: z.string().nullable(),
  });

export function successEnvelope<T extends z.ZodType>(data: T) {
  return z.object({ data, meta: responseMetaWireSchema });
}

export const datasetBootstrapWireSchema = successEnvelope(
  datasetBootstrapDataWireSchema,
);
export const datasetSummaryEnvelopeWireSchema = successEnvelope(
  datasetSummaryWireSchema,
);
export const datasetFacetsEnvelopeWireSchema = successEnvelope(
  datasetFacetsWireSchema,
);
export const datasetsPageCapabilitiesEnvelopeWireSchema = successEnvelope(
  datasetsPageCapabilitiesWireSchema,
);


export type DatasetListEnvelopeWire = z.infer<
  typeof datasetListEnvelopeWireSchema
>;
export type DatasetBootstrapWire = z.infer<
  typeof datasetBootstrapDataWireSchema
>;
export type DatasetSummaryWire = z.infer<typeof datasetSummaryWireSchema>;
export type DatasetFacetsWire = z.infer<typeof datasetFacetsWireSchema>;
export type DatasetsPageCapabilitiesWire = z.infer<
  typeof datasetsPageCapabilitiesWireSchema
>;
