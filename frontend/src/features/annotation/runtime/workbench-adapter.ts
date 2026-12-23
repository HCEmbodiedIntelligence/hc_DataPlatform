import { readableFallback } from "../../../shared/lib/resource-labels";
import { getRuntimeConfig } from "../../../shared/config/runtime";
import { authorizeAlignedMedia } from "../../aligned-media/authorize-aligned-media";
import { createDatasetPackageMediaSource } from "../../datasets/episodes/package-media-source";
import type {
  DataVisualizationWorkbenchAdapter,
  PlaybackClock,
  StreamDescriptor,
  ViewerMediaSource,
  ViewerTimelineSelection,
  ViewerTimelineTrack,
  WorkbenchCollectionItem,
} from "../../viewer/index";
import {
  annotationDataLabel,
  checkedAnnotationRef,
  sameAnnotationBinding,
  sameAnnotationDataRef,
} from "./annotation-package";
import {
  annotationTaskStatusLabel,
  contractMismatch,
  normalizeStepRateHz,
  scopeForRequest,
  stepToTimelineNs,
  type AnnotationWorkbenchMode,
  type RuntimeAnnotationBundle,
  type RuntimeAnnotationRevision,
  type RuntimeAnnotationScope,
  type RuntimeAnnotationSubmission,
  type RuntimeAnnotationTag,
  type RuntimeAnnotationTask,
  type RuntimeManifestDiscovery,
} from "./contracts";
import { resolveEffectiveExclusions } from "./exclusions";
import { buildTagTimelineTracks } from "./tag-timeline";

function createAlignedMediaSource(
  scope: RuntimeAnnotationScope,
  task: RuntimeAnnotationTask,
  cameraId: string,
): ViewerMediaSource {
  const authorize = async (signal: AbortSignal) => {
    const selector = {
      camera_id: cameraId,
      dataset_id: task.dataset_id,
      dataset_version: task.dataset_version,
      project_id: task.project_id,
      rollout_id: task.rollout_id,
    };
    const descriptor = await authorizeAlignedMedia(
      scopeForRequest(scope),
      selector,
      signal,
    );
    if (
      descriptor.project_id !== task.project_id ||
      descriptor.dataset_id !== task.dataset_id ||
      descriptor.dataset_version !== task.dataset_version ||
      descriptor.rollout_id !== task.rollout_id ||
      descriptor.camera_id !== cameraId
    ) {
      contractMismatch("媒体授权与当前任务、Dataset 版本或相机不一致。");
    }
    return {
      url: resolveAlignedMediaUrl(descriptor.media_url),
      expiresAt: descriptor.expires_at,
      mediaStartSeconds: descriptor.timeline.original_source?.start_seconds,
      mediaEndSeconds: descriptor.timeline.original_source?.end_seconds,
      kind: "rgb-video" as const,
    };
  };
  return { authorize, refresh: authorize };
}

