import { z } from "zod";
import {
  blockedReasonWireSchema,
  CONTRACT_VERSION,
  datasetIdWireSchema,
  datasetWireSchema,
  decimalIntegerWireSchema,
  decimalNsWireSchema,
  draftIdWireSchema,
  episodeIdWireSchema,
  episodeStreamIdWireSchema,
  etagWireSchema,
  isoDateTimeWireSchema,
  pageInfoWireSchema,
  reviewDecisionIdWireSchema,
  reviewFindingIdWireSchema,
  revisionIdWireSchema,
  scopeWireSchema,
  sha256WireSchema,
  successEnvelope,
  versionIdWireSchema,
} from "./primitives";
import {
  episodeStreamWireSchema,
  manifestSummaryWireSchema,
} from "./wire-schemas";

const severityWireSchema = z.enum(["LOW", "MEDIUM", "HIGH", "CRITICAL"]);
const findingCatalogWireSchema = z
  .object({
    version: z.string().min(1).max(128),
    finding_types: z
      .array(
        z
          .object({
            code: z.string().regex(/^[A-Z][A-Z0-9_:-]*$/),
            label: z.string().min(1).max(256),
            allowed_severities: z.array(severityWireSchema).min(1),
          }),
      )
      .min(1),
    severities: z
      .array(
        z
          .object({
            code: severityWireSchema,
            label: z.string().min(1).max(256),
            rank: z.number().int().positive(),
          }),
      )
      .min(1),
    note_min_length: z.number().int().positive(),
    note_max_length: z.number().int().positive(),
  });

export const reviewChecksDataWireSchema = z
  .object({
    scope: scopeWireSchema,
    dataset_id: datasetIdWireSchema,
    output_version_id: versionIdWireSchema,
    source_draft_id: draftIdWireSchema,
    expected_status: z.literal("REVIEWING"),
    review_token: z.string().min(32).max(2048),
    review_token_expires_at: isoDateTimeWireSchema,
    version_token: z.string().min(16).max(256),
    blockers: z.array(blockedReasonWireSchema),
    finding_catalog: findingCatalogWireSchema,
    eligible_targets: z
      .array(
        z
          .object({
            output_revision_id: revisionIdWireSchema,
            episode_id: episodeIdWireSchema,
            streams: z.array(episodeStreamWireSchema).min(1),
          }),
      )
      .min(1),
  });

export const reviewChecksWireSchema = successEnvelope(
  reviewChecksDataWireSchema,
);

export const createDatasetRequestWireSchema = z
  .object({
    name: z.string().trim().min(1).max(256),
    description: z.string().max(4096),
    labels: z.array(z.string().min(1).max(96)).max(64),
    folder_path: z.array(z.string().min(1).max(128)).max(16),
  });

export const datasetEnvelopeWireSchema = successEnvelope(datasetWireSchema);

export const returnReviewCommandWireSchema = z
  .object({
    expected_status: z.literal("REVIEWING"),
    review_token: z.string().min(32).max(2048),
    finding_catalog_version: z.string().min(1).max(128),
    findings: z
      .array(
        z
          .object({
            output_revision_id: revisionIdWireSchema,
            episode_stream_id: episodeStreamIdWireSchema,
            start_ns: decimalNsWireSchema,
            end_ns: decimalNsWireSchema,
            finding_type: z
              .string()
              .regex(/^[A-Z][A-Z0-9_:-]*$/)
              .max(96),
            severity: severityWireSchema,
            note: z.string().trim().min(1).max(8192),
          })
          .superRefine((value, context) => {
            if (BigInt(value.start_ns) >= BigInt(value.end_ns)) {
              context.addIssue({
                code: "custom",
                path: ["end_ns"],
                message: "range must be [start,end)",
              });
            }
          }),
      )
      .min(1)
      .max(500),
  });

export const approveReviewCommandWireSchema = z
  .object({
    expected_status: z.literal("REVIEWING"),
    review_token: z.string().min(32).max(2048),
  });

