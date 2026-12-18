import { z } from "zod";
import type {
  RobotModel,
  RobotModelVersion,
} from "../../../entities/robot-model";
import type {
  components,
  operations,
} from "../../../shared/api/generated/platform";

export const id = z.string().min(1).max(128);

export const blockedReasonSchema = z
  .object({ code: z.string(), message: z.string() })
;

export const scopeSchema = z
  .object({ organization_id: id, project_id: id.optional() })
;

export const modelWireSchema = z
  .object({
    id,
    manufacturer: z.string(),
    model_code: z.string(),
    display_name: z.string(),
    current_published_version_id: id.nullable(),
  })
;

export const versionWireSchema = z
  .object({
    id,
    robot_model_id: id,
    version_label: z.string(),
    lifecycle: z.string(),
    asset_availability: z.string(),
    publish_readiness: z.string(),
    asset_manifest_hash: z.string().nullable(),
    validation_input_hash: z.string().nullable(),
    etag: z.string(),
    allowed_actions: z.array(z.string()),
    blocked_reasons: z.array(blockedReasonSchema),
  })
;

export const pageInfoSchema = z
  .object({
    has_next_page: z.boolean(),
    has_previous_page: z.boolean(),
    start_cursor: z.string().nullable(),
    end_cursor: z.string().nullable(),
  })
;

export const assetRoleSchema = z.enum([
  "URDF",
  "MESH",
  "TEXTURE",
  "CONFIG",
  "DOCUMENTATION",
]);

const assetUploadStatusSchema = z.enum([
  "UPLOADING",
  "COMPLETED",
  "CANCELLED",
  "FAILED",
]);

const assetSchema = z
  .object({
    asset_id: z.string().min(1),
    relative_path: z.string().min(1).max(1024),
    role: assetRoleSchema,
    media_type: z.string().min(1).max(128),
    size_bytes: z.number().int().positive(),
    sha256: z.string().regex(/^[0-9a-f]{64}$/u),
    created_at: z.string().datetime({ offset: true }),
  })
;

export const assetPageWireSchema = z
  .object({
    items: z.array(assetSchema),
    scope: scopeSchema,
    request_id: id,
  })
;

export const assetDownloadWireSchema = z
  .object({
    asset_id: id,
    download_url: z.string().min(1),
    expires_at: z.string().datetime({ offset: true }),
    sha256: z.string().regex(/^[0-9a-f]{64}$/u),
    media_type: z.string().min(1),
  })
  .strict();

export const robotModelViewerAssetGrantWire = z.object({
  asset: assetSchema,
  authorization: assetDownloadWireSchema,
  preview: assetDownloadWireSchema.extend({
    source_sha256: z.string().regex(/^[a-f0-9]{64}$/u),
    size_bytes: z.number().int().positive(),
    policy: z.enum(["mesh-qem-v1", "mesh-indexed-glb-v2"]),
  }).nullish(),
});

export {
  assetSchema as robotModelAssetWire,
  assetDownloadWireSchema as robotModelAssetAuthorizationWire,
};

export const assetPartAuthorizationWireSchema = z
  .object({
    part_number: z.number().int().min(1).max(10_000),
    url: z.string().min(1),
    expires_at: z.string().datetime({ offset: true }),
  })
;

export const assetPartAuthorizationPageWireSchema = z
  .object({ items: z.array(assetPartAuthorizationWireSchema) })
;

const assetUploadFileWireSchema = z
  .object({
    relative_path: z.string().min(1).max(1024),
    role: assetRoleSchema,
    media_type: z.string().min(1).max(128),
    size_bytes: z.number().int().positive(),
    sha256: z.string().regex(/^[0-9a-f]{64}$/u),
    status: assetUploadStatusSchema,
    part_size_bytes: z.number().int().positive(),
    total_parts: z.number().int().min(1).max(10_000),
    part_authorizations: z.array(assetPartAuthorizationWireSchema),
  })
;

export const robotModelAssetUploadEnvelopeWireSchema = z
  .object({
    data: z
      .object({
        upload_id: z.string().min(1),
        version_id: id,
        status: assetUploadStatusSchema,
        files: z.array(assetUploadFileWireSchema),
        created_at: z.string().datetime({ offset: true }),
        updated_at: z.string().datetime({ offset: true }),
        completed_at: z
          .string()
          .datetime({ offset: true })
          .nullable()
          .optional(),
      })
,
    scope: scopeSchema,
    request_id: id,
  })
;

export type RobotModelAsset = components["schemas"]["RobotModelAsset"];

export type RobotModelAssetDownloadAuthorization =
  components["schemas"]["RobotModelAssetDownloadAuthorization"];

export type CreateRobotModelAssetUploadRequest =
  operations["createRobotModelAssetUploadSession"]["requestBody"]["content"]["application/json"];

export type AuthorizeRobotModelAssetPartsRequest =
  operations["authorizeRobotModelAssetParts"]["requestBody"]["content"]["application/json"];

export type CompleteRobotModelAssetFileRequest =
  operations["completeRobotModelAssetUploadFile"]["requestBody"]["content"]["application/json"];

