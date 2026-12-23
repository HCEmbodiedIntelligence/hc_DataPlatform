import type { components } from "../../../shared/api/generated/platform";
import { request } from "../../../shared/api/http-client";
import type { Scope } from "../../../shared/scope/model";

export type ContinuousRecording = components["schemas"]["ContinuousRecording"];
export type ContinuousRecordingEnvelope =
  components["schemas"]["ContinuousRecordingEnvelope"];
export type ContinuousRecordingPage =
  components["schemas"]["ContinuousRecordingPage"];
export type RecordingVideoSourceEnvelope =
  components["schemas"]["RecordingVideoSourceEnvelope"];
export type RecordingVideoSource =
  components["schemas"]["RecordingVideoSource"];
export type RecordingSensorWindow =
  components["schemas"]["RecordingSensorWindow"];
export type SaveSliceDraftCommand =
  components["schemas"]["SaveSliceDraftCommand"];
export type SliceRevisionEnvelope =
  components["schemas"]["SliceRevisionEnvelope"];
export type EpisodeProcessing = components["schemas"]["EpisodeProcessing"];
export type EpisodeProcessingPage =
  components["schemas"]["EpisodeProcessingPage"];

export interface RecordingScope extends Scope {
  readonly projectId: string;
  readonly regionCode: string;
}

export interface RecordingSensorWindowQuery {
  readonly topic?: string;
  readonly startOffsetNs: string;
  readonly endOffsetNs: string;
  readonly maximumSamples?: number;
}

export interface RecordingGateway {
  retryQuality?(
    scope: RecordingScope,
    recordingId: string,
    requestId: string,
  ): Promise<ContinuousRecordingEnvelope>;
  list(
    scope: RecordingScope,
    signal?: AbortSignal,
  ): Promise<ContinuousRecordingPage>;
  detail(
    scope: RecordingScope,
    recordingId: string,
    signal?: AbortSignal,
  ): Promise<ContinuousRecordingEnvelope>;
  sensorTopics(scope: RecordingScope, uploadId: string, signal: AbortSignal): Promise<string[]>;
  videoSources(
    scope: RecordingScope,
    recordingId: string,
    signal?: AbortSignal,
  ): Promise<RecordingVideoSourceEnvelope>;
  sensorWindow(
    scope: RecordingScope,
    recordingId: string,
    query: RecordingSensorWindowQuery,
    signal?: AbortSignal,
  ): Promise<RecordingSensorWindow>;
  processing(
    scope: RecordingScope,
    recordingId: string,
    signal?: AbortSignal,
  ): Promise<EpisodeProcessingPage>;
  saveDraft(
    scope: RecordingScope,
    recordingId: string,
    command: SaveSliceDraftCommand,
    etag: string,
  ): Promise<SliceRevisionEnvelope>;
  finalize(
    scope: RecordingScope,
    recordingId: string,
    expectedDraftRevision: number,
    etag: string,
  ): Promise<SliceRevisionEnvelope>;
  previewFrameTrim?(
    scope: RecordingScope,
    command: FrameTrimRequest,
    signal?: AbortSignal,
  ): Promise<FrameTrimBatchResponse>;
  applyFrameTrim?(
    scope: RecordingScope,
    command: FrameTrimRequest,
  ): Promise<FrameTrimBatchResponse>;
}

export interface FrameTrimRequest {
  readonly dataset_ids: readonly string[];
  readonly threshold_rad: number;
  readonly head_buffer_frames: number;
  readonly tail_buffer_frames: number;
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
  readonly fps: number | null;
  readonly total_frames: number;
  readonly arm_joint_count: number;
  readonly t_move: number | null;
  readonly t_stop: number | null;
  readonly keep_start: number;
  readonly keep_end: number;
  readonly head_trimmed: number;
  readonly tail_trimmed: number;
  readonly kept_frames: number;
  readonly existing_excluded_frames: number;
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

function root(scope: RecordingScope): string {
  return `/projects/${encodeURIComponent(scope.projectId)}/regions/${encodeURIComponent(scope.regionCode)}/continuous-recordings`;
}

export const recordingGateway: RecordingGateway = {
  retryQuality: (scope, recordingId, requestId) =>
    request<ContinuousRecordingEnvelope>({
      method: "POST",
      path: `${root(scope)}/${encodeURIComponent(recordingId)}/quality:retry`,
      scope,
      body: { request_id: requestId },
    }),
  list: (scope, signal) =>
    request<ContinuousRecordingPage>({
      method: "GET",
      path: root(scope),
      scope,
      ...(signal ? { signal } : {}),
    }),

  detail: (scope, recordingId, signal) =>
    request<ContinuousRecordingEnvelope>({
      method: "GET",
      path: `${root(scope)}/${encodeURIComponent(recordingId)}`,
      scope,
      cache: "no-store",
      ...(signal ? { signal } : {}),
    }),

  async sensorTopics(scope, uploadId, signal) {
    const { upload } = await request<components["schemas"]["RecordingUploadEnvelope"]>({
      method: "GET",
      path: `${root(scope)}/uploads/${encodeURIComponent(uploadId)}`,
      scope,
      cache: "no-store",
      signal,
    });
    return upload.command.recording_config.sensors.map((sensor) => sensor.topic);
  },

  videoSources: (scope, recordingId, signal) =>
    request<RecordingVideoSourceEnvelope>({
      method: "GET",
      path: `${root(scope)}/${encodeURIComponent(recordingId)}/video-sources`,
      scope,
      cache: "no-store",
      ...(signal ? { signal } : {}),
    }),

  sensorWindow: (scope, recordingId, query, signal) =>
    request<RecordingSensorWindow>({
      method: "GET",
      path: `${root(scope)}/${encodeURIComponent(recordingId)}/sensor-window`,
      scope,
      cache: "no-store",
      query: {
        ...(query.topic ? { topic: query.topic } : {}),
        start_offset_ns: query.startOffsetNs,
        end_offset_ns: query.endOffsetNs,
        maximum_samples: query.maximumSamples ?? 5_000,
      },
      ...(signal ? { signal } : {}),
    }),

  processing: (scope, recordingId, signal) =>
    request<EpisodeProcessingPage>({
      method: "GET",
      path: `${root(scope)}/${encodeURIComponent(recordingId)}/episodes`,
      scope,
      cache: "no-store",
      ...(signal ? { signal } : {}),
    }),

  saveDraft: (scope, recordingId, command, etag) =>
    request<SliceRevisionEnvelope>({
      method: "PUT",
      path: `${root(scope)}/${encodeURIComponent(recordingId)}/slice-draft`,
      scope,
      ifMatch: etag,
      body: command,
    }),

  finalize: (scope, recordingId, expectedDraftRevision, etag) =>
    request<SliceRevisionEnvelope>({
      method: "POST",
      path: `${root(scope)}/${encodeURIComponent(recordingId)}/slice-draft:finalize`,
      scope,
      ifMatch: etag,
      body: { expected_draft_revision: expectedDraftRevision },
    }),

  previewFrameTrim: (scope, command, signal) =>
    request<FrameTrimBatchResponse>({
      method: "POST",
      path: `${root(scope)}/frame-trim:preview`,
      scope,
      body: command,
      ...(signal ? { signal } : {}),
    }),

  applyFrameTrim: (scope, command) =>
    request<FrameTrimBatchResponse>({
      method: "POST",
      path: `${root(scope)}/frame-trim:apply`,
      scope,
      body: command,
    }),
};
