import { request } from "../../shared/api/http-client";
import type { Scope } from "../../shared/scope/model";
import { useShellStore } from "../../shared/scope/shell-store";

export interface ModelQcScope extends Scope {
  readonly projectId: string;
  readonly regionCode: string;
}

export interface ModelQcStatusResponse {
  readonly model_configured: boolean;
  readonly model_name: string | null;
  readonly endpoint: string | null;
}

export interface ModelQcScheme {
  readonly name: string;
  readonly revision: number;
  readonly model_name: string | null;
  readonly instructions: string;
  readonly prompt: string;
  readonly enable_l1: boolean;
  readonly enable_l2: boolean;
  readonly enable_l3: boolean;
  readonly thresholds: Readonly<Record<string, number>>;
  readonly is_default?: boolean;
}

export interface ModelQcConfig {
  readonly dataset_ids: readonly string[];
  readonly data_version_ids?: readonly string[];
  readonly scheme_name?: string | null;
  readonly model_name?: string | null;
  readonly instructions?: string;
  readonly enable_l1: boolean;
  readonly enable_l2: boolean;
  readonly enable_l3: boolean;
  readonly task_prompt: string;
  readonly max_frame_gap_factor?: number;
  readonly dead_frame_run?: number;
  readonly dead_frame_diff_threshold?: number;
  readonly min_brightness?: number;
  readonly max_brightness?: number;
  readonly joint_jump_rad?: number;
  readonly tracking_error_rad?: number;
  readonly tracking_error_seconds?: number;
  readonly start_pose_outlier_rad?: number;
  readonly static_joint_std_rad?: number;
  readonly threshold_rad?: number;
  readonly velocity_threshold_rad_s?: number;
  readonly tracking_max_err_rad?: number;
  readonly head_buffer_frames?: number;
  readonly tail_buffer_frames?: number;
  readonly mid_stall_seconds?: number;
  readonly sample_fps?: number;
  readonly min_sample_frames?: number;
  readonly max_sample_frames?: number;
  readonly review_confidence_low?: number;
  readonly review_confidence_high?: number;
  readonly progress_end_threshold?: number;
  readonly progress_recovery_drop?: number;
  readonly recovery_ratio_warn_threshold?: number;
}

export type EpisodeQcTier = "A-Standard" | "A-Recovery" | "Review" | "Reject";

export interface L1EpisodeResult {
  readonly passed: boolean;
  readonly hard_reject_reasons: readonly string[];
  readonly flags: readonly string[];
  readonly nan_inf_count: number;
  readonly video_frame_mismatches: Readonly<Record<string, number>>;
  readonly max_dt_sec: number | null;
  readonly dead_frame_cameras: readonly string[];
  readonly brightness_issue_cameras: readonly string[];
  readonly max_obs_jump_rad: number;
  readonly max_act_jump_rad: number;
  readonly max_tracking_runaway_sec: number;
  readonly start_pose_max_dev_rad: number;
}

export interface L2EpisodeResult {
  readonly repaired: boolean;
  readonly total_frames: number;
  readonly keep_start: number;
  readonly keep_end: number;
  readonly head_trimmed: number;
  readonly tail_trimmed: number;
  readonly kept_frames: number;
  readonly exclusions: readonly (readonly [number, number])[];
  readonly mid_stall: boolean;
  readonly mid_stall_span: readonly [number, number] | null;
  readonly status: string;
}

export interface L3ModelVerdict {
  readonly executed: boolean;
  readonly skipped_reason: string | null;
  readonly task_success: boolean | null;
  readonly confidence: number | null;
  readonly has_recovery: boolean | null;
  readonly start_scene_valid: boolean | null;
  readonly visual_anomaly:
    | "none"
    | "heavy_occlusion"
    | "empty_scene"
    | "severe_blur_glare"
    | null;
  readonly object_cluster: string | null;
  readonly progress_scores: readonly number[] | null;
  readonly progress_recovery_triggered: boolean;
  readonly sampled_frame_indices: readonly number[];
  readonly reasoning: string | null;
}

export interface ModelQcEpisodeItem {
  readonly dataset_id: string;
  readonly episode_id: string;
  readonly data_version_id: string;
  readonly source_file_name: string | null;
  readonly task_id: string | null;
  readonly fps: number | null;
  readonly tier: EpisodeQcTier;
  readonly tier_reasons: readonly string[];
  readonly l1: L1EpisodeResult;
  readonly l2: L2EpisodeResult | null;
  readonly l3: L3ModelVerdict | null;
  readonly error: string | null;
}

