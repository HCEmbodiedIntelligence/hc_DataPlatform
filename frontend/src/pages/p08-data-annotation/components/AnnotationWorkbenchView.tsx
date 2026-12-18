import type { AnnotationQueueSearch } from "../../../features/annotation/query-codec";
import { useResourceNames } from "../../../shared/lib/resource-labels";
import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import type {
  JSX,
  ReactNode,
} from "react";
import {
  Alert,
  Button,
  Modal,
  Select,
  Tooltip,
} from "antd";
import {
  AlertTriangle,
  Check,
  CircleAlert,
  Database,
  LoaderCircle,
  LockKeyhole,
  RotateCcw,
  ShieldCheck,
} from "lucide-react";
import {
  SynchronizedEpisodeWorkbench,
  CameraViewToolbar,
  formatCameraDisplayName,
  isDepthStream,
  selectCameraStreams,
  usePlaybackClock,
  WorkbenchCollectionPanel,
} from "../../../features/viewer";
import type {
  DomainError,
  RobotSceneCoreProps,
  StreamDescriptor,
  ViewerPanelRenderer,
  ViewerTimelineSelection,
} from "../../../features/viewer";
import type {
  ManualIssueSeverity,
  ManualIssueType,
} from "../../../entities/manual-issue";
import { DangerousActionDialog } from "../../../features/annotation";
import { EntityDrawer } from "../../../shared/ui/layout/EntityDrawer";
import {
  buildRuntimeCameraStreams,
  buildRuntimeWorkbenchAdapter,
  resolveReviewSubmission,
  stepToTimelineNs,
  timelineNsToStep,
} from "../../../features/annotation/runtime/runtime-annotation-adapter";
import type {
  AnnotationWorkbenchMode,
  RuntimeAnnotationBundle,
  RuntimeAnnotationScope,
  RuntimeAnnotationTag,
  RuntimeReviewDecision,
} from "../../../features/annotation/runtime/runtime-annotation-adapter";
import {
  buildTagSchemaIndex,
  evaluateAnnotationTags,
} from "../model/tag-validation";
import {
  removeIntervalTag,
  updateIntervalTag,
} from "../model/tag-editing";
import type { TagReviewCheckResult } from "../model/tag-validation";
import { buildRuntimeJointAngleStream } from "../../../features/annotation/runtime/joint-angle-stream";
import {
  AnnotationNavigator,
  defaultAnnotationNavigatorPreferences,
  type AnnotationNavigatorPreferences,
} from "./AnnotationNavigator";
import styles from "../workbench.module.css";
import "../p08.css";
import {
  buildReviewComment,
  bundleFrequencyHz,
  displayRevisionTime,
  errorMessage,
  idlePreSubmitCheck,
  intervalHierarchyRows,
  reviewDecisionLabels,
  type AnnotationWorkspaceMode,
  type DialogDecision,
  type PendingAction,
  type PreSubmitCheckState,
  type StepSelection,
} from "../model/annotation-workbench-helpers";
import {
  DataViewInspector,
  PreSubmitCheckPanel,
  ReviewInspector,
  RevisionHistoryInspector,
  TagEditorInspector,
} from "./AnnotationWorkbenchInspectors";
import {
  ActionDock,
  WorkspaceToolbar,
} from "./AnnotationWorkbenchChrome";
import { AnnotationReportIssueModal } from "./AnnotationReportIssueModal";

export type { AnnotationWorkspaceMode };

export interface AnnotationWorkbenchPermissions {
  readonly hasAnnotationDraft: boolean;
  readonly canCreate: boolean;
  readonly canEdit: boolean;
  readonly canSave: boolean;
  readonly canSubmit: boolean;
  readonly canReview: boolean;
  readonly canRevise: boolean;
  readonly canReopen?: boolean;
  readonly reopenUnavailableReason?: string;
  readonly readOnlyReason?: string;
  readonly createUnavailableReason?: string;
  readonly annotationUnavailableReason?: string;
  readonly reviewUnavailableReason?: string;
  readonly revisionUnavailableReason?: string;
}

export interface AnnotationWorkbenchViewProps {
  readonly queueContext?: AnnotationQueueSearch;
  readonly titleOverride?: string;
  readonly episodeOutcome?: "success" | "fail";
  readonly onEpisodeOutcomeChange?: (value: "success" | "fail") => void;
  readonly bundle: RuntimeAnnotationBundle;
  readonly scope: RuntimeAnnotationScope;
  readonly mode: AnnotationWorkbenchMode;
  readonly principalId?: string;
  readonly navigatorPreferences?: AnnotationNavigatorPreferences;
  readonly onNavigatorChange?: (next: AnnotationNavigatorPreferences) => void;
  readonly tags: readonly RuntimeAnnotationTag[];
  readonly dirty: boolean;
  readonly switchingTask?: boolean;
  readonly permissions: AnnotationWorkbenchPermissions;
  readonly recoveryAvailable?: boolean;
  readonly renderPanel?: ViewerPanelRenderer;
  readonly robotScene?: Omit<RobotSceneCoreProps, "clock">;
  readonly robotSceneUnavailableReason?: string;
  readonly jointAngleStream?: StreamDescriptor;
  readonly autoAnnotationPanel?: ReactNode;
  readonly revisionFilesPanel?: ReactNode;
  readonly externalError?: unknown;
  readonly canReportDataIssue?: boolean;
  readonly reportDataIssueUnavailableReason?: string;
  readonly onTagsChange: (tags: readonly RuntimeAnnotationTag[]) => void;
  readonly onCreateAnnotation?: () => Promise<void>;
  readonly onReopenAnnotation?: () => Promise<void>;
  readonly onRefresh?: () => Promise<void>;
  readonly onDiscardChanges?: () => void;
  readonly onSave: () => Promise<void>;
  readonly onPreSubmitCheck?: () => Promise<readonly TagReviewCheckResult[]>;
  readonly onSubmit: () => Promise<void>;
  readonly onRestoreRevision?: (targetRevision: number) => Promise<void>;
  readonly onReview: (
    decision: RuntimeReviewDecision,
    comment: string,
  ) => Promise<void>;
  readonly onRecover?: () => void;
  readonly onDiscardRecovery?: () => void;
  readonly onOpenRevisions?: () => void;
  readonly onSelectTask?: (taskId: string) => void;
  readonly onPrepareTask?: (taskId: string) => Promise<void>;
  readonly onSwitchMode?: (mode: AnnotationWorkbenchMode) => void;
  readonly onReportDataIssue?: (input: DataIssueReportInput) => Promise<void>;
}

export interface DataIssueReportInput {
  readonly streamRef: string;
  readonly relativeStartNs: string;
  readonly relativeEndNs: string;
  readonly issueType: ManualIssueType;
  readonly severity: ManualIssueSeverity;
  readonly note: string;
}


