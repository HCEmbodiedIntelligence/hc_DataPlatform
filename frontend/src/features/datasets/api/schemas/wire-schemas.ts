import { z } from "zod";
import { episodePackageBindingWireSchema } from "../episode-package-wire";
import {
  actorSummaryWireSchema,
  allowedActionWireSchema,
  blockedReasonWireSchema,
  CONTRACT_VERSION,
  datasetIdWireSchema,
  decimalIntegerWireSchema,
  decimalNsWireSchema,
  draftIdWireSchema,
  episodeIdWireSchema,
  episodeStreamIdWireSchema,
  etagWireSchema,
  isoDateTimeWireSchema,
  pageInfoWireSchema,
  publishedDatasetManifestWireSchema,
  responseMetaWireSchema,
  reviewDecisionIdWireSchema,
  reviewFindingIdWireSchema,
  revisionIdWireSchema,
  scopeWireSchema,
  sha256WireSchema,
  successEnvelope,
  versionIdWireSchema,
} from "./primitives";

const versionIdentityShape = {
  scope: scopeWireSchema,
  dataset_id: datasetIdWireSchema,
  version_id: versionIdWireSchema,
  display_version: z.string().min(1).max(64),
  kind: z.string().min(1),
  created_at: isoDateTimeWireSchema,
  etag: etagWireSchema,
  version_token: z.string().min(16).max(256),
};

const reviewingVersionWireSchema = z
  .object({
    ...versionIdentityShape,
    status: z.literal("REVIEWING"),
    source_draft_id: draftIdWireSchema,
    delivery_status: z.string().min(1),
    approved_review_decision_id: reviewDecisionIdWireSchema
      .nullable()
      .optional(),
    allowed_actions: z.array(allowedActionWireSchema),
  });

const returnedVersionWireSchema = z
  .object({
    ...versionIdentityShape,
    status: z.literal("RETURNED"),
    source_draft_id: draftIdWireSchema,
    review_decision_id: reviewDecisionIdWireSchema,
    review_finding_ids: z.array(reviewFindingIdWireSchema).min(1),
    successor_draft_id: draftIdWireSchema,
    supersedes_draft_id: draftIdWireSchema,
    returned_from_version_id: versionIdWireSchema,
    returned_from_review_decision_id: reviewDecisionIdWireSchema,
    allowed_actions: z.array(allowedActionWireSchema),
  })
  .superRefine((value, context) => {
    if (value.successor_draft_id === value.supersedes_draft_id) {
      context.addIssue({
        code: "custom",
        path: ["successor_draft_id"],
        message: "successor must be new",
      });
    }
    if (value.returned_from_version_id !== value.version_id) {
      context.addIssue({
        code: "custom",
        path: ["returned_from_version_id"],
        message: "version lineage mismatch",
      });
    }
    if (value.returned_from_review_decision_id !== value.review_decision_id) {
      context.addIssue({
        code: "custom",
        path: ["returned_from_review_decision_id"],
        message: "decision lineage mismatch",
      });
    }
  });

const contentReferenceWireSchema = z
  .object({
    reference_type: z.string().min(1),
    reference_id: z.string().min(1),
    reference_version: z.string().min(1),
    sha256: sha256WireSchema,
  });

export const datasetVersionSchemaSummaryDataWireSchema = z
  .object({
    scope: scopeWireSchema,
    dataset_id: datasetIdWireSchema,
    version_id: versionIdWireSchema,
    schema_snapshot: contentReferenceWireSchema,
    channel_count: decimalIntegerWireSchema.optional(),
  });

export const datasetVersionSchemaSummaryWireSchema = successEnvelope(
  datasetVersionSchemaSummaryDataWireSchema,
);

export const sourceProvenanceWireSchema = z
  .object({
    scope: scopeWireSchema,
    dataset_id: datasetIdWireSchema,
    version_id: versionIdWireSchema,
    storage_region_code: z.string().min(1).max(64).nullable().optional(),
    provenance_id: z.string().min(1).max(128),
    upload_id: z.string().min(1).max(128),
    source_id: z.string().min(1).max(128).nullable().optional(),
    source_display_name: z.string().min(1).max(256).nullable().optional(),
    source_manifest_id: z.string().min(1).max(128),
    source_manifest_sha256: sha256WireSchema,
    verified_object_set_hash: sha256WireSchema,
    registered_at: isoDateTimeWireSchema,
  });

