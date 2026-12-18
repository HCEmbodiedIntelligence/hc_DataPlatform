import type { useIngestScope } from "../use-ingest-scope";
import {
  createPlaybackClock,
  type ViewerTimelineTrack,
  type WorkbenchFinding,
} from "../../viewer/index";
import type { RuntimeManifestDiscoveryProjection } from "../../viewer/model/playback/raw-diagnostic-adapter";
import type { StreamDescriptor } from "../../viewer/types";
import { isDomainError } from "../../../shared/api/domain-error";
import { qualityFindingText } from "../../../shared/lib/quality-presentation";
import { createDatasetAlignedMediaSource } from "../../datasets/episodes/aligned-media-source";
import type {
  FormalUploadProcessingStatus,
  FormalQcReport,
  FormalUploadDetail,
  FormalUploadAlignedMediaTarget,
} from "./client";

export type ResolvedFormalUploadDetail = FormalUploadDetail & {
  readonly quality: FormalQcReport;
};

export function problemDescription(error: unknown): string {
  if (!isDomainError(error)) return "上传详情加载失败，请检查网络后重试。";
  const problemCode = error.problemCode
    ? ` 问题代码：${error.problemCode}。`
    : "";
  const retry = error.retryable
    ? " 服务端允许重试。"
    : " 请核对当前作用域或联系项目管理员。";
  return `${error.message}${problemCode}${retry}`;
}

export function formatDate(value: string | undefined): string {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return new Intl.DateTimeFormat("zh-CN", {
    dateStyle: "medium",
    timeStyle: "medium",
  }).format(date);
}

export function statusTone(
  status: FormalQcReport["status"],
): "success" | "warning" | "danger" {
  if (status === "PASS") return "success";
  return status === "RISK" ? "warning" : "danger";
}

export function diagnosticBounds(quality: FormalQcReport): {
  readonly startNs: string;
  readonly endNs: string;
} {
  const start = BigInt(Math.max(0, Math.trunc(quality.start_ns)));
  const suppliedEnd = BigInt(Math.max(0, Math.trunc(quality.end_ns)));
  const end = suppliedEnd > start ? suppliedEnd : start + 1n;
  return { startNs: start.toString(), endNs: end.toString() };
}

export function diagnosticFindings(
  quality: FormalQcReport,
): readonly WorkbenchFinding[] {
  return quality.findings.map((finding, index) => ({
    id: `${finding.code}:${finding.topic}:${finding.start_ns}:${index}`,
    title: qualityFindingText(finding.code).title,
    severity: finding.severity,
    streamLabel: finding.topic,
    topic: finding.topic,
    startNs: String(Math.max(0, Math.trunc(finding.start_ns))),
    endNs: String(Math.max(0, Math.trunc(finding.end_ns))),
    message: qualityFindingText(finding.code).description,
    observed:
      finding.severity === "info"
        ? `${(Number(finding.observed) / 1_000_000_000).toFixed(3)} 秒`
        : String(finding.observed),
    threshold:
      finding.severity === "info" ? undefined : String(finding.threshold),
  }));
}

export function diagnosticTracks(
  quality: FormalQcReport,
): readonly ViewerTimelineTrack[] {
  const { startNs, endNs } = diagnosticBounds(quality);
  return quality.topic_metrics.map((metric) => ({
    id: `topic:${metric.topic}`,
    label: metric.topic,
    segments: [
      {
        id: `coverage:${metric.topic}`,
        label: `${new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 2 }).format(metric.actual_frequency_hz)} Hz · ${new Intl.NumberFormat("zh-CN", { style: "percent", maximumFractionDigits: 1 }).format(metric.coverage_ratio)}`,
        startNs,
        endNs,
        tone: "signal",
      },
    ],
  }));
}


export function rawCameraStreams(
  manifest: RuntimeManifestDiscoveryProjection,
  clock: ReturnType<typeof createPlaybackClock>,
  rawSourceAvailable: boolean,
  detail: FormalUploadDetail,
  scope: NonNullable<ReturnType<typeof useIngestScope>>,
  workflow: FormalUploadProcessingStatus | undefined,
  mediaTarget: FormalUploadAlignedMediaTarget | null | undefined,
  logicalStreams: readonly StreamDescriptor[] | undefined,
): Readonly<Record<string, StreamDescriptor>> {
  const streams: Record<string, StreamDescriptor> = {};
  for (const camera of manifest.cameras) {
    if (workflow?.episode) {
      const logical = logicalStreams?.find(
        (stream) => stream.canonicalPath === camera.topic && stream.mediaSource,
      );
      if (logical) {
        streams[camera.topic] = logical;
        continue;
      }
    }
    const modality = camera.encoding?.toLowerCase().includes("depth")
      ? "depth"
      : "rgb";
    const mediaReady = Boolean(mediaTarget);
    const mediaPending =
      !workflow ||
      workflow.status === "PENDING" ||
      workflow.status === "RUNNING" ||
      (Boolean(workflow.episode) && !logicalStreams);
    streams[camera.topic] = {
      id: `raw-mcap:${camera.camera_id}`,
      canonicalPath: camera.topic,
      displayName: camera.camera_id,
      modality,
      semanticRole: "raw-mcap-camera",
      schema: {
        id: "raw-mcap",
        version: "raw-media-source/v1",
        ...(camera.encoding ? { encoding: camera.encoding } : {}),
      },
      startNs: clock.startNs,
      endNs: clock.endNs,
      ...(camera.frame_id
        ? { frame: { id: camera.frame_id, name: camera.frame_id } }
        : {}),
      availability: mediaReady
        ? "ready"
        : mediaPending
          ? "media-preparing"
          : "missing",
      accessibleSummary: mediaReady
        ? `${camera.camera_id} 已生成固定视频；面板可见时取得授权读取地址。`
        : mediaPending
          ? `${camera.camera_id} 正在处理或加载固定预览。`
          : rawSourceAvailable
            ? `${camera.camera_id} 的原始 MCAP 仍可下载，当前没有可播放的处理结果。`
            : `${camera.camera_id} 尚无可用的 Raw 证据源或可播放版本。`,
      ...(mediaTarget
        ? {
            mediaSource: createDatasetAlignedMediaSource({
              scope: {
                organizationId: scope.organizationId,
                projectId: scope.projectId,
                regionCode: scope.regionCode,
              },
              datasetId: mediaTarget.datasetId,
              binding: {
                rollout_id: detail.session.rollout_id,
                dataset_version: mediaTarget.datasetVersion,
                camera_id: camera.topic,
                fps: mediaTarget.fps,
                start_step: mediaTarget.startStep,
                end_step: mediaTarget.endStep,
              },
              modality,
            }),
          }
        : {}),
    };
  }
  return streams;
}