export function AnnotationWorkbenchView(
  props: AnnotationWorkbenchViewProps,
): JSX.Element {
  const [localNavigatorPreferences, setLocalNavigatorPreferences] = useState(
    defaultAnnotationNavigatorPreferences,
  );
  const navigatorPreferences =
    props.navigatorPreferences ?? localNavigatorPreferences;
  const [taskSwitchTarget, setTaskSwitchTarget] = useState<string | null>(null);
  const [selection, setSelection] = useState<StepSelection | null>(null);
  const [selectedTagId, setSelectedTagId] = useState<string | null>(null);
  const [deletedTag, setDeletedTag] = useState<{
    before: readonly RuntimeAnnotationTag[];
    after: readonly RuntimeAnnotationTag[];
  } | null>(null);
  const [cameraView, setCameraView] = useState("__all__");
  const [showDepth, setShowDepth] = useState(false);
  const [reviewComment, setReviewComment] = useState("");
  const [reviewIssueIds, setReviewIssueIds] = useState<ReadonlySet<string>>(
    () => new Set(),
  );
  const [pending, setPending] = useState<PendingAction>(null);
  const [preSubmitCheckState, setPreSubmitCheckState] =
    useState<PreSubmitCheckState>(idlePreSubmitCheck);
  const [localError, setLocalError] = useState<{ error: unknown; taskEtag: string } | null>(null);
  const [dialogDecision, setDialogDecision] = useState<DialogDecision>(null);
  const [dataInfoOpen, setDataInfoOpen] = useState(false);
  const [revisionFilesOpen, setRevisionFilesOpen] = useState(false);
  const [reportDialogOpen, setReportDialogOpen] = useState(false);
  const [reportPending, setReportPending] = useState(false);
  const [reportSuccess, setReportSuccess] = useState<string | null>(null);
  const dataInfoTriggerRef = useRef<HTMLButtonElement>(null);
  const revisionFilesTriggerRef = useRef<HTMLButtonElement>(null);
  const [workspaceMode, setWorkspaceMode] = useState<AnnotationWorkspaceMode>(
    () =>
      props.mode === "tag-review" && props.permissions.canReview
        ? "tag-review"
        : props.mode === "annotation" && (props.permissions.canEdit || props.permissions.canCreate)
          ? "annotation"
          : "view",
  );
  const [modeSwitchTarget, setModeSwitchTarget] =
    useState<AnnotationWorkspaceMode | null>(null);
  const synchronizedWorkspace =
    workspaceMode === "view" ||
    workspaceMode === "annotation" ||
    workspaceMode === "tag-review";
  const [restoreTargetRevision, setRestoreTargetRevision] = useState<
    number | null
  >(null);
  const [resourceErrors, setResourceErrors] = useState<readonly string[]>([]);
  const actionInFlightRef = useRef(false);
  const taskEpoch = useRef(0);
  const navigationSequence = useRef(0);
  const [loadingTaskId, setLoadingTaskId] = useState<string | null>(null);
  const [preparedTask, setPreparedTask] = useState<{ id: string; sequence: number } | null>(null);
  const [navigationError, setNavigationError] = useState<string | null>(null);
  const automaticEntryAttempt = useRef<string | null>(null);
  const previousCanEdit = useRef(props.permissions.canEdit);
  const previousCanReview = useRef(props.permissions.canReview);
  const previousRouteMode = useRef(props.mode);
  const currentTaskIdRef = useRef(props.bundle.task.task_id);
  const currentTaskEtagRef = useRef(props.bundle.task.etag);
  const previousTaskId = useRef(props.bundle.task.task_id);
  const currentTagsRef = useRef(props.tags);
  currentTaskIdRef.current = props.bundle.task.task_id;
  currentTaskEtagRef.current = props.bundle.task.etag;
  currentTagsRef.current = props.tags;
  useLayoutEffect(() => {
    if (previousTaskId.current === props.bundle.task.task_id) return;
    previousTaskId.current = props.bundle.task.task_id;
    taskEpoch.current += 1;
    navigationSequence.current += 1;
    setLoadingTaskId(null);
    setPreparedTask(null);
    setNavigationError(null);
    actionInFlightRef.current = false;
    // Reset task-specific edits without destroying the media/model workspace
    // or the user's navigation and camera preferences.
    setTaskSwitchTarget(null);
    setSelection(null);
    setSelectedTagId(null);
    setDeletedTag(null);
    setReviewComment("");
    setReviewIssueIds(new Set());
    setPending(null);
    setPreSubmitCheckState(idlePreSubmitCheck);
    setLocalError(null);
    setDialogDecision(null);
    setDataInfoOpen(false);
    setRevisionFilesOpen(false);
    setReportDialogOpen(false);
    setReportPending(false);
    setReportSuccess(null);
    setModeSwitchTarget(null);
    setRestoreTargetRevision(null);
    setResourceErrors([]);
    automaticEntryAttempt.current = null;
    setWorkspaceMode(props.mode === "tag-review" && props.permissions.canReview
      ? "tag-review" : props.mode === "annotation" && (props.permissions.canEdit || props.permissions.canCreate)
        ? "annotation" : "view");
  }, [props.bundle.task.task_id, props.mode, props.permissions.canReview, props.permissions.canEdit, props.permissions.canCreate]);
  const preSubmitCheck =
    preSubmitCheckState.status !== "idle" &&
    preSubmitCheckState.taskId === props.bundle.task.task_id &&
    preSubmitCheckState.tags === props.tags
      ? preSubmitCheckState
      : idlePreSubmitCheck;
  const visibleError = errorMessage(localError?.error ?? props.externalError);
  const requiresRefresh = Boolean(visibleError?.conflict || visibleError?.stateChanged);
  const writesBlocked = requiresRefresh && (!localError || localError.taskEtag === props.bundle.task.etag);
  const permissions = writesBlocked
    ? {
        ...props.permissions,
        canCreate: false,
        canEdit: false,
        canSave: false,
        canSubmit: false,
        canReview: false,
        canRevise: false,
        canReopen: false,
        reopenUnavailableReason: "任务状态已变化，请刷新任务后重试。",
        createUnavailableReason: "任务状态已变化，请刷新任务后再创建草稿。",
        readOnlyReason: "任务状态已变化，请刷新任务后继续。",
      }
    : props.permissions;
  useEffect(() => {
    if (props.switchingTask) return;
    const becameEditable = !previousCanEdit.current && props.permissions.canEdit;
    const becameReviewable = !previousCanReview.current && props.permissions.canReview;
    const changedRouteMode = previousRouteMode.current !== props.mode;
    previousRouteMode.current = props.mode;
    previousCanEdit.current = props.permissions.canEdit;
    previousCanReview.current = props.permissions.canReview;
    if (props.mode === "annotation" && props.permissions.canEdit && (becameEditable || changedRouteMode))
      setWorkspaceMode("annotation");
    else if (props.mode === "tag-review" && props.permissions.canReview && (becameReviewable || changedRouteMode))
      setWorkspaceMode("tag-review");
    else if (workspaceMode === "annotation" && !props.permissions.canEdit && !props.permissions.canCreate)
      setWorkspaceMode("view");
    else if (workspaceMode === "tag-review" && !props.permissions.canReview)
      setWorkspaceMode("view");
    else if (workspaceMode === "revisions" && !props.permissions.canRevise)
      setWorkspaceMode("view");
  }, [
    props.permissions.canEdit,
    props.permissions.canCreate,
    props.permissions.canReview,
    props.permissions.canRevise,
    props.mode,
    props.switchingTask,
    workspaceMode,
  ]);
  const stepCount = Math.max(1, props.bundle.task.base_step_count ?? 1);
  const frequencyHz = bundleFrequencyHz(props.bundle);
  const clock = usePlaybackClock(
    "0",
    stepToTimelineNs(stepCount, frequencyHz),
    props.bundle.task.task_id,
  );
  const reviewChecks = useMemo(
    () =>
      workspaceMode === "tag-review"
        ? evaluateAnnotationTags({
            task: props.bundle.task,
            schema: props.bundle.schema,
            tags: props.tags,
          })
        : [],
    [props.bundle.schema, props.bundle.task, props.tags, workspaceMode],
  );
  const reviewIssueRows = useMemo(() => {
    const index = buildTagSchemaIndex(props.bundle.schema);
    return intervalHierarchyRows(props.tags, index).filter((row) =>
      reviewIssueIds.has(row.tag.annotation_id),
    );
  }, [props.bundle.schema, props.tags, reviewIssueIds]);
  const restoreCandidates = useMemo(
    () =>
      props.bundle.history.revisions
        .filter(
          (revision) => revision.revision < props.bundle.task.current_revision,
        )
        .toSorted((left, right) => right.revision - left.revision),
    [props.bundle.history.revisions, props.bundle.task.current_revision],
  );
  const timelineSelection = useMemo<ViewerTimelineSelection | undefined>(
    () =>
      selection
        ? {
            startNs: stepToTimelineNs(selection.startStep, frequencyHz),
            endNs: stepToTimelineNs(selection.endStep, frequencyHz),
            label: `${selection.startStep}–${selection.endStep} 步`,
          }
        : undefined,
    [frequencyHz, selection],
  );
  const onTagsChange = useCallback(
    (tags: readonly RuntimeAnnotationTag[]) => {
      if (
        !permissions.canEdit ||
        workspaceMode !== "annotation" ||
        actionInFlightRef.current
      )
        return;
      setDeletedTag(null);
      props.onTagsChange(tags);
    },
    [permissions.canEdit, props.onTagsChange, workspaceMode],
  );
  const selectTag = useCallback(
    (tag: RuntimeAnnotationTag | null) => {
      if (
        !permissions.canEdit ||
        workspaceMode !== "annotation" ||
        actionInFlightRef.current
      )
        return;
      clock.pause();
      setSelectedTagId(tag?.annotation_id ?? null);
      setSelection(
        tag ? { startStep: tag.start_step, endStep: tag.end_step } : null,
      );
      if (tag) clock.seek(stepToTimelineNs(tag.start_step, frequencyHz));
    },
    [clock, frequencyHz, permissions.canEdit, workspaceMode],
  );
  const deleteTag = useCallback(
    (annotationId: string) => {
      if (
        !permissions.canEdit ||
        workspaceMode !== "annotation" ||
        actionInFlightRef.current
      )
        return;
      const before = currentTagsRef.current;
      if (!before.some((tag) => tag.annotation_id === annotationId)) return;
      const after = removeIntervalTag(before, annotationId);
      onTagsChange(after);
      setDeletedTag({ before, after });
      selectTag(null);
    },
    [onTagsChange, permissions.canEdit, selectTag, workspaceMode],
  );
  const commitTagRange = useCallback(
    (annotationId: string | null, startNs: string, endNs: string) => {
      if (
        !permissions.canEdit ||
        workspaceMode !== "annotation" ||
        actionInFlightRef.current
      )
        return;
      const startStep = Math.max(
        0,
        Math.min(
          stepCount - 1,
          timelineNsToStep((BigInt(startNs) + 1n).toString(), frequencyHz),
        ),
      );
      const endStep = Math.max(
        startStep + 1,
        Math.min(
          stepCount,
          timelineNsToStep((BigInt(endNs) + 1n).toString(), frequencyHz),
        ),
      );
      setSelection({ startStep, endStep });
      const tag = currentTagsRef.current.find(
        (candidate) => candidate.annotation_id === annotationId,
      );
      if (tag && (tag.start_step !== startStep || tag.end_step !== endStep)) {
        onTagsChange(
          updateIntervalTag(currentTagsRef.current, tag.annotation_id, {
            start_step: startStep,
            end_step: endStep,
          }),
        );
      }
    },
    [frequencyHz, onTagsChange, permissions.canEdit, stepCount, workspaceMode],
  );
  const onTimeRangeSelect = useCallback(
    (startNs: string, endNs: string) => {
      commitTagRange(selectedTagId, startNs, endNs);
    },
    [commitTagRange, selectedTagId],
  );
  const onTimeRangeCreate = useCallback(
    (startNs: string, endNs: string) => {
      if (
        !permissions.canEdit ||
        workspaceMode !== "annotation" ||
        actionInFlightRef.current
      )
        return;
      setSelectedTagId(null);
      commitTagRange(null, startNs, endNs);
    },
    [commitTagRange, permissions.canEdit, workspaceMode],
  );
  const onResourceError = useCallback((error: DomainError) => {
    const message = `${error.message}${error.requestId ? `（${error.requestId}）` : ""}`;
    setResourceErrors((current) =>
      current.includes(message) ? current : [...current, message],
    );
  }, []);
  const allCameraStreams = useMemo(() => {
    const adapterMode: AnnotationWorkbenchMode =
      workspaceMode === "tag-review" ? "tag-review" : "annotation";
    return buildRuntimeCameraStreams({
      bundle: props.bundle,
      scope: props.scope,
      mode: adapterMode,
    });
  }, [props.bundle, props.scope, workspaceMode]);
  const hasDepthCameras = useMemo(
    () => allCameraStreams.some(isDepthStream),
    [allCameraStreams],
  );
  const cameraStreams = useMemo(
    () => selectCameraStreams(allCameraStreams, cameraView, clock, { showDepth }),
    [allCameraStreams, cameraView, clock, showDepth],
  );
  const displayNameReferences = useMemo(() => {
    const datasetIds = new Set<string>();
    const refs: { kind: "annotation_task" | "dataset"; id: string }[] = [];
    for (const task of props.bundle.tasks) {
      if (!task.display_label) {
        refs.push({ kind: "annotation_task", id: task.task_id });
      }
      if (!datasetIds.has(task.dataset_id)) {
        datasetIds.add(task.dataset_id);
        refs.push({ kind: "dataset", id: task.dataset_id });
      }
    }
    return refs;
  }, [props.bundle.tasks]);
  const displayNames = useResourceNames(displayNameReferences, props.scope);
  const prefetchTask = useCallback((taskId: string) => {
    if (taskId === props.bundle.task.task_id) return;
    void props.onPrepareTask?.(taskId).catch(() => undefined);
  }, [props.onPrepareTask, props.bundle.task.task_id]);
  // Prepare the destination before changing routes. Playback, navigation and
  // edits on the current task stay usable while the next task is loading.
  const prepareSelection = useCallback((taskId: string) => {
    const sequence = ++navigationSequence.current;
    setPreparedTask(null);
    setNavigationError(null);
    if (!props.onPrepareTask) {
      props.onSelectTask?.(taskId);
      return;
    }
    setLoadingTaskId(taskId);
    void props.onPrepareTask(taskId).then(() => {
      if (sequence === navigationSequence.current)
        setPreparedTask({ id: taskId, sequence });
    }).catch(() => {
      if (sequence !== navigationSequence.current) return;
      setLoadingTaskId(null);
      setNavigationError("下一条数据加载失败，当前内容已保留。请点击条目重试。");
    });
  }, [props.onPrepareTask, props.onSelectTask]);
  useEffect(() => {
    if (!preparedTask || preparedTask.sequence !== navigationSequence.current ||
        pending !== null || reportPending || actionInFlightRef.current) return;
    setPreparedTask(null);
    setLoadingTaskId(null);
    if (props.dirty) setTaskSwitchTarget(preparedTask.id);
    else props.onSelectTask?.(preparedTask.id);
  }, [preparedTask, pending, reportPending, props.dirty, props.onSelectTask]);
  const requestTask = useCallback(
    (taskId: string) => {
      if (pending !== null) return;
      if (taskId === props.bundle.task.task_id) {
        navigationSequence.current += 1;
        setPreparedTask(null);
        setLoadingTaskId(null);
        setNavigationError(null);
        if (props.bundle.task.status === "SUBMITTED") props.onSwitchMode?.("tag-review");
        return;
      }
      if (props.dirty) {
        prefetchTask(taskId);
        setTaskSwitchTarget(taskId);
        return;
      }
      prepareSelection(taskId);
    },
    [props.bundle.task.task_id, props.bundle.task.status, props.dirty, props.onSwitchMode, pending, prefetchTask, prepareSelection],
  );
  const adapter = useMemo(() => {
    const adapterMode: AnnotationWorkbenchMode =
      workspaceMode === "tag-review" ? "tag-review" : "annotation";
    const runtimeAdapter = buildRuntimeWorkbenchAdapter({
      names: displayNames.data,
      bundle: props.bundle,
      scope: props.scope,
      mode: adapterMode,
      clock,
      tags: props.tags,

      readOnly: workspaceMode !== "annotation" || !permissions.canEdit,
      ...(props.onSelectTask && pending === null
        ? { onSelectTask: requestTask }
        : {}),
      ...(timelineSelection ? { timelineSelection } : {}),
      ...(!permissions.canEdit || workspaceMode !== "annotation"
        ? {}
        : { onTimeRangeSelect, onTimeRangeCreate }),
      onResourceError,
    });
    const editable =
      permissions.canEdit && workspaceMode === "annotation" && pending === null;
    const tagsBySegmentId = new Map(
      props.tags.map((tag) => [`tag-intervals-${tag.annotation_id}`, tag]),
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
                      selected: tag.annotation_id === selectedTagId,
                      onSelect: () => selectTag(tag),
                      onChange: (startNs: string, endNs: string) =>
                        commitTagRange(tag.annotation_id, startNs, endNs),
                      onDelete: () => deleteTag(tag.annotation_id),
                    },
                  }
                : segment;
            }),
          }))
        : runtimeAdapter.timelineTracks,
      cameraStreams,
    };
  }, [
    displayNames.data,
    cameraStreams,
    clock,
    onResourceError,
    onTimeRangeSelect,
    onTimeRangeCreate,
    permissions.canEdit,
    pending,
    props.bundle,
    props.onSelectTask,
    requestTask,
    props.scope,
    props.tags,
    workspaceMode,
    timelineSelection,
    selectedTagId,
    selectTag,
    commitTagRange,
    deleteTag,
  ]);
  const jointAngleStream = useMemo<StreamDescriptor | null>(
    () =>
      props.jointAngleStream ??
      buildRuntimeJointAngleStream({
        bundle: props.bundle,
        scope: props.scope,
      }),
    [props.bundle, props.jointAngleStream, props.scope],
  );
  const jointName = jointAngleStream?.displayName;
  const visualAdapter = useMemo(
    () => ({
      ...adapter,
      ...(props.titleOverride ? { title: props.titleOverride } : {}),
      ...(props.robotScene
        ? { robotScene: { ...props.robotScene, clock } }
        : {
            robotSceneUnavailableReason: jointName
              ? (props.robotSceneUnavailableReason ??
                `已发现关节角数据 ${jointName}，但当前采集机器人尚未解析到已发布 URDF 绑定。请管理员完成机器人模型绑定。`)
              : "当前固定数据没有可回放的关节状态流。",
          }),
    }),
    [
      adapter,
      clock,
      jointName,
      props.robotScene,
      props.robotSceneUnavailableReason,
      props.titleOverride,
    ],
  );
  const invoke = useCallback(async (
    action: PendingAction,
    task: () => Promise<void>,
  ): Promise<boolean> => {
    if (!action || pending || actionInFlightRef.current) return false;
    const epoch = taskEpoch.current;
    actionInFlightRef.current = true;
    const taskEtag = currentTaskEtagRef.current;
    setPending(action);
    if (action !== "refresh") setLocalError(null);
    try {
      await task();
      if (epoch !== taskEpoch.current) return false;
      if (action === "refresh") setLocalError(null);
      return true;
    } catch (error) {
      if (epoch !== taskEpoch.current) return false;
      setLocalError(previous => action === "refresh" && previous ? previous : { error, taskEtag });
      return false;
    } finally {
      if (epoch === taskEpoch.current) {
        setPending(null);
        actionInFlightRef.current = false;
      }
    }
  }, [pending]);
  const runPreSubmitCheck = async (bypassDirtyCheck = false) => {
    if (
      actionInFlightRef.current ||
      pending !== null ||
      dialogDecision !== null ||
      !permissions.canSubmit ||
      (!bypassDirtyCheck && props.dirty)
    )
      return;
    const taskId = props.bundle.task.task_id;
    const epoch = taskEpoch.current;
    const tags = props.tags;
    actionInFlightRef.current = true;
    setPending("precheck");
    setLocalError(null);
    setPreSubmitCheckState({ status: "checking", taskId, tags });
    try {
      const checks = props.onPreSubmitCheck
        ? await props.onPreSubmitCheck()
        : await Promise.resolve().then(() =>
            evaluateAnnotationTags({
              task: props.bundle.task,
              schema: props.bundle.schema,
              tags,
            }),
          );
      if (
        epoch !== taskEpoch.current || currentTaskIdRef.current !== taskId ||
        currentTagsRef.current !== tags
      )
        return;
      if (checks.some((check) => check.status === "FAIL")) {
        setPreSubmitCheckState({ status: "failed", taskId, tags, checks });
      } else {
        setPreSubmitCheckState({ status: "passed", taskId, tags, checks });
        setDialogDecision("SUBMIT");
      }
    } catch {
      if (
        epoch === taskEpoch.current && currentTaskIdRef.current === taskId &&
        currentTagsRef.current === tags
      )
        setPreSubmitCheckState({ status: "error", taskId, tags });
    } finally {
      if (epoch === taskEpoch.current) {
        setPending(null);
        actionInFlightRef.current = false;
      }
    }
  };
  const confirmDecision = () => {
    const decision = dialogDecision;
    setDialogDecision(null);
    if (decision === "SUBMIT") {
      if (permissions.canSubmit && preSubmitCheck.status === "passed") {
        setPreSubmitCheckState(idlePreSubmitCheck);
        void invoke("submit", props.onSubmit);
      }
    } else if (decision === "RESTORE") {
      if (
        permissions.canRevise &&
        restoreTargetRevision !== null &&
        props.onRestoreRevision
      )
        void invoke(
          "restore",
          () =>
            props.onRestoreRevision?.(restoreTargetRevision) ??
            Promise.resolve(),
        );
    } else if (
      (decision === "APPROVE" ||
        decision === "NEEDS_REVISION" ||
        decision === "REJECT") &&
      permissions.canReview
    )
      void invoke(decision, () =>
        props.onReview(
          decision,
          buildReviewComment(reviewIssueRows, reviewComment),
        ),
      );
  };
  const activateWorkspaceMode = useCallback((nextMode: AnnotationWorkspaceMode) => {
    setSelectedTagId(null);
    setSelection(null);
    setWorkspaceMode(nextMode);
    if (nextMode === "tag-review" && props.mode !== "tag-review")
      props.onSwitchMode?.("tag-review");
    else if (nextMode === "annotation" && props.mode !== "annotation")
      props.onSwitchMode?.("annotation");
  }, [props.mode, props.onSwitchMode]);
  const requestWorkspaceMode = (nextMode: AnnotationWorkspaceMode) => {
    if (nextMode === workspaceMode) return;
    if (workspaceMode === "annotation" && props.dirty) {
      setModeSwitchTarget(nextMode);
      return;
    }
    activateWorkspaceMode(nextMode);
  };
  const createAnnotation = useCallback(() => {
    if (!permissions.canCreate || !props.onCreateAnnotation) return;
    void (async () => {
      const created = await invoke("create", props.onCreateAnnotation!);
      if (created) activateWorkspaceMode("annotation");
    })();
  }, [permissions.canCreate, props.onCreateAnnotation, invoke, activateWorkspaceMode]);
  useEffect(() => {
    if (
      props.mode !== "annotation" ||
      !permissions.canCreate ||
      !props.onCreateAnnotation ||
      automaticEntryAttempt.current === props.bundle.task.task_id
    ) return;
    automaticEntryAttempt.current = props.bundle.task.task_id;
    createAnnotation();
  }, [props.mode, permissions.canCreate, props.onCreateAnnotation, props.bundle.task.task_id, createAnnotation]);
  const { dirty: isDirty, onSave: saveDraft } = props;
  useEffect(() => {
    if (workspaceMode !== "annotation" || !permissions.canSave) return;
    const handleSaveShortcut = (event: KeyboardEvent) => {
      if (
        event.defaultPrevented ||
        event.isComposing ||
        event.repeat ||
        event.altKey ||
        !(event.ctrlKey || event.metaKey) ||
        event.key.toLowerCase() !== "s"
      )
        return;
      const target = event.target instanceof Element ? event.target : null;
      if (target?.closest('[role="dialog"]')) return;
      event.preventDefault();
      if (!isDirty || actionInFlightRef.current || pending !== null) return;
      setPreSubmitCheckState(idlePreSubmitCheck);
      void invoke("save", saveDraft);
    };
    window.addEventListener("keydown", handleSaveShortcut);
    return () => window.removeEventListener("keydown", handleSaveShortcut);
  }, [workspaceMode, permissions.canSave, isDirty, pending, invoke, saveDraft]);
  const reopenAnnotation = () => {
    if (!permissions.canReopen || !props.onReopenAnnotation) return;
    void (async () => {
      const reopened = await invoke("reopen", props.onReopenAnnotation!);
      if (reopened) activateWorkspaceMode("annotation");
    })();
  };
  const discardAndSwitch = () => {
    const target = modeSwitchTarget;
    if (!target) return;
    props.onDiscardChanges?.();
    setPreSubmitCheckState(idlePreSubmitCheck);
    setModeSwitchTarget(null);
    activateWorkspaceMode(target);
  };
  const saveAndSwitch = () => {
    const target = modeSwitchTarget;
    if (!target || !permissions.canSave) return;
    void (async () => {
      const saved = await invoke("save", props.onSave);
      if (!saved) return;
      setModeSwitchTarget(null);
      activateWorkspaceMode(target);
    })();
  };
  const cameras = props.bundle.logical
    ? props.bundle.logical.streams
        .filter(
          (stream) => stream.modality === "rgb" || stream.modality === "depth",
        )
        .map((stream) => ({
          camera_id: stream.id,
          topic: stream.canonicalPath,
          displayName: stream.displayName,
        }))
    : (props.bundle.manifest?.cameras ?? []).map((camera) => ({
        ...camera,
        displayName: camera.camera_id,
      }));
  const reportSelection = (() => {
    if (selection) return selection;
    const selectedTags = props.tags.filter((tag) =>
      reviewIssueIds.has(tag.annotation_id),
    );
    if (!selectedTags.length) return null;
    return {
      startStep: Math.min(...selectedTags.map((tag) => tag.start_step)),
      endStep: Math.max(...selectedTags.map((tag) => tag.end_step)),
    };
  })();
  const logical = props.bundle.logical;
  const reportStreamRef = logical
    ? logical.view.snapshot.streams.find((stream) => stream.temporal && stream.start_ns != null &&
        stream.end_ns != null && stream.sample_count >= (reportSelection?.endStep ?? 1))?.stream_id
    : (cameras.find((camera) => camera.camera_id === cameraView)?.topic ??
       cameras[0]?.topic ?? props.bundle.manifest?.topics[0]?.name);
  const openReportDialog = () => {
    setReportSuccess(null);
    setReportDialogOpen(true);
  };
  const closeReportDialog = useCallback(() => setReportDialogOpen(false), []);
  const latestNeedsRevisionReview = props.bundle.history.reviews.findLast(
    (review) => review.decision === "NEEDS_REVISION",
  );
  const mediaHeader = (): ReactNode => (
    <CameraViewToolbar
      view={cameraView}
      cameras={allCameraStreams.map((stream) => ({
        id: stream.id,
        label: formatCameraDisplayName(stream),
      }))}
      visibleStreams={cameraStreams}
      onViewChange={setCameraView}
      hasDepthCameras={hasDepthCameras}
      showDepth={showDepth}
      onShowDepthChange={setShowDepth}
    >
      {props.onReportDataIssue ? (
        <Tooltip
          title={
            !props.canReportDataIssue
              ? (props.reportDataIssueUnavailableReason ??
                "当前账号没有报告数据问题的权限。")
              : !reportSelection
                ? "先在时间轴拖选异常片段；审核时也可以先勾选有问题的 Tag 区间。"
                : "将当前异常片段登记到统一问题数据中心。"
          }
          trigger={["hover", "focus"]}
        >
          <span className={styles.reportIssueTooltipTarget}>
            <button
              className={styles.reportIssueTrigger}
              disabled={!props.canReportDataIssue || !reportSelection}
              type="button"
              onClick={openReportDialog}
            >
              <CircleAlert aria-hidden="true" size={13} />
              报告数据问题
            </button>
          </span>
        </Tooltip>
      ) : null}
      <div className={styles.episodeOutcome} role="group" aria-label="Episode 结果">
        <span>Episode 结果</span>
        <Select
          aria-label="Episode 结果"
          showSearch={false}
          size="small"
          value={props.episodeOutcome ?? "success"}
          disabled={workspaceMode !== "annotation" || !permissions.canEdit || pending !== null || props.switchingTask || !props.onEpisodeOutcomeChange}
          options={[
            { value: "success", label: "成功" },
            { value: "fail", label: "失败" },
          ]}
          onChange={props.onEpisodeOutcomeChange}
        />
      </div>
    </CameraViewToolbar>
  );

  const content = (
    <div className={styles.page} data-p08-mode={props.mode}>
      {props.recoveryAvailable ? (
        <section className={styles.recoveryBanner} role="status">
          <RotateCcw aria-hidden="true" size={15} />
          <span>
            <strong>发现本会话未保存的标注草稿</strong>
            恢复前不会覆盖服务器草稿。
          </span>
          <button type="button" onClick={props.onRecover}>
            恢复
          </button>
          <button type="button" onClick={props.onDiscardRecovery}>
            忽略
          </button>
        </section>
      ) : null}
      {visibleError ? (
        <section
          className={styles.operationError}
          data-conflict={requiresRefresh || undefined}
          role="alert"
        >
          <AlertTriangle aria-hidden="true" size={16} />
          <span>
            <strong>
              {visibleError.stateChanged
                ? "任务状态已变化"
                : visibleError.conflict
                ? writesBlocked ? "并发版本冲突，写操作已暂停" : "任务版本已更新"
                : "操作未完成"}
            </strong>
            {visibleError.message}
            {visibleError.requestId
              ? `（请求 ID：${visibleError.requestId}）`
              : ""}
          </span>
          {requiresRefresh && props.onRefresh ? (
            <button type="button" disabled={pending !== null}
              onClick={() => void invoke("refresh", props.onRefresh!)}>
              刷新任务状态
            </button>
          ) : null}
        </section>
      ) : null}
      {reportSuccess ? (
        <section className={styles.reportSuccessNotice} role="status">
          <Check aria-hidden="true" size={15} />
          <span>{reportSuccess}</span>
        </section>
      ) : null}
      {props.bundle.task.status === "NEEDS_REVISION" &&
      latestNeedsRevisionReview ? (
        <section className={styles.reviewFeedbackNotice} role="status">
          <CircleAlert aria-hidden="true" size={16} />
          <span>
            <strong>审核待修改</strong>
            <small>
              审核人 {latestNeedsRevisionReview.reviewer_id} ·
              {displayRevisionTime(latestNeedsRevisionReview.created_at)}
            </small>
            <span>
              {latestNeedsRevisionReview.comment ||
                "请修改标注后重新提交审核。"}
            </span>
          </span>
        </section>
      ) : null}
      {resourceErrors.length ? (
        <section className={styles.resourceNotice} role="status">
          <AlertTriangle aria-hidden="true" size={14} />
          <span>部分预览加载失败：{resourceErrors.join("；")}</span>
        </section>
      ) : null}
      <SynchronizedEpisodeWorkbench
        onKeyDown={(event) => {
          if (
            event.defaultPrevented ||
            event.nativeEvent.isComposing ||
            event.repeat ||
            event.ctrlKey ||
            event.metaKey ||
            event.altKey ||
            !selectedTagId
          )
            return;
          const target = event.target as HTMLElement;
          if (
            !event.currentTarget.contains(target) ||
            target.closest(
              'input, textarea, select, [contenteditable]:not([contenteditable="false"]), [role="textbox"], [role="dialog"]',
            )
          )
            return;
          if (event.key === "Delete") {
            event.preventDefault();
            deleteTag(selectedTagId);
          } else if (event.key === "Escape") selectTag(null);
        }}
        data-workspace-mode={workspaceMode}
        synchronized={synchronizedWorkspace}
        adapter={visualAdapter}
        jointAngleStream={jointAngleStream}
        numericStreams={props.bundle.logical?.streams}
        jointAngleUnavailableReason={
          jointName
            ? `已发现 ${jointName}，但当前固定数据窗口还没有可显示的关节角向量。`
            : "当前固定数据没有可显示的关节状态流。"
        }
        jointAngleFooter={
          workspaceMode === "annotation" &&
          preSubmitCheck.status !== "idle" &&
          preSubmitCheck.status !== "passed" ? (
            <PreSubmitCheckPanel state={preSubmitCheck} />
          ) : null
        }
        slots={{
          mediaHeader,
          ...(synchronizedWorkspace
            ? {
                timelineTools: () =>
                  workspaceMode === "annotation" ? (
                    <div className={styles.timelineTagTools}>
                      <TagEditorInspector
                        key={`${props.bundle.task.task_id}:${selectedTagId ?? "new"}`}
                        bundle={props.bundle}
                        disabled={!permissions.canEdit || pending !== null}
                        selection={selection}
                        tags={props.tags}
                        onChange={onTagsChange}
                        editingId={selectedTagId}
                        onSelectTag={selectTag}
                        onDeleteTag={deleteTag}
                      />
                      {deletedTag &&
                      props.tags.length === deletedTag.after.length &&
                      props.tags.every(
                        (tag, index) => tag === deletedTag.after[index],
                      ) ? (
                        <div className={styles.tagUndoNotice} role="status">
                          <span>Tag 已删除，子 Tag 已保留。</span>
                          <button
                            type="button"
                            disabled={!permissions.canEdit || pending !== null}
                            onClick={() => onTagsChange(deletedTag.before)}
                          >
                            撤销删除
                          </button>
                        </div>
                      ) : null}
                    </div>
                  ) : workspaceMode === "tag-review" ? (
                    <div className={styles.reviewTools}>
                      <ReviewInspector
                        bundle={props.bundle}
                        clock={clock}
                        comment={reviewComment}
                        selectedIssueIds={reviewIssueIds}
                        tags={props.tags}
                        onCommentChange={setReviewComment}
                        onToggleIssue={(annotationId) =>
                          setReviewIssueIds((current) => {
                            const next = new Set(current);
                            if (next.has(annotationId))
                              next.delete(annotationId);
                            else next.add(annotationId);
                            return next;
                          })
                        }
                      />
                    </div>
                  ) : (
                    <div className={styles.readOnlyTimelineStatus}>
                      <LockKeyhole aria-hidden="true" size={13} />
                      <span>只读查看 · {props.tags.length} 个 Tag</span>
                      {permissions.readOnlyReason ? (
                        <span>{permissions.readOnlyReason}</span>
                      ) : null}
                    </div>
                  ),
              }
            : {}),
          workspaceToolbar: () => (
            <WorkspaceToolbar
              preparationFailed={localError !== null}
              dirty={props.dirty}
              mode={workspaceMode}
              navigationPermissions={props.permissions}
              pending={pending}
              permissions={permissions}
              requestedRouteMode={props.mode}
              restoreCandidates={restoreCandidates}
              restoreTargetRevision={restoreTargetRevision}
              reviewBlocked={reviewChecks.some(
                (check) => check.status === "FAIL",
              )}
              reviewIssueCount={reviewIssueIds.size}
              taskStatus={props.bundle.task.status}
              onCreate={createAnnotation}
              onReopen={reopenAnnotation}
              onOpenRestore={(revision) => {
                setRestoreTargetRevision(revision);
                setDialogDecision("RESTORE");
              }}
              onOpenReview={setDialogDecision}
              onSave={() => {
                if (!permissions.canSave || !props.dirty) return;
                setPreSubmitCheckState(idlePreSubmitCheck);
                void invoke("save", props.onSave);
              }}
              onSaveAndSubmit={() => {
                if (!permissions.canSave || !permissions.canSubmit || !props.dirty)
                  return;
                setPreSubmitCheckState(idlePreSubmitCheck);
                void (async () => {
                  const saved = await invoke("save", props.onSave);
                  if (saved) await runPreSubmitCheck(true);
                })();
              }}
              onOpenSubmit={() => void runPreSubmitCheck()}
              onRequestMode={requestWorkspaceMode}
              onRestoreTargetChange={setRestoreTargetRevision}
              utilityActions={
                <>
                  <button
                    aria-expanded={dataInfoOpen}
                    aria-haspopup="dialog"
                    aria-label="数据信息"
                    className={styles.dataInfoTrigger}
                    ref={dataInfoTriggerRef}
                    type="button"
                    onClick={() => setDataInfoOpen((open) => !open)}
                  >
                    <Database aria-hidden="true" size={13} />
                    查看数据信息
                  </button>
                  {props.revisionFilesPanel ? (
                    <button
                      type="button"
                      ref={revisionFilesTriggerRef}
                      className={styles.dataInfoTrigger}
                      aria-expanded={revisionFilesOpen}
                      aria-haspopup="dialog"
                      onClick={() => setRevisionFilesOpen(true)}
                    >
                      标注文件与派生
                    </button>
                  ) : null}
                </>
              }
            />
          ),
          ...(workspaceMode === "revisions"
            ? {
                inspector: () => (
                  <RevisionHistoryInspector
                    bundle={props.bundle}
                    disabled={pending !== null || !permissions.canRevise}
                    selectedRevision={restoreTargetRevision}
                    onSelectRevision={setRestoreTargetRevision}
                  />
                ),
              }
            : {}),
          ...(!synchronizedWorkspace
            ? {
                actionDock: () => (
                  <ActionDock
                    bundle={props.bundle}
                    dirty={props.dirty}
                    surface={workspaceMode}
                    permissions={permissions}
                    preSubmitCheck={preSubmitCheck}
                    tags={props.tags}
                    onOpenRevisionLedger={props.onOpenRevisions}
                  />
                ),
              }
            : {}),
          ...(props.renderPanel ? { renderPanel: props.renderPanel } : {}),
        }}
      />
      <EntityDrawer
        open={revisionFilesOpen}
        returnFocusRef={revisionFilesTriggerRef}
        title="标注文件与 Episode 派生"
        width={400}
        onClose={() => setRevisionFilesOpen(false)}
      >
        {revisionFilesOpen ? props.revisionFilesPanel : null}
      </EntityDrawer>
      <Modal
        title="当前数据有未保存的标注"
        open={taskSwitchTarget !== null}
        closable={pending !== "save"}
        keyboard={pending !== "save"}
        mask={{ closable: false }}
        onCancel={() => {
          if (pending !== "save") setTaskSwitchTarget(null);
        }}
        footer={
          <>
            <Button
              danger
              disabled={pending !== null || !props.onDiscardChanges}
              onClick={() => {
                if (!taskSwitchTarget) return;
                props.onDiscardChanges?.();
                prepareSelection(taskSwitchTarget);
                setTaskSwitchTarget(null);
              }}
            >
              放弃修改并切换
            </Button>
            <Button
              disabled={pending !== null}
              onClick={() => setTaskSwitchTarget(null)}
            >
              继续标注
            </Button>
            <Button
              type="primary"
              loading={pending === "save"}
              disabled={pending !== null || !permissions.canSave}
              onClick={() => {
                const target = taskSwitchTarget;
                if (!target || !permissions.canSave) return;
                void (async () => {
                  if (await invoke("save", props.onSave)) {
                    setTaskSwitchTarget(null);
                    prepareSelection(target);
                  }
                })();
              }}
            >
              保存后切换
            </Button>
          </>
        }
      >
        <p>
          切换到下一条前，请保存当前标注
          修改或选择放弃。继续标注会保留当前内容。
        </p>
        {visibleError && (
          <Alert type="error" showIcon title={visibleError.message} />
        )}
      </Modal>
      <EntityDrawer
        open={dataInfoOpen}
        returnFocusRef={dataInfoTriggerRef}
        title={
          <span className={styles.dataInfoDrawerTitle}>
            <Database aria-hidden="true" size={16} />
            <span>
              <strong>数据信息</strong>
              <small>采集条目与当前数据身份</small>
            </span>
          </span>
        }
        width={400}
        onClose={() => setDataInfoOpen(false)}
      >
        {workspaceMode === "view" ? (
          <div className={styles.dataViewSummary}>
            <DataViewInspector bundle={props.bundle} tags={props.tags} />
          </div>
        ) : null}
        <div
          className={styles.dataInfoDrawer}
          id={`${adapter.id}-data-information`}
        >
          <WorkbenchCollectionPanel adapter={adapter} />
        </div>
      </EntityDrawer>
      <AnnotationReportIssueModal
        open={reportDialogOpen}
        taskId={props.bundle.task.task_id}
        frequencyHz={frequencyHz}
        logical={logical}
        selection={reportSelection}
        streamRef={reportStreamRef}
        canReportDataIssue={props.canReportDataIssue}
        onReportDataIssue={props.onReportDataIssue}
        onPendingChange={setReportPending}
        onClose={closeReportDialog}
        onSuccess={setReportSuccess}
      />
      <Modal
        centered
        closable={pending !== "save"}
        footer={
          <div className={styles.modeSwitchActions}>
            <button
              type="button"
              disabled={pending === "save"}
              onClick={() => setModeSwitchTarget(null)}
            >
              继续编辑
            </button>
            <button
              className={styles.discardSwitchAction}
              type="button"
              disabled={pending === "save"}
              onClick={discardAndSwitch}
            >
              放弃修改
            </button>
            <button
              aria-busy={pending === "save" || undefined}
              className={styles.saveSwitchAction}
              type="button"
              disabled={pending === "save" || !permissions.canSave}
              onClick={saveAndSwitch}
            >
              {pending === "save" ? (
                <LoaderCircle
                  aria-hidden="true"
                  className={styles.loadingIcon}
                  size={15}
                />
              ) : null}
              保存后切换
            </button>
          </div>
        }
        keyboard={pending !== "save"}
        mask={{ closable: false }}
        open={modeSwitchTarget !== null}
        title="有未保存的修改"
        onCancel={() => {
          if (pending !== "save") setModeSwitchTarget(null);
        }}
      >
        <p>
          离开标注模式前请选择如何处理当前修改。取消后会保留当前模式和全部草稿内容。
        </p>
      </Modal>
      <DangerousActionDialog
        confirmLabel={
          dialogDecision === "SUBMIT"
            ? "确认提交审核"
            : dialogDecision === "RESTORE"
              ? `确认回退为 r${restoreTargetRevision ?? "?"}`
              : dialogDecision
                ? `确认${reviewDecisionLabels[dialogDecision]}`
                : "确认"
        }
        impact={
          dialogDecision === "SUBMIT"
            ? [
                "当前已保存修订将生成固定提交版本",
                "提交后进入审核流程，可能无法继续编辑",
              ]
            : dialogDecision === "RESTORE"
              ? [
                  `当前多级 Tag 与区间将按历史 r${restoreTargetRevision ?? "?"} 生成新的不可变数据修订`,
                  "原修订、提交版本与审核记录继续保留；不会覆盖历史数据",
                ]
              : dialogDecision === "APPROVE"
                ? [
                    "创建不可变审核通过记录",
                    "固定该 Revision、提交与标签结构版本",
                  ]
                : ["创建不可变审核决定", "原提交版本和全部审核历史仍保留"]
        }
        open={dialogDecision !== null}
        pending={pending !== null}
        blockedReasons={dialogDecision === "NEEDS_REVISION" && !reviewIssueRows.length && !reviewComment.trim()
          ? ["请填写修改要求，以便标注员处理。"]
          : undefined}
        stableResourceId={props.bundle.task.task_id}
        title={
          dialogDecision === "SUBMIT"
            ? "确认提交审核？"
            : dialogDecision === "RESTORE"
              ? "回退标注数据修订"
              : dialogDecision
                ? reviewDecisionLabels[dialogDecision]
                : "确认操作"
        }
        onCancel={() => {
          if (dialogDecision === "SUBMIT")
            setPreSubmitCheckState(idlePreSubmitCheck);
          setDialogDecision(null);
        }}
        onConfirm={confirmDecision}
      >
        {dialogDecision === "SUBMIT" && preSubmitCheck.status === "passed" ? (
          <>
            <p className={styles.preSubmitPassed} role="status">
              <ShieldCheck aria-hidden="true" size={15} />
              检查已通过
            </p>
            <p>
              提交后会生成固定标注提交版本并进入审核；原始数据版本保持不变。
            </p>
          </>
        ) : null}
        {dialogDecision &&
        dialogDecision !== "SUBMIT" &&
        dialogDecision !== "RESTORE" ? (
          <p>
            审核基于 Episode v
            {resolveReviewSubmission(props.bundle)?.episode_version ?? "不可用"}
            （提交{" "}
            {resolveReviewSubmission(props.bundle)?.submission_id ?? "不可用"}
            ）。
          </p>
        ) : null}
        {dialogDecision === "APPROVE" ? (
          <p className={styles.reviewOutcomeSummary} data-outcome="approved">
            未标记问题。提交后任务将进入“标注完成”。
          </p>
        ) : dialogDecision === "NEEDS_REVISION" ? (
          <>
            <p className={styles.reviewOutcomeSummary} data-outcome="revision">
              {reviewIssueRows.length > 0 && `已标记 ${reviewIssueRows.length} 处问题。`}
              退回后任务将进入“待修改”，标注员可修改 Tag 并重新提交审核。
            </p>
            <label className={styles.commentField}>
              修改要求
              <textarea value={reviewComment} maxLength={500}
                placeholder="例如：请将抓取阶段的 Tag 改为放置。"
                onChange={(event) => setReviewComment(event.target.value)} />
            </label>
          </>
        ) : null}
      </DangerousActionDialog>
    </div>
  );

  return (
    <div
      className={styles.annotationWorkspace}
      aria-busy={props.switchingTask || undefined}
      data-navigation-visible={!!props.onSelectTask}
      data-navigator-collapsed={navigatorPreferences.collapsed}
    >
      {props.onSelectTask && (
        <AnnotationNavigator
          task={props.bundle.task}
          queueContext={props.queueContext}
          tasks={props.bundle.tasks}
          items={adapter.collectionItems}
          mode={props.mode}
          principalId={props.principalId}
          preferences={navigatorPreferences}
          onChange={props.onNavigatorChange ?? setLocalNavigatorPreferences}
          onSelect={requestTask}
          onPrefetch={props.onPrepareTask ? prefetchTask : undefined}
          loadingTaskId={loadingTaskId}
          error={navigationError}
          disabled={pending !== null || reportPending}
        />
      )}
      {content}
    </div>
  );
}