export const sourceProvenancePageWireSchema = z
  .object({
    items: z.array(sourceProvenanceWireSchema),
    page_info: pageInfoWireSchema,
    snapshot_at: isoDateTimeWireSchema,
    snapshot_id: z.string().min(1),
    scope: scopeWireSchema,
    request_id: z.string().min(1),
    contract_version: z.literal(CONTRACT_VERSION),
  });

export const datasetVersionCapacityDataWireSchema = z
  .object({
    scope: scopeWireSchema,
    dataset_id: datasetIdWireSchema,
    version_id: versionIdWireSchema,
    state: z.enum(["CALCULATING", "PARTIAL", "SETTLED", "FAILED"]),
    source_bytes: decimalIntegerWireSchema.nullable(),
    required_physical_bytes: decimalIntegerWireSchema.nullable(),
    actual_oss_bytes: decimalIntegerWireSchema.nullable(),
    calculated_at: isoDateTimeWireSchema,
    basis_revision: z.string().min(1).max(256),
  })
  .superRefine((value, context) => {
    if (
      value.state === "SETTLED" &&
      (value.source_bytes === null ||
        value.required_physical_bytes === null ||
        value.actual_oss_bytes === null)
    ) {
      context.addIssue({
        code: "custom",
        path: ["state"],
        message: "SETTLED capacity requires all facts",
      });
    }
  });

export const datasetVersionCapacityWireSchema = successEnvelope(
  datasetVersionCapacityDataWireSchema,
);

export const versionSchemaDataWireSchema = z
  .object({
    scope: scopeWireSchema,
    dataset_id: datasetIdWireSchema,
    version_id: versionIdWireSchema,
    snapshot_token: z.string().min(16).max(2048),
    schema_snapshot: contentReferenceWireSchema,
    channel_count: decimalIntegerWireSchema,
    channels: z.array(
      z
        .object({
          channel_id: z.string().min(1).max(128),
          name: z.string().min(1).max(256),
          data_type: z.string().min(1).max(128),
          unit: z.string().max(128).nullable(),
        }),
    ),
  })
  .superRefine((value, context) => {
    if (BigInt(value.channel_count) !== BigInt(value.channels.length)) {
      context.addIssue({
        code: "custom",
        path: ["channel_count"],
        message: "channel count mismatch",
      });
    }
  });
export const versionSchemaWireSchema = successEnvelope(
  versionSchemaDataWireSchema,
);

export const requiredStorageItemWireSchema = z
  .object({
    scope: scopeWireSchema,
    dataset_id: datasetIdWireSchema,
    version_id: versionIdWireSchema,
    object_id: z.string().min(1).max(128),
    role: z.enum([
      "SOURCE",
      "REVISION",
      "INDEX",
      "METADATA",
      "PREVIEW",
      "EXPORT",
    ]),
    size_bytes: decimalIntegerWireSchema,
    reuse: z.enum(["NEW", "REUSED", "SHARED", "UNKNOWN"]),
    protection: z.enum([
      "NONE",
      "RETENTION",
      "LEGAL_HOLD",
      "IMMUTABLE",
      "UNKNOWN",
    ]),
    safe_locator: z.string().max(256).nullable().optional(),
  });

const storagePageShape = <T extends z.ZodType>(item: T) =>
  z
    .object({
      items: z.array(item),
      page_info: pageInfoWireSchema,
      snapshot_at: isoDateTimeWireSchema,
      snapshot_id: z.string().min(1),
      scope: scopeWireSchema,
      request_id: z.string().min(1),
      contract_version: z.literal(CONTRACT_VERSION),
    });

export const requiredStoragePageWireSchema = storagePageShape(
  requiredStorageItemWireSchema,
);

export const operationalInventoryItemWireSchema = z
  .object({
    scope: scopeWireSchema,
    dataset_id: datasetIdWireSchema,
    version_id: versionIdWireSchema,
    inventory_id: z.string().min(1).max(128),
    kind: z.enum(["PREVIEW", "EXPORT", "MATERIALIZATION"]),
    operational_revision: z.string().min(1).max(256),
    status: z.enum([
      "QUEUED",
      "RUNNING",
      "SUCCEEDED",
      "FAILED",
      "EXPIRED",
      "STALE",
    ]),
    size_bytes: decimalIntegerWireSchema,
    job_id: z.string().min(1).max(128).nullable(),
    created_at: isoDateTimeWireSchema,
    completed_at: isoDateTimeWireSchema.nullable(),
  });