export interface BatchHealthReport {
  readonly total_episodes: number;
  readonly tier_counts: Readonly<Record<string, number>>;
  readonly tier_ratios: Readonly<Record<string, number>>;
  readonly l2_repaired_count: number;
  readonly top_reject_reasons: readonly {
    readonly reason: string;
    readonly count: number;
  }[];
  readonly static_joints: readonly {
    readonly index: number;
    readonly name: string;
    readonly std_rad: number;
  }[];
  readonly recovery_ratio: number;
  readonly recovery_warning: string | null;
  readonly object_cluster_distribution: readonly {
    readonly cluster: string;
    readonly count: number;
    readonly ratio: number;
    readonly is_long_tail: boolean;
  }[];
  readonly long_tail_clusters: readonly string[];
  readonly markdown: string;
}

export interface ModelQcJobStatus {
  readonly job_id: string;
  readonly status: "queued" | "running" | "done" | "cancelled" | "failed";
  readonly created_at: number;
  readonly updated_at: number;
  readonly processed_episodes: number;
  readonly total_episodes: number;
  readonly error: string | null;
  readonly config: ModelQcConfig;
  readonly items: readonly ModelQcEpisodeItem[];
  readonly report: BatchHealthReport | null;
}

export interface ModelQcSyncRequest {
  readonly apply_l2_trim: boolean;
  readonly tag_recovery: boolean;
  readonly tag_sku?: boolean;
  readonly submit_reject_deletion: boolean;
  readonly reopen_approved: boolean;
  readonly auto_approve?: boolean;
  readonly auto_approve_l2_trim?: boolean;
}

export interface ModelQcSyncResponse {
  readonly trimmed_count: number;
  readonly recovery_tagged_count: number;
  readonly sku_tagged_count?: number;
  readonly deletion_submitted_count: number;
  readonly skipped_count: number;
  readonly failed_count: number;
  readonly auto_approved_count?: number;
}

function basePath(scope: ModelQcScope): string {
  return `/projects/${encodeURIComponent(scope.projectId)}/regions/${encodeURIComponent(scope.regionCode)}/quality/model-qc`;
}

export function getModelQcStatus(
  scope: ModelQcScope,
  signal?: AbortSignal,
): Promise<ModelQcStatusResponse> {
  return request<ModelQcStatusResponse>({
    method: "GET",
    path: `${basePath(scope)}/status`,
    scope,
    cache: "no-store",
    ...(signal ? { signal } : {}),
  });
}

export function listModelQcSchemes(
  scope: ModelQcScope,
  signal?: AbortSignal,
): Promise<readonly ModelQcScheme[]> {
  return request<readonly ModelQcScheme[]>({
    method: "GET",
    path: `${basePath(scope)}/schemes`,
    scope,
    cache: "no-store",
    ...(signal ? { signal } : {}),
  });
}

export function saveModelQcScheme(
  scope: ModelQcScope,
  scheme: ModelQcScheme,
): Promise<ModelQcScheme> {
  return request<ModelQcScheme>({
    method: "PUT",
    path: `${basePath(scope)}/schemes`,
    scope,
    body: scheme,
  });
}

export function deleteModelQcScheme(
  scope: ModelQcScope,
  name: string,
): Promise<void> {
  return request<void>({
    method: "DELETE",
    path: `${basePath(scope)}/schemes/${encodeURIComponent(name)}`,
    scope,
  });
}

export function enqueueModelQcJob(
  scope: ModelQcScope,
  config: ModelQcConfig,
): Promise<ModelQcJobStatus> {
  return request<ModelQcJobStatus>({
    method: "POST",
    path: `${basePath(scope)}/jobs`,
    scope,
    body: config,
  });
}

export function listModelQcJobs(
  scope: ModelQcScope,
  signal?: AbortSignal,
  limit = 50,
): Promise<readonly ModelQcJobStatus[]> {
  return request<readonly ModelQcJobStatus[]>({
    method: "GET",
    path: `${basePath(scope)}/jobs`,
    query: { limit },
    scope,
    cache: "no-store",
    ...(signal ? { signal } : {}),
  });
}

export function getModelQcJob(
  scope: ModelQcScope,
  jobId: string,
  signal?: AbortSignal,
): Promise<ModelQcJobStatus> {
  return request<ModelQcJobStatus>({
    method: "GET",
    path: `${basePath(scope)}/jobs/${encodeURIComponent(jobId)}`,
    scope,
    cache: "no-store",
    ...(signal ? { signal } : {}),
  });
}

export function cancelModelQcJob(
  scope: ModelQcScope,
  jobId: string,
): Promise<ModelQcJobStatus> {
  return request<ModelQcJobStatus>({
    method: "POST",
    path: `${basePath(scope)}/jobs/${encodeURIComponent(jobId)}/cancel`,
    scope,
  });
}

export function syncModelQcToAnnotation(
  scope: ModelQcScope,
  jobId: string,
  body: ModelQcSyncRequest,
): Promise<ModelQcSyncResponse> {
  return request<ModelQcSyncResponse>({
    method: "POST",
    path: `${basePath(scope)}/jobs/${encodeURIComponent(jobId)}/sync-to-annotation`,
    scope,
    body,
  });
}

