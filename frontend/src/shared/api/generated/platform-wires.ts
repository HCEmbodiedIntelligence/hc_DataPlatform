// AUTO-GENERATED — DO NOT EDIT
// Source: production-composed runtime create_app(...).openapi()
// Runtime-OpenAPI-SHA256: e238c4ea7dab48e695ca79008b039e862eaed358562eefa02ec0b9eedf625ed1
// Response projections: unknown object fields are stripped; defaults are not filled.
import { z } from "zod";
import type { components } from "./platform";

export const CollectionReleaseExclusionWire = z.object({
  episode_id: z.string(),
  reason: z
    .string()
    .pipe(
      z.literal([
        "ANNOTATION_NOT_APPROVED",
        "ANNOTATION_TASK_SELECTION_REQUIRED",
        "NOT_SELECTED",
      ]),
    ),
}) satisfies z.ZodType<components["schemas"]["CollectionReleaseExclusion"]>;
export const CollectionReleasePreflightWire = z.object({
  annotation_task_options: z.record(z.string(), z.array(z.string())),
  collection_manifest_sha256: z
    .string()
    .regex(new RegExp("^[0-9a-f]{64}$", "u")),
  collection_version_id: z.string(),
  content_hash: z.string().regex(new RegExp("^[0-9a-f]{64}$", "u")),
  dataset_id: z.string(),
  dataset_version: z.string(),
  eligible_episode_ids: z.array(z.string()),
  excluded_episodes: z.array(CollectionReleaseExclusionWire),
}) satisfies z.ZodType<components["schemas"]["CollectionReleasePreflight"]>;
export const CollectionReleaseWire = z.object({
  collection_manifest_sha256: z
    .string()
    .regex(new RegExp("^[0-9a-f]{64}$", "u")),
  collection_version_id: z.string(),
  content_hash: z.string().regex(new RegExp("^[0-9a-f]{64}$", "u")),
  created_at: z.iso.datetime({ offset: true }),
  dataset_id: z.string(),
  dataset_version: z.string(),
  document_sha256: z.string().regex(new RegExp("^[0-9a-f]{64}$", "u")),
  document_size: z.number().int().max(67108864).gt(0),
  eligible_episode_ids: z.array(z.string()).min(1),
  excluded_episodes: z.array(CollectionReleaseExclusionWire),
  format: z.string().pipe(z.literal("hc-collection-release/1")),
  version_id: z
    .string()
    .regex(new RegExp("^version_release_[0-9a-f]{32}$", "u")),
}) satisfies z.ZodType<components["schemas"]["CollectionRelease"]>;
export const LeRobotCapabilityReasonWire = z.object({
  code: z.string(),
  detail: z.string(),
  stage: z.string().pipe(z.literal(["STORAGE", "PROCESSING"])),
}) satisfies z.ZodType<components["schemas"]["LeRobotCapabilityReason"]>;
export const LeRobotCapabilitiesWire = z.object({
  capability_revision: z.string(),
  info_sha256: z.string().regex(new RegExp("^[a-f0-9]{64}$", "u")),
  output_storage_format: z
    .union([z.string().pipe(z.literal("lerobot_v3")), z.null()])
    .optional(),
  processing_supported: z.boolean(),
  profile_id: z.union([z.string(), z.null()]).optional(),
  reasons: z.array(LeRobotCapabilityReasonWire),
  schema_version: z.string().pipe(z.literal("lerobot-capabilities/v1")),
  storage_supported: z.boolean(),
  validation_scope: z.string().pipe(z.literal("DECLARED_METADATA")),
}) satisfies z.ZodType<components["schemas"]["LeRobotCapabilities"]>;
export const TaskStorageCategoryWire = z.object({
  bytes: z.string().regex(new RegExp("^(0|[1-9][0-9]*)$", "u")),
  category: z
    .string()
    .pipe(
      z.literal([
        "RAW",
        "EPISODE",
        "PROCESSING",
        "ANNOTATION",
        "EXPORT",
        "OTHER",
      ]),
    ),
  file_count: z.number().int().min(0),
}) satisfies z.ZodType<components["schemas"]["TaskStorageCategory"]>;
export const StorageDiskUsageWire = z.object({
  available_bytes: z.string().regex(new RegExp("^(0|[1-9][0-9]*)$", "u")),
  reserved_bytes: z.string().regex(new RegExp("^(0|[1-9][0-9]*)$", "u")),
  total_bytes: z.string().regex(new RegExp("^(0|[1-9][0-9]*)$", "u")),
  used_bytes: z.string().regex(new RegExp("^(0|[1-9][0-9]*)$", "u")),
}) satisfies z.ZodType<components["schemas"]["StorageDiskUsage"]>;
export const StoragePurposeUsageWire = z.object({
  bytes: z.union([
    z.string().regex(new RegExp("^(0|[1-9][0-9]*)$", "u")),
    z.null(),
  ]),
  category: z.string(),
  description: z.string(),
  label: z.string(),
  retention: z.string().pipe(z.literal(["KEEP", "CONDITIONAL", "REVIEW"])),
}) satisfies z.ZodType<components["schemas"]["StoragePurposeUsage"]>;
export const StorageLocationUsageWire = z.object({
  categories: z.array(StoragePurposeUsageWire),
  complete: z.boolean(),
  label: z.string(),
  location: z.string().pipe(z.literal(["LOCAL", "OSS"])),
  note: z.string(),
  scope: z.string(),
  total_bytes: z.string().regex(new RegExp("^(0|[1-9][0-9]*)$", "u")),
}) satisfies z.ZodType<components["schemas"]["StorageLocationUsage"]>;
export const TaskStorageSummaryWire = z.object({
  annotation_complete_count: z.number().int().min(0),
  categories: z.array(TaskStorageCategoryWire),
  episode_count: z.number().int().min(0),
  export_count: z.number().int().min(0),
  file_count: z.number().int().min(0),
  group_id: z.string(),
  raw_count: z.number().int().min(0),
  shared_bytes: z.string().regex(new RegExp("^(0|[1-9][0-9]*)$", "u")),
  task_code: z.union([z.string(), z.null()]).optional(),
  task_name: z.string(),
  total_bytes: z.string().regex(new RegExp("^(0|[1-9][0-9]*)$", "u")),
}) satisfies z.ZodType<components["schemas"]["TaskStorageSummary"]>;
export const ProjectTaskStorageWire = z.object({
  categories: z.array(TaskStorageCategoryWire),
  database_bytes: z
    .union([z.string().regex(new RegExp("^(0|[1-9][0-9]*)$", "u")), z.null()])
    .optional(),
  disk: z.union([StorageDiskUsageWire, z.null()]).optional(),
  disks: z.record(z.string(), StorageDiskUsageWire).optional(),
  file_count: z.number().int().min(0),
  object_store_bytes: z
    .union([z.string().regex(new RegExp("^(0|[1-9][0-9]*)$", "u")), z.null()])
    .optional(),
  object_store_file_count: z
    .union([z.number().int().min(0), z.null()])
    .optional(),
  observed_at: z.iso.datetime({ offset: true }),
  project_id: z.string(),
  storage_locations: z.array(StorageLocationUsageWire),
  tasks: z.array(TaskStorageSummaryWire),
  total_bytes: z.string().regex(new RegExp("^(0|[1-9][0-9]*)$", "u")),
  warnings: z.array(z.string()),
}) satisfies z.ZodType<components["schemas"]["ProjectTaskStorage"]>;
export const TaskStorageFileWire = z.object({
  bytes: z.string().regex(new RegExp("^(0|[1-9][0-9]*)$", "u")),
  category: z
    .string()
    .pipe(
      z.literal([
        "RAW",
        "EPISODE",
        "PROCESSING",
        "ANNOTATION",
        "EXPORT",
        "OTHER",
      ]),
    ),
  file_id: z.string(),
  name: z.string(),
  record_name: z.string(),
  related_task_names: z.array(z.string()),
  relative_path: z.string(),
  robot_name: z.string(),
  shared: z.boolean(),
  status: z.string(),
  updated_at: z.iso.datetime({ offset: true }),
}) satisfies z.ZodType<components["schemas"]["TaskStorageFile"]>;
export const TaskStorageFilePageWire = z.object({
  group_id: z.string(),
  items: z.array(TaskStorageFileWire),
  limit: z.number().int().min(1).max(100),
  observed_at: z.iso.datetime({ offset: true }),
  offset: z.number().int().min(0),
  project_id: z.string(),
  total_bytes: z.string().regex(new RegExp("^(0|[1-9][0-9]*)$", "u")),
  total_count: z.number().int().min(0),
}) satisfies z.ZodType<components["schemas"]["TaskStorageFilePage"]>;