export const operationalInventoryPageWireSchema = storagePageShape(
  operationalInventoryItemWireSchema,
);

const contentSnapshotWireSchema = z
  .object({
    content_snapshot_id: z.string().min(1),
    content_snapshot_hash: sha256WireSchema,
    revision_refs: z.array(
      z
        .object({
          episode_id: episodeIdWireSchema,
          revision_id: revisionIdWireSchema,
          ordinal: z.number().int().nonnegative(),
          content_sha256: sha256WireSchema,
        }),
    ),
    schema_ref: contentReferenceWireSchema,
    robot_model_refs: z.array(contentReferenceWireSchema),
    calibration_refs: z.array(contentReferenceWireSchema),
    source_manifest_refs: z.array(contentReferenceWireSchema),
  });

export const manifestSummaryWireSchema = z
  .object({
    manifest_id: z.string().min(1),
    format_version: z.string().min(1),
    canonicalization: z.string().min(1),
    sha256: sha256WireSchema,
    entry_count: decimalIntegerWireSchema,
  });

const readyVersionWireSchema = z
  .object({
    ...versionIdentityShape,
    status: z.literal("READY"),
    published_at: isoDateTimeWireSchema,
    content_snapshot: contentSnapshotWireSchema,
    manifest: manifestSummaryWireSchema,
    approved_review_decision_id: reviewDecisionIdWireSchema
      .nullable()
      .optional(),
    allowed_actions: z.array(allowedActionWireSchema),
  });

const unknownVersionWireSchema = z
  .object({
    ...versionIdentityShape,
    status: z
      .string()
      .refine((value) => !["REVIEWING", "RETURNED", "READY"].includes(value)),
    allowed_actions: z.array(allowedActionWireSchema).optional().default([]),
  })
  .passthrough();

export const datasetVersionWireSchema = z.union([
  reviewingVersionWireSchema,
  returnedVersionWireSchema,
  readyVersionWireSchema,
  unknownVersionWireSchema,
]);

export const versionPageEnvelopeWireSchema = z
  .object({
    items: z.array(datasetVersionWireSchema),
    page_info: pageInfoWireSchema,
    snapshot_at: isoDateTimeWireSchema,
    snapshot_id: z.string().min(1),
    scope: scopeWireSchema,
    request_id: z.string().min(1),
    contract_version: z.literal(CONTRACT_VERSION),
  });

const revisionSnapshotRefWireSchema = z
  .object({
    episode_id: episodeIdWireSchema,
    revision_id: revisionIdWireSchema,
    ordinal: z.number().int().nonnegative(),
    content_sha256: sha256WireSchema,
  });

export const versionEpisodeListItemWireSchema = z
  .object({
    scope: scopeWireSchema,
    dataset_id: datasetIdWireSchema,
    version_id: versionIdWireSchema,
    episode_id: episodeIdWireSchema,
    storage_region_code: z.string().min(1).max(64).nullable().optional(),
    selected_revision: revisionSnapshotRefWireSchema,
    included: z.boolean(),
    success_state: z.string().min(1),
    task: z.string().nullable(),
    robot_id: z.string().nullable(),
    review_status: z.string().nullable().optional(),
    review_finding_count: decimalIntegerWireSchema.nullable().optional(),
  });

export const episodePageEnvelopeWireSchema = z
  .object({
    items: z.array(versionEpisodeListItemWireSchema),
    page_info: pageInfoWireSchema,
    snapshot_at: isoDateTimeWireSchema,
    snapshot_id: z.string().min(1),
    scope: scopeWireSchema,
    request_id: z.string().min(1),
    contract_version: z.literal(CONTRACT_VERSION),
  });

export const episodeRevisionHistoryItemWireSchema = z
  .object({
    scope: scopeWireSchema,
    dataset_id: datasetIdWireSchema,
    episode_id: episodeIdWireSchema,
    version_id: versionIdWireSchema,
    display_version: z.string().min(1).max(64),
    version_kind: z.enum(["RAW", "CLEANED"]),
    version_status: z.enum(["REVIEWING", "RETURNED", "READY"]),
    version_created_at: isoDateTimeWireSchema,
    version_published_at: isoDateTimeWireSchema.nullable(),
    selected_revision: revisionSnapshotRefWireSchema,
  })
  .superRefine((value, context) => {
    if (value.selected_revision.episode_id !== value.episode_id) {
      context.addIssue({
        code: "custom",
        path: ["selected_revision", "episode_id"],
        message: "selected revision does not belong to the history episode",
      });
    }
  });