export const manifestEntryWireSchema = z
  .object({
    entry_id: z.string().min(1),
    episode_id: episodeIdWireSchema,
    revision_id: revisionIdWireSchema,
    role: z.enum(["SOURCE", "REVISION", "INDEX", "METADATA"]),
    size_bytes: decimalIntegerWireSchema,
    sha256: sha256WireSchema,
    safe_locator: z.string().max(256).nullable().optional(),
  });

export const versionManifestWireSchema = z
  .object({
    items: z.array(manifestEntryWireSchema),
    page_info: pageInfoWireSchema,
    snapshot_at: isoDateTimeWireSchema,
    snapshot_id: z.string().min(1),
    scope: scopeWireSchema,
    request_id: z.string().min(1),
    contract_version: z.literal(CONTRACT_VERSION),
    dataset_id: datasetIdWireSchema,
    version_id: versionIdWireSchema,
    content_snapshot_id: z.string().min(1),
    manifest: manifestSummaryWireSchema,
  });

export const jobAcceptedWireSchema = z
  .object({
    job: z.object({ job_id: z.string().min(1) }).passthrough(),
    scope: scopeWireSchema,
    request_id: z.string().min(1),
    contract_version: z.literal(CONTRACT_VERSION),
  });

export const reviewFindingWireSchema = z
  .object({
    id: reviewFindingIdWireSchema,
    output_revision_id: revisionIdWireSchema,
    episode_stream_id: episodeStreamIdWireSchema,
    start_ns: decimalNsWireSchema,
    end_ns: decimalNsWireSchema,
    finding_type: z
      .string()
      .regex(/^[A-Z][A-Z0-9_:-]*$/)
      .max(96),
    severity: z.enum(["LOW", "MEDIUM", "HIGH", "CRITICAL"]),
    note: z.string().trim().min(1).max(8192),
    immutable: z.literal(true),
    created_at: isoDateTimeWireSchema,
  })
  .superRefine((value, context) => {
    if (BigInt(value.start_ns) >= BigInt(value.end_ns)) {
      context.addIssue({
        code: "custom",
        path: ["end_ns"],
        message: "range must be [start,end)",
      });
    }
  });

export const reviewDecisionWireSchema = z
  .object({
    id: reviewDecisionIdWireSchema,
    output_version_id: versionIdWireSchema,
    decision: z.enum(["APPROVED", "RETURNED"]),
    immutable: z.literal(true),
    created_at: isoDateTimeWireSchema,
  });

export const approveReviewResultWireSchema = z
  .object({
    review_decision: reviewDecisionWireSchema.extend({
      decision: z.literal("APPROVED"),
    }),
    output_version: z
      .object({
        id: versionIdWireSchema,
        status: z.literal("REVIEWING"),
        version_token: z.string().min(16),
      }),
    job: z.object({ job_id: z.string().min(1) }).passthrough(),
    scope: scopeWireSchema,
    request_id: z.string().min(1),
    contract_version: z.literal(CONTRACT_VERSION),
  })
  .superRefine((value, context) => {
    if (value.review_decision.output_version_id !== value.output_version.id) {
      context.addIssue({
        code: "custom",
        path: ["output_version", "id"],
        message: "approved version identity mismatch",
      });
    }
  });