export type ReplaceRobotModelJointMappingsRequest =
  operations["replaceRobotModelJointMappings"]["requestBody"]["content"]["application/json"];

export type PublishRobotModelVersionRequest =
  operations["publishRobotModelVersion"]["requestBody"]["content"]["application/json"];

export type RobotModelJointMapping =
  components["schemas"]["RobotModelJointMapping"];

export type RobotModelPublishPreflight =
  components["schemas"]["RobotModelPublishPreflight"];

export interface RobotModelBinding {
  readonly binding_id: string;
  readonly robot_id: string;
  readonly version_id: string;
  readonly status: "ACTIVE" | "SUPERSEDED" | "REVOKED";
  readonly bound_at: string;
  readonly unbound_at: string | null;
}

export interface RobotModelAssetUploadInput {
  readonly file: File;
  readonly relativePath: string;
  readonly role: components["schemas"]["RobotAssetRole"];
  readonly mediaType: string;
  readonly sha256: string;
}

export const robotModelsPageWireSchema = z
  .object({
    items: z.array(modelWireSchema),
    page_info: pageInfoSchema,
    snapshot_at: z.string().datetime({ offset: true }),
    scope: scopeSchema,
    request_id: id,
    contract_version: z.string(),
  })
;

export const robotModelVersionEnvelopeWireSchema = z
  .object({
    data: versionWireSchema,
    scope: scopeSchema,
    request_id: id,
    contract_version: z.string(),
  })
;

const lifecycles = ["DRAFT", "PUBLISHED", "DISABLED"] as const;

const availability = ["UNKNOWN", "AVAILABLE", "PARTIAL", "MISSING"] as const;

const readiness = [
  "CONFIGURATION_REQUIRED",
  "MAPPING_REQUIRED",
  "SAMPLE_VALIDATION_REQUIRED",
  "READY",
  "BLOCKED",
] as const;

export function adaptRobotModel(
  wire: z.infer<typeof modelWireSchema>,
): RobotModel {
  return {
    id: wire.id,
    manufacturer: wire.manufacturer,
    modelCode: wire.model_code,
    displayName: wire.display_name,
    currentPublishedVersionId: wire.current_published_version_id,
  };
}

export function adaptRobotModelVersion(
  wire: z.infer<typeof versionWireSchema>,
): RobotModelVersion {
  return {
    id: wire.id,
    robotModelId: wire.robot_model_id,
    versionLabel: wire.version_label,
    lifecycle: lifecycles.includes(
      wire.lifecycle as (typeof lifecycles)[number],
    )
      ? (wire.lifecycle as (typeof lifecycles)[number])
      : "UNKNOWN",
    assetAvailability: availability.includes(
      wire.asset_availability as (typeof availability)[number],
    )
      ? (wire.asset_availability as (typeof availability)[number])
      : "UNKNOWN",
    publishReadiness: readiness.includes(
      wire.publish_readiness as (typeof readiness)[number],
    )
      ? (wire.publish_readiness as (typeof readiness)[number])
      : "UNKNOWN",
    assetManifestHash: wire.asset_manifest_hash,
    validationInputHash: wire.validation_input_hash,
    etag: wire.etag,
    allowedActions: wire.allowed_actions,
    blockedReasons: wire.blocked_reasons,
  };
}

export const jointMappingWireSchema = z
  .object({
    source_joint_name: z.string().min(1).max(256),
    target_joint_name: z.string().min(1).max(256),
    direction: z.enum(["SAME", "INVERTED"]),
  })
;

export const jointMappingPageWireSchema = z
  .object({
    items: z.array(jointMappingWireSchema),
    mapping_hash: z
      .string()
      .regex(/^[0-9a-f]{64}$/u)
      .nullable(),
    scope: scopeSchema,
    request_id: id,
  })
;

export const preflightWireSchema = z
  .object({
    data: z
      .object({
        allowed: z.boolean(),
        preflight_token: z.string().min(1).nullable(),
        expires_at: z.string().datetime({ offset: true }).nullable(),
        expected_etag: z.string().min(1),
        asset_manifest_hash: z
          .string()
          .regex(/^[0-9a-f]{64}$/u)
          .nullable(),
        mapping_hash: z
          .string()
          .regex(/^[0-9a-f]{64}$/u)
          .nullable(),
        checks: z.array(
          z
            .object({
              code: z.string().min(1),
              passed: z.boolean(),
              message: z.string().min(1),
            })
,
        ),
        blockers: z.array(blockedReasonSchema),
      })
,
    scope: scopeSchema,
    request_id: id,
  })
;

export const bindingWireSchema = z
  .object({
    binding_id: z.string().min(1),
    robot_id: id,
    version_id: id,
    status: z.enum(["ACTIVE", "SUPERSEDED", "REVOKED"]),
    bound_at: z.string().datetime({ offset: true }),
    unbound_at: z.string().datetime({ offset: true }).nullable(),
  })
;

export const bindingPageWireSchema = z
  .object({
    items: z.array(bindingWireSchema),
    scope: z.object({ organization_id: id }),
    request_id: id,
  })
;

