import type {
  AnnotationWorkbenchMode,
  RuntimeAnnotationBundle,
  RuntimeAnnotationScope,
  RuntimeAnnotationTag,
  RuntimeAnnotationTask,
} from "../../../../features/annotation/runtime/contracts";
import { buildRuntimeWorkbenchAdapter } from "../../../../features/annotation/runtime/workbench-adapter";
import type {
  DomainError,
  PlaybackClock,
  RobotSceneCoreProps,
  StreamDescriptor,
  ViewerTimelineSelection,
} from "../../../../features/viewer";
import type { AnnotationWorkspaceMode, PendingAction } from "./annotation-workbench-helpers";

export function buildDisplayNameReferences(
  tasks: readonly RuntimeAnnotationTask[],
): { kind: "annotation_task" | "dataset"; id: string }[] {
  const datasetIds = new Set<string>();
  const refs: { kind: "annotation_task" | "dataset"; id: string }[] = [];
  for (const task of tasks) {
    if (!task.display_label) {
      refs.push({ kind: "annotation_task", id: task.task_id });
    }
    if (!datasetIds.has(task.dataset_id)) {
      datasetIds.add(task.dataset_id);
      refs.push({ kind: "dataset", id: task.dataset_id });
    }
  }
  return refs;
}

export function buildAnnotatedWorkbenchAdapter(input: {
  readonly names: Parameters<typeof buildRuntimeWorkbenchAdapter>[0]["names"];
  readonly bundle: RuntimeAnnotationBundle;
  readonly scope: RuntimeAnnotationScope;
  readonly workspaceMode: AnnotationWorkspaceMode;
  readonly clock: PlaybackClock;
  readonly tags: readonly RuntimeAnnotationTag[];
  readonly canEdit: boolean;
  readonly pending: PendingAction;
  readonly hasOnSelectTask: boolean;
  readonly requestTask: (taskId: string) => void;
  readonly timelineSelection: ViewerTimelineSelection | undefined;
  readonly onTimeRangeSelect: (startNs: string, endNs: string) => void;
  readonly onTimeRangeCreate: (startNs: string, endNs: string) => void;
  readonly onResourceError: (error: DomainError) => void;
  readonly selectedTagId: string | null;
  readonly selectTag: (tag: RuntimeAnnotationTag | null) => void;
  readonly commitTagRange: (
    annotationId: string | null,
    startNs: string,
    endNs: string,
  ) => void;
  readonly deleteTag: (annotationId: string) => void;
  readonly cameraStreams: readonly StreamDescriptor[];
}) {
  const adapterMode: AnnotationWorkbenchMode =
    input.workspaceMode === "tag-review" ? "tag-review" : "annotation";
  const runtimeAdapter = buildRuntimeWorkbenchAdapter({
    names: input.names,
    bundle: input.bundle,
    scope: input.scope,
    mode: adapterMode,
    clock: input.clock,
    tags: input.tags,
    readOnly: input.workspaceMode !== "annotation" || !input.canEdit,
    ...(input.hasOnSelectTask && input.pending === null
      ? { onSelectTask: input.requestTask }
      : {}),
    ...(input.timelineSelection
      ? { timelineSelection: input.timelineSelection }
      : {}),
    ...(!input.canEdit || input.workspaceMode !== "annotation"
      ? {}
      : {
          onTimeRangeSelect: input.onTimeRangeSelect,
          onTimeRangeCreate: input.onTimeRangeCreate,
        }),
    onResourceError: input.onResourceError,
  });
  const editable =
    input.canEdit &&
    input.workspaceMode === "annotation" &&
    input.pending === null;
  const tagsBySegmentId = new Map(
    input.tags.map((tag) => [`tag-intervals-${tag.annotation_id}`, tag]),
  );
  return {
    ...runtimeAdapter,
    timelineDisabled: !editable,
    timelineTracks: editable
      ? runtimeAdapter.timelineTracks.map((track) => ({
          ...track,
          segments: track.segments.map((segment) => {
            const tag = tagsBySegmentId.get(segment.id);
            return tag
              ? {
                  ...segment,
                  editing: {
                    selected: tag.annotation_id === input.selectedTagId,
                    onSelect: () => input.selectTag(tag),
                    onChange: (startNs: string, endNs: string) =>
                      input.commitTagRange(tag.annotation_id, startNs, endNs),
                    onDelete: () => input.deleteTag(tag.annotation_id),
                  },
                }
              : segment;
          }),
        }))
      : runtimeAdapter.timelineTracks,
    cameraStreams: input.cameraStreams,
  };
}

export function buildVisualWorkbenchAdapter<
  T extends { readonly [key: string]: unknown },
>(input: {
  readonly adapter: T;
  readonly titleOverride: string | undefined;
  readonly robotScene: RobotSceneCoreProps | undefined;
  readonly robotSceneUnavailableReason: string | undefined;
  readonly jointName: string | undefined;
  readonly clock: PlaybackClock;
}) {
  return {
    ...input.adapter,
    ...(input.titleOverride ? { title: input.titleOverride } : {}),
    ...(input.robotScene
      ? { robotScene: { ...input.robotScene, clock: input.clock } }
      : {
          robotSceneUnavailableReason: input.jointName
            ? (input.robotSceneUnavailableReason ??
              `已发现关节角数据 ${input.jointName}，但当前采集机器人尚未解析到已发布 URDF 绑定。请管理员完成机器人模型绑定。`)
            : "当前固定数据没有可回放的关节状态流。",
        }),
  };
}