export interface QcEpisodeUpload {
  readonly batch_number: number;
  readonly uploaded_at: string;
}

export interface QcEpisodeCandidate {
  readonly task_id: string;
  readonly dataset_id: string;
  readonly data_version_id: string;
  readonly episode_id: string;
  readonly label: string;
  readonly collection_task_id: string | null;
  readonly collection_task_code: string | null;
  readonly collection_task_name: string | null;
  readonly source_file_name: string | null;
  readonly source_display_name: string | null;
  readonly duration_sec: number | null;
  readonly annotation_status: "DRAFT" | "NEEDS_REVISION" | "SUBMITTED" | "APPROVED" | string;
  readonly tag_count: number;
  readonly excluded_frames: number;
  readonly has_exclusions: boolean;
  readonly uploads: readonly QcEpisodeUpload[];
}

export interface FrameTrimRequestPayload {
  readonly dataset_ids: readonly string[];
  readonly data_version_ids?: readonly string[];
  readonly threshold_rad: number;
  readonly head_buffer_frames: number;
  readonly tail_buffer_frames: number;
  readonly velocity_threshold_rad_s?: number;
  readonly tracking_max_err_rad?: number;
  readonly mid_stall_seconds?: number;
  readonly reopen_approved: boolean;
  readonly auto_approve?: boolean;
}

export interface FrameTrimEpisodeItem {
  readonly dataset_id: string;
  readonly episode_id: string;
  readonly data_version_id: string;
  readonly source_file_name?: string | null;
  readonly task_id?: string | null;
  readonly annotation_status?: string | null;
  readonly fps?: number | null;
  readonly total_frames: number;
  readonly arm_joint_count: number;
  readonly t_move?: number | null;
  readonly t_stop?: number | null;
  readonly keep_start: number;
  readonly keep_end: number;
  readonly head_trimmed: number;
  readonly tail_trimmed: number;
  readonly kept_frames: number;
  readonly existing_excluded_frames?: number;
  readonly mid_stall?: boolean;
  readonly mid_stall_span?: readonly [number, number] | null;
  readonly status:
    | "WILL_TRIM"
    | "TRIMMED"
    | "NO_TRIM_NEEDED"
    | "ALREADY_MATCHED"
    | "NO_MOTION"
    | "TOO_SHORT"
    | "SKIPPED_SUBMITTED"
    | "SKIPPED_APPROVED"
    | "FAILED";
  readonly message?: string | null;
}

export interface FrameTrimBatchResponse {
  readonly threshold_rad: number;
  readonly head_buffer_frames: number;
  readonly tail_buffer_frames: number;
  readonly total_episodes: number;
  readonly affected_episodes: number;
  readonly approved_episodes?: number;
  readonly skipped_episodes: number;
  readonly failed_episodes: number;
  readonly total_frames_before: number;
  readonly total_frames_after: number;
  readonly total_head_trimmed: number;
  readonly total_tail_trimmed: number;
  readonly items: readonly FrameTrimEpisodeItem[];
}

export function useQualityScope(): ModelQcScope | null {
  const scope = useShellStore((state) => state.scope);
  if (!scope?.organizationId || !scope.projectId || !scope.regionCode) {
    return null;
  }
  return {
    organizationId: scope.organizationId,
    projectId: scope.projectId,
    regionCode: scope.regionCode,
  };
}

export function listModelQcEpisodes(
  scope: ModelQcScope,
  signal?: AbortSignal,
): Promise<readonly QcEpisodeCandidate[]> {
  return request<readonly QcEpisodeCandidate[]>({
    method: "GET",
    path: `${basePath(scope)}/episodes`,
    scope,
    cache: "no-store",
    ...(signal ? { signal } : {}),
  });
}

function recordingsBasePath(scope: ModelQcScope): string {
  return `/projects/${encodeURIComponent(scope.projectId)}/regions/${encodeURIComponent(scope.regionCode)}/continuous-recordings`;
}

export function previewFrameTrim(
  scope: ModelQcScope,
  body: FrameTrimRequestPayload,
  signal?: AbortSignal,
): Promise<FrameTrimBatchResponse> {
  return request<FrameTrimBatchResponse>({
    method: "POST",
    path: `${recordingsBasePath(scope)}/frame-trim:preview`,
    scope,
    body,
    ...(signal ? { signal } : {}),
  });
}

export function applyFrameTrim(
  scope: ModelQcScope,
  body: FrameTrimRequestPayload,
  signal?: AbortSignal,
): Promise<FrameTrimBatchResponse> {
  return request<FrameTrimBatchResponse>({
    method: "POST",
    path: `${recordingsBasePath(scope)}/frame-trim:apply`,
    scope,
    body,
    ...(signal ? { signal } : {}),
  });
}