function resolveAlignedMediaUrl(url: string): string {
  if (/^https?:\/\//u.test(url)) return url;
  const origin = globalThis.location?.origin ?? "http://localhost";
  const apiOrigin = new URL(getRuntimeConfig().apiBaseUrl, origin).origin;
  return new URL(url, apiOrigin).toString();
}

export function resolveReviewSubmission(
  bundle: RuntimeAnnotationBundle,
): RuntimeAnnotationSubmission | null {
  const currentId = bundle.task.current_submission_id;
  const submittedRevision = bundle.task.submitted_revision;
  if (
    bundle.task.status !== "SUBMITTED" ||
    !currentId ||
    submittedRevision === null ||
    submittedRevision === undefined
  )
    return null;
  return (
    bundle.history.submissions.find(
      (item) =>
        item.submission_id === currentId &&
        item.task_id === bundle.task.task_id &&
        item.revision === submittedRevision,
    ) ?? null
  );
}

export function resolveReviewRevision(
  bundle: RuntimeAnnotationBundle,
): RuntimeAnnotationRevision | null {
  const submission = resolveReviewSubmission(bundle);
  if (!submission) return null;
  return (
    bundle.history.revisions.find(
      (item) => item.revision === submission.revision,
    ) ?? null
  );
}

export function resolveOriginalRevision(
  bundle: RuntimeAnnotationBundle,
): RuntimeAnnotationRevision | null {
  const revised = resolveReviewRevision(bundle);
  if (!revised) return null;
  if (revised.parent_revision !== null) {
    const parent = bundle.history.revisions.find(
      (item) => item.revision === revised.parent_revision,
    );
    if (parent) return parent;
  }
  return (
    [...bundle.history.revisions]
      .filter((item) => item.revision < revised.revision)
      .sort((left, right) => right.revision - left.revision)[0] ?? null
  );
}

function streamForCamera(
  scope: RuntimeAnnotationScope,
  task: RuntimeAnnotationTask,
  camera: RuntimeManifestDiscovery["cameras"][number],
  frequencyHz: number,
): StreamDescriptor {
  const endStep = Math.max(1, task.base_step_count ?? 1);
  const modality = (camera.encoding ?? "").toLowerCase().includes("depth")
    ? "depth"
    : "rgb";
  return {
    id: camera.camera_id,
    canonicalPath: camera.topic,
    displayName: camera.camera_id,
    modality,
    schema: {
      id: "manifest-camera",
      version:
        task.data_ref?.data_version_id ?? String(task.base_lance_version),
      ...(camera.encoding ? { encoding: camera.encoding } : {}),
    },
    rateHz: frequencyHz,
    startNs: "0",
    endNs: stepToTimelineNs(endStep, frequencyHz),
    ...(camera.frame_id
      ? { frame: { id: camera.frame_id, name: camera.frame_id } }
      : {}),
    availability: "ready",
    accessibleSummary:
      task.data_ref && modality === "depth"
        ? `${camera.camera_id}，RealSense 官方动态着色预览；颜色随帧内分布变化，不代表固定距离。无效深度显示为黑色。`
        : `${camera.camera_id}，来自数据清单的只读相机流，与其他模态共享 ${frequencyHz} Hz 时间光标。`,
    mediaSource: task.data_ref
      ? createDatasetPackageMediaSource({
          scope,
          datasetId: task.dataset_id,
          modality,
          binding: {
            data: checkedAnnotationRef(scope, task)!,
            rollout_id: task.rollout_id,
            feature_key: camera.camera_id,
            modality_key: camera.topic,
            value_kind: null,
            start_step: 0,
            end_step: endStep,
          },
        })
      : createAlignedMediaSource(scope, task, camera.topic),
  };
}

function placeholderCameraStream(
  task: RuntimeAnnotationTask,
  slotIndex: number,
  frequencyHz: number,
): StreamDescriptor {
  const endStep = Math.max(1, task.base_step_count ?? 1);
  const slotNumber = slotIndex + 1;
  return {
    id: `camera-slot-${slotNumber}`,
    canonicalPath: `/camera-slots/${slotNumber}`,
    displayName: `摄像头 ${slotNumber}`,
    modality: "rgb",
    semanticRole: "camera-slot-placeholder",
    schema: {
      id: "camera-slot-placeholder",
      version:
        task.data_ref?.data_version_id ?? String(task.base_lance_version),
    },
    rateHz: frequencyHz,
    startNs: "0",
    endNs: stepToTimelineNs(endStep, frequencyHz),
    availability: "missing",
    accessibleSummary: `第 ${slotNumber} 个视频槽位尚未接入摄像头。真实视频会按数据清单顺序从第一格开始显示。`,
  };
}

function tagTracks(
  mode: AnnotationWorkbenchMode,
  bundle: RuntimeAnnotationBundle,
  tags: readonly RuntimeAnnotationTag[],
): readonly ViewerTimelineTrack[] {
  const frequencyHz = normalizeStepRateHz(bundle.datasetVersion.frequency_hz);
  const schemaLabels = new Map(
    bundle.schema.document.nodes.map((node) => [
      node.tag_id,
      node.display_name,
    ]),
  );
  const intervalTracks = (
    idPrefix: string,
    labelPrefix: string,
    values: readonly RuntimeAnnotationTag[],
    tone: "phase" | "action" | "tag-level",
  ): readonly ViewerTimelineTrack[] => {
    return buildTagTimelineTracks({
      tags: values,
      schemaLabels,
      stepToNs: (step) => stepToTimelineNs(step, frequencyHz),
      idPrefix,
      labelPrefix,
      tone,
    });
  };
  const operations = {
    id: "revision-operations",
    label: "数据修订",
    segments: (
      bundle.draft?.operations ??
      resolveReviewRevision(bundle)?.operations ??
      []
    ).map((operation) => ({
      id: operation.operation_id,
      label: operation.kind === "EXCLUDE" ? "排除" : "恢复",
      startNs: stepToTimelineNs(operation.start_step, frequencyHz),
      endNs: stepToTimelineNs(operation.end_step, frequencyHz),
      tone:
        operation.kind === "EXCLUDE"
          ? ("issue" as const)
          : ("quality-pass" as const),
    })),
  } satisfies ViewerTimelineTrack;
  const effectiveExclusions = resolveEffectiveExclusions(bundle, mode);
  const baseStepCount = bundle.task.base_step_count ?? null;
  const exclusionTrack: ViewerTimelineTrack | null =
    effectiveExclusions.length > 0
      ? {
          id: "frame-trim-exclusions",
          label: "帧级裁剪（已排除）",
          segments: effectiveExclusions.map((span) => {
            const count = span.end_step - span.start_step;
            const kindLabel =
              span.start_step === 0
                ? "开头裁剪"
                : baseStepCount !== null && span.end_step === baseStepCount
                  ? "结尾裁剪"
                  : "排除";
            return {
              id: `exclusion-${span.start_step}-${span.end_step}`,
              label: `${kindLabel} ${span.start_step}–${span.end_step} 帧 (${count}帧)`,
              startNs: stepToTimelineNs(span.start_step, frequencyHz),
              endNs: stepToTimelineNs(span.end_step, frequencyHz),
              tone: "issue" as const,
            };
          }),
        }
      : null;
  if (mode === "annotation") {
    const baseTracks = intervalTracks("tag-intervals", "Tag", tags, "tag-level");
    return exclusionTrack ? [...baseTracks, exclusionTrack] : baseTracks;
  }
  const original = resolveOriginalRevision(bundle)?.tags ?? [];
  return [
    ...intervalTracks("original-tags", "原始 Tag", original, "phase"),
    ...intervalTracks("revised-tags", "修订 Tag", tags, "action"),
    ...(exclusionTrack ? [exclusionTrack] : []),
    operations,
  ];
}

function collectionItems(
  bundle: RuntimeAnnotationBundle,
  names: Readonly<Record<string, string>> = {},
): readonly WorkbenchCollectionItem[] {
  return bundle.tasks.map((task) => ({
    id: task.task_id,
    label: names[task.task_id] ?? readableFallback("rollout", task.rollout_id),
    description: `${names[task.dataset_id] ?? readableFallback("dataset", task.dataset_id)} · ${annotationDataLabel(task)}`,
    status: annotationTaskStatusLabel(task.status),
    statusTone:
      task.status === "APPROVED"
        ? "success"
        : task.status === "REJECTED"
          ? "error"
          : task.status === "SUBMITTED" || task.status === "NEEDS_REVISION"
            ? "warning"
            : "info",
    facts:
      task.task_id === bundle.task.task_id
        ? [
            { label: "任务 ID", value: task.task_id, technical: true },
            {
              label: "数据结构",
              value: `${task.tag_schema_id} v${task.tag_schema_version}`,
            },
            { label: "数据基线", value: annotationDataLabel(task) },
            {
              label: "区间",
              value:
                task.base_step_count === null ||
                task.base_step_count === undefined
                  ? "未返回"
                  : `${task.base_step_count.toLocaleString("zh-CN")} 步`,
            },
          ]
        : undefined,
  }));
}

export function buildRuntimeWorkbenchAdapter(input: {
  readonly names?: Readonly<Record<string, string>>;
  readonly bundle: RuntimeAnnotationBundle;
  readonly scope: RuntimeAnnotationScope;
  readonly mode: AnnotationWorkbenchMode;
  readonly clock: PlaybackClock;
  readonly tags: readonly RuntimeAnnotationTag[];
  readonly selectedCameraId?: string;
  readonly cameraLimit?: number;
  readonly cameraSlotCount?: number;
  readonly readOnly: boolean;
  readonly onSelectTask?: (taskId: string) => void;
  readonly timelineSelection?: ViewerTimelineSelection;
  readonly onTimeRangeSelect?: (startNs: string, endNs: string) => void;
  readonly onTimeRangeCreate?: (startNs: string, endNs: string) => void;
  readonly onResourceError?: DataVisualizationWorkbenchAdapter["onResourceError"];
}): DataVisualizationWorkbenchAdapter {
  const { bundle, mode } = input;
  const paddedCameraStreams = buildRuntimeCameraStreams(input);
  return {
    mode,
    id: `p08-task-${bundle.task.task_id}`,
    title: mode === "tag-review" ? "Tag 审核" : "数据标注",
    description: `固定 ${annotationDataLabel(bundle.task)} · ${input.names?.[bundle.task.task_id] ?? readableFallback("rollout", bundle.task.rollout_id)}`,
    readOnly: input.readOnly,
    clock: input.clock,
    cameraStreams: paddedCameraStreams,
    collectionItems: collectionItems(bundle, input.names),
    selectedCollectionItemId: bundle.task.task_id,
    onSelectCollectionItem: input.onSelectTask,
    findings: [],
    timelineTracks: tagTracks(mode, bundle, input.tags),
    ...(input.timelineSelection
      ? { timelineSelection: input.timelineSelection }
      : {}),
    actions: [],
    ...(bundle.manifestIssue
      ? {
          banner: {
            label: "局部加载失败",
            title: "数据清单相机暂不可用",
            description: `${bundle.manifestIssue.message}${bundle.manifestIssue.problemCode ? `（问题代码：${bundle.manifestIssue.problemCode}）` : ""}${bundle.manifestIssue.requestId ? `（请求 ${bundle.manifestIssue.requestId}）` : ""}${bundle.manifestIssue.retryable ? "；可重新加载任务重试。" : ""}`,
            tone: "warning" as const,
          },
        }
      : {}),
    ...(input.onTimeRangeSelect
      ? { onTimeRangeSelect: input.onTimeRangeSelect }
      : {}),
    ...(input.onTimeRangeCreate
      ? { onTimeRangeCreate: input.onTimeRangeCreate }
      : {}),
    ...(input.onResourceError
      ? { onResourceError: input.onResourceError }
      : {}),
  };
}

export function buildRuntimeCameraStreams(input: {
  readonly bundle: RuntimeAnnotationBundle;
  readonly scope: RuntimeAnnotationScope;
  readonly mode: AnnotationWorkbenchMode;
  readonly selectedCameraId?: string;
  readonly cameraLimit?: number;
  readonly cameraSlotCount?: number;
}): readonly StreamDescriptor[] {
  const { bundle } = input;
  const frequencyHz = normalizeStepRateHz(bundle.datasetVersion.frequency_hz);
  const allStreams = bundle.logical
    ? bundle.logical.streams.filter(
        (stream) => stream.modality === "rgb" || stream.modality === "depth",
      )
    : (bundle.manifest?.cameras ?? []).map((camera) =>
        streamForCamera(input.scope, bundle.task, camera, frequencyHz),
      );
  const cameras = input.selectedCameraId
    ? allStreams
        .filter((camera) => camera.id === input.selectedCameraId)
        .slice(0, 1)
    : input.cameraLimit
      ? allStreams.slice(0, input.cameraLimit)
      : allStreams;
  const cameraStreams = cameras;
  const slotCount = Math.max(cameraStreams.length, input.cameraSlotCount ?? 0);
  const paddedCameraStreams = [
    ...cameraStreams,
    ...Array.from({ length: slotCount - cameraStreams.length }, (_, index) =>
      placeholderCameraStream(
        bundle.task,
        cameraStreams.length + index,
        frequencyHz,
      ),
    ),
  ];
  return paddedCameraStreams;
}
