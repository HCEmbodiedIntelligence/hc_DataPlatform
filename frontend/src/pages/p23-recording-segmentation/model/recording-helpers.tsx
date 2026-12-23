import { useMemo } from "react";
import { isDomainError } from "../../../shared/api/domain-error";
import { useShellStore } from "../../../shared/scope/shell-store";
import { StatusTag } from "../../../shared/ui/state/StatusTag";
import type {
  ContinuousRecording,
  RecordingGateway,
  RecordingScope,
} from "./api";
import { parseNanoseconds } from "./model";
import { recordingQualityLabel, wholeRecordingLabel } from "./quality";

export interface RecordingPageProps {
  readonly gateway?: RecordingGateway;
  readonly capabilityOverride?: "manage" | "read-only";
}

export type RecordingQueueStage =
  | "QUALITY"
  | "INGESTING"
  | "PENDING"
  | "REVIEW"
  | "SLICED"
  | "CLEANUP";

export function useRecordingScope(): RecordingScope | null {
  const shellScope = useShellStore((state) => state.scope);
  return useMemo(
    () =>
      shellScope?.projectId && shellScope.regionCode
        ? {
            organizationId: shellScope.organizationId,
            projectId: shellScope.projectId,
            regionCode: shellScope.regionCode,
          }
        : null,
    [shellScope?.organizationId, shellScope?.projectId, shellScope?.regionCode],
  );
}

export function pageError(error: unknown, fallback: string): string {
  return isDomainError(error) ? error.message : fallback;
}

export function durationOf(recording: ContinuousRecording): number {
  try {
    return parseNanoseconds(recording.duration_ns);
  } catch {
    return 0;
  }
}

export function statusTag(recording: ContinuousRecording) {
  const wholeLabel = wholeRecordingLabel(recording);
  if (wholeLabel) {
    const status = recording.whole_episode_status ?? recording.status;
    return (
      <StatusTag
        status={status}
        label={wholeLabel}
        tone={
          recording.whole_episode_status === "READY"
            ? "success"
            : ["QC_FAILED", "QC_ERROR", "FAILED"].includes(status)
              ? "danger"
              : "info"
        }
      />
    );
  }
  const qualityLabel = recordingQualityLabel(recording);
  if (qualityLabel) {
    return (
      <StatusTag
        status={recording.status}
        label={qualityLabel}
        tone={
          recording.status === "QC_FAILED" || recording.status === "QC_ERROR"
            ? "danger"
            : "info"
        }
      />
    );
  }
  if (recording.status === "SLICED") {
    return (
      <StatusTag status={recording.status} label="已成片" tone="success" />
    );
  }
  if (recording.current_revision > 0) {
    return <StatusTag status="DRAFT" label="待检查" tone="warning" />;
  }
  return <StatusTag status={recording.status} label="待分割" tone="info" />;
}

export function recordingQueueStage(
  recording: ContinuousRecording,
): RecordingQueueStage {
  if (recording.ingest_mode === "WHOLE_RECORDING") {
    if (recordingQualityLabel(recording)) return "QUALITY";
    return recording.whole_episode_status === "READY"
      ? "PENDING"
      : "INGESTING";
  }
  if (recording.status === "SLICED") return "SLICED";
  if (recordingQualityLabel(recording)) return "QUALITY";
  return recording.current_revision > 0 ? "REVIEW" : "PENDING";
}

export function recordingRowActionLabel(
  recording: ContinuousRecording,
): string {
  if (recording.ingest_mode === "WHOLE_RECORDING") {
    return recording.whole_episode_status === "READY"
      ? "切片与标注"
      : "查看入库进度";
  }
  if (recordingQualityLabel(recording)) return "查看质检";
  if (recording.status === "SLICED") return "查看";
  return recording.current_revision ? "检查切片" : "开始切片";
}