export const episodeRevisionHistoryWireSchema = z
  .object({
    items: z.array(episodeRevisionHistoryItemWireSchema),
    page_info: pageInfoWireSchema,
    snapshot_at: isoDateTimeWireSchema,
    snapshot_id: z.string().min(1),
    scope: scopeWireSchema,
    request_id: z.string().min(1),
    contract_version: z.literal(CONTRACT_VERSION),
  });

export const versionBootstrapDataWireSchema = z
  .object({
    scope: scopeWireSchema,
    dataset_id: datasetIdWireSchema,
    version_id: versionIdWireSchema,
    snapshot_token: z.string().min(16).max(2048),
    operational_revision: z.string().min(1).max(256),
    version: datasetVersionWireSchema,
  })
  .superRefine((value, context) => {
    if (
      value.version.dataset_id !== value.dataset_id ||
      value.version.version_id !== value.version_id
    ) {
      context.addIssue({
        code: "custom",
        path: ["version"],
        message: "path identity mismatch",
      });
    }
  });

export const versionBootstrapWireSchema = successEnvelope(
  versionBootstrapDataWireSchema,
);

export const episodeStreamWireSchema = z
  .object({
    episode_stream_id: episodeStreamIdWireSchema,
    channel_path: z.string().min(1).max(512),
    kind: z.string().min(1).max(64),
    t_start_ns: decimalNsWireSchema,
    t_end_ns: decimalNsWireSchema,
    aligned_media_binding: z
      .object({
        rollout_id: z.string().min(1).max(256),
        dataset_version: z.number().int().positive(),
        artifact_id: z.string().min(1).max(256),
        camera_id: z.string().min(1).max(256),
        fps: z.literal(30),
        start_step: z.number().int().nonnegative(),
        end_step: z.number().int().positive(),
      })
      .nullable()
      .default(null),
    data_binding: z
      .object({
        rollout_id: z.string().min(1).max(256),
        lance_version: z.number().int().positive(),
        modality_key: z.string().min(1).max(512),
        value_kind: z.enum(["SCALAR", "VECTOR", "POINTCLOUD_XYZ", "EVENT"]),
        start_step: z.number().int().nonnegative(),
        end_step: z.number().int().positive(),
      })
      .nullable()
      .default(null),
    package_binding: episodePackageBindingWireSchema.nullable().optional(),
  })
  .superRefine((value, context) => {
    if (BigInt(value.t_start_ns) >= BigInt(value.t_end_ns)) {
      context.addIssue({
        code: "custom",
        path: ["t_end_ns"],
        message: "stream range must be non-empty",
      });
    }
    if (
      value.aligned_media_binding &&
      value.aligned_media_binding.end_step <=
        value.aligned_media_binding.start_step
    ) {
      context.addIssue({
        code: "custom",
        path: ["aligned_media_binding", "end_step"],
        message: "aligned media step window must be non-empty",
      });
    }
    if (
      value.aligned_media_binding &&
      !["VIDEO", "RGB", "RGB_VIDEO", "DEPTH"].includes(
        value.kind.trim().toUpperCase(),
      )
    ) {
      context.addIssue({
        code: "custom",
        path: ["aligned_media_binding"],
        message:
          "aligned media binding is only valid for RGB or depth camera streams",
      });
    }
    if (
      value.data_binding &&
      value.data_binding.end_step <= value.data_binding.start_step
    ) {
      context.addIssue({
        code: "custom",
        path: ["data_binding", "end_step"],
        message: "data step window must be non-empty",
      });
    }
    const streamKind = value.kind.trim().toUpperCase();
    if (value.package_binding?.value_kind != null) {
      const supported = [
        "POINTCLOUD",
        "JOINT_STATE",
        "ACTION",
        "FORCE",
        "POSE",
        "IMU",
        "TACTILE",
        "EVENT",
      ];
      const expected =
        streamKind === "POINTCLOUD"
          ? ["POINTCLOUD_XYZ"]
          : streamKind === "EVENT"
            ? ["EVENT"]
            : ["SCALAR", "VECTOR"];
      if (
        !supported.includes(streamKind) ||
        !expected.includes(value.package_binding.value_kind)
      ) {
        context.addIssue({
          code: "custom",
          path: ["package_binding", "value_kind"],
          message: "package stream value kind differs from its modality",
        });
      }
    }
    if (
      value.package_binding &&
      (value.aligned_media_binding ||
        value.data_binding ||
        ["VIDEO", "RGB", "RGB_VIDEO", "DEPTH"].includes(streamKind) !==
          (value.package_binding.value_kind === null))
    ) {
      context.addIssue({
        code: "custom",
        path: ["package_binding"],
        message: "package stream kind or storage binding mismatch",
      });
    }
    if (
      value.data_binding &&
      ![
        "POINTCLOUD",
        "JOINT_STATE",
        "ACTION",
        "FORCE",
        "POSE",
        "IMU",
        "TACTILE",
        "EVENT",
      ].includes(streamKind)
    ) {
      context.addIssue({
        code: "custom",
        path: ["data_binding"],
        message: "data binding is only valid for supported non-camera streams",
      });
    }
    if (
      value.data_binding &&
      streamKind === "POINTCLOUD" &&
      value.data_binding.value_kind !== "POINTCLOUD_XYZ"
    ) {
      context.addIssue({
        code: "custom",
        path: ["data_binding", "value_kind"],
        message: "pointcloud data binding must use POINTCLOUD_XYZ",
      });
    }
    if (
      value.data_binding &&
      streamKind === "EVENT" &&
      value.data_binding.value_kind !== "EVENT"
    ) {
      context.addIssue({
        code: "custom",
        path: ["data_binding", "value_kind"],
        message: "event data binding must use EVENT",
      });
    }
    if (
      value.data_binding &&
      !["POINTCLOUD", "EVENT"].includes(streamKind) &&
      !["SCALAR", "VECTOR"].includes(value.data_binding.value_kind)
    ) {
      context.addIssue({
        code: "custom",
        path: ["data_binding", "value_kind"],
        message: "numeric data binding must use SCALAR or VECTOR",
      });
    }
  });