export const returnReviewResultDataWireSchema = z
  .object({
    scope: scopeWireSchema,
    review_decision: reviewDecisionWireSchema.extend({
      decision: z.literal("RETURNED"),
    }),
    findings: z.array(reviewFindingWireSchema).min(1),
    review_finding_ids: z.array(reviewFindingIdWireSchema).min(1),
    output_version: z
      .object({
        id: versionIdWireSchema,
        status: z.literal("RETURNED"),
        version_token: z.string().min(16),
      }),
    successor_draft_id: draftIdWireSchema,
    supersedes_draft_id: draftIdWireSchema,
    returned_from_version_id: versionIdWireSchema,
    returned_from_review_decision_id: reviewDecisionIdWireSchema,
  })
  .superRefine((value, context) => {
    const ids = value.findings.map((finding) => finding.id);
    if (
      new Set(ids).size !== ids.length ||
      new Set(value.review_finding_ids).size !== value.review_finding_ids.length
    ) {
      context.addIssue({
        code: "custom",
        path: ["review_finding_ids"],
        message: "finding IDs must be unique",
      });
    }
    if (new Set(ids).size !== ids.length) {
      context.addIssue({
        code: "custom",
        path: ["findings"],
        message: "finding IDs must be unique",
      });
    }
    if (
      ids.length !== value.review_finding_ids.length ||
      ids.some((id, index) => id !== value.review_finding_ids[index])
    ) {
      context.addIssue({
        code: "custom",
        path: ["review_finding_ids"],
        message: "finding order mismatch",
      });
    }
    if (
      value.output_version.id !== value.returned_from_version_id ||
      value.returned_from_version_id !== value.review_decision.output_version_id
    ) {
      context.addIssue({
        code: "custom",
        path: ["returned_from_version_id"],
        message: "version mismatch",
      });
    }
    if (value.returned_from_review_decision_id !== value.review_decision.id) {
      context.addIssue({
        code: "custom",
        path: ["returned_from_review_decision_id"],
        message: "decision mismatch",
      });
    }
    if (value.successor_draft_id === value.supersedes_draft_id) {
      context.addIssue({
        code: "custom",
        path: ["successor_draft_id"],
        message: "successor must be new",
      });
    }
  });

export const returnReviewResultWireSchema = successEnvelope(
  returnReviewResultDataWireSchema,
);

const deletionCheckWireSchema = z
  .object({
    check_type: z.enum([
      "ACTIVE_REFERENCES",
      "RETENTION",
      "LEGAL_HOLD",
      "PERMISSION",
      "CONCURRENT_JOBS",
      "CURRENT_READY",
      "AUDIT_PROTECTION",
    ]),
    passed: z.boolean(),
    blocked_reasons: z.array(blockedReasonWireSchema),
    observed_policy_version: z.string().nullable().optional(),
    retained_until: isoDateTimeWireSchema.nullable().optional(),
  });

export const deletionPreflightWireSchema = z
  .object({
    scope: scopeWireSchema,
    resource_type: z.enum(["DATASET", "DATASET_VERSION"]),
    resource_id: z.string().min(1),
    capability_status: z.literal("RESERVED_CONDITIONAL"),
    executable: z.literal(false),
    domain_clear: z.boolean(),
    preflight_token: z.string().min(32).max(2048),
    expires_at: isoDateTimeWireSchema,
    checks: z.array(deletionCheckWireSchema).length(7),
    async_impact: z
      .object({
        object_count: decimalIntegerWireSchema,
        estimated_bytes: decimalIntegerWireSchema,
        dependent_projection_count: decimalIntegerWireSchema,
        requires_async_job: z.literal(true),
      }),
    blocked_reasons: z.array(blockedReasonWireSchema),
  });


export type ReturnReviewResultWire = z.infer<
  typeof returnReviewResultDataWireSchema
>;
export type DeletionPreflightWire = z.infer<typeof deletionPreflightWireSchema>;
export type ReviewChecksWire = z.infer<typeof reviewChecksDataWireSchema>;
export type CreateDatasetRequestWire = z.infer<
  typeof createDatasetRequestWireSchema
>;
export type ApproveReviewCommandWire = z.infer<
  typeof approveReviewCommandWireSchema
>;
export type ApproveReviewResultWire = z.infer<
  typeof approveReviewResultWireSchema
>;
export type ReturnReviewCommandWire = z.infer<
  typeof returnReviewCommandWireSchema
>;
export type VersionManifestWire = z.infer<typeof versionManifestWireSchema>;