export const episodeRevisionDataWireSchema = z
  .object({
    scope: scopeWireSchema,
    dataset_id: datasetIdWireSchema,
    version_id: versionIdWireSchema,
    episode_id: episodeIdWireSchema,
    revision_id: revisionIdWireSchema,
    ordinal: z.number().int().nonnegative(),
    content_sha256: sha256WireSchema,
    started_at_ns: decimalNsWireSchema,
    duration_ns: decimalNsWireSchema,
    streams: z.array(episodeStreamWireSchema).min(1),
  })
  .superRefine((value, context) => {
    for (const [index, stream] of value.streams.entries()) {
      const identity = stream.package_binding?.data.identity;
      if (
        identity &&
        (identity.organization_id !== value.scope.organization_id ||
          identity.project_id !== value.scope.project_id ||
          identity.region_code !== value.scope.region_code ||
          identity.dataset_id !== value.dataset_id ||
          identity.episode_id !== value.episode_id)
      ) {
        context.addIssue({
          code: "custom",
          path: ["streams", index, "package_binding"],
          message: "package binding is outside the Episode revision",
        });
      }
    }
  });

export const episodeRevisionWireSchema = successEnvelope(
  episodeRevisionDataWireSchema,
);


export type VersionPageEnvelopeWire = z.infer<
  typeof versionPageEnvelopeWireSchema
>;
export type EpisodePageEnvelopeWire = z.infer<
  typeof episodePageEnvelopeWireSchema
>;
export type VersionBootstrapWire = z.infer<
  typeof versionBootstrapDataWireSchema
>;
export type EpisodeRevisionWire = z.infer<typeof episodeRevisionDataWireSchema>;
export type EpisodeRevisionHistoryWire = z.infer<
  typeof episodeRevisionHistoryWireSchema
>;
export type DatasetVersionSchemaSummaryWire = z.infer<
  typeof datasetVersionSchemaSummaryDataWireSchema
>;
export type SourceProvenancePageWire = z.infer<
  typeof sourceProvenancePageWireSchema
>;
export type DatasetVersionCapacityWire = z.infer<
  typeof datasetVersionCapacityDataWireSchema
>;
export type VersionSchemaWire = z.infer<typeof versionSchemaDataWireSchema>;
export type RequiredStoragePageWire = z.infer<
  typeof requiredStoragePageWireSchema
>;
export type OperationalInventoryPageWire = z.infer<
  typeof operationalInventoryPageWireSchema
>;
