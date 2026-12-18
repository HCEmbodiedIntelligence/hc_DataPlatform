import type { AnnotationQueueSearch } from "../../../features/annotation/query-codec";
import { useResourceNames } from "../../../shared/lib/resource-labels";
import {
  isDepthStream,
  selectCameraStreams,
  usePlaybackClock,
} from "../../../features/viewer";
import { useAnnotationTagEditor } from "../model/use-annotation-tag-editor";
import {
  buildAnnotatedWorkbenchAdapter,
  buildDisplayNameReferences,
  buildVisualWorkbenchAdapter,
} from "../model/annotation-workbench-adapters";
import {
  AnnotationMediaHeader,
  AnnotationWorkbenchNotices,
} from "./AnnotationWorkbenchBanners";
import { AnnotationWorkbenchOverlays } from "./AnnotationWorkbenchOverlays";
import { AnnotationWorkbenchStage } from "./AnnotationWorkbenchStage";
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
import type {
  DomainError,
  RobotSceneCoreProps,
  StreamDescriptor,
  ViewerPanelRenderer,
} from "../../../features/viewer";
import type {
  ManualIssueSeverity,
  ManualIssueType,
} from "../../../entities/manual-issue";
import {
  stepToTimelineNs,
} from "../../../features/annotation/runtime/contracts";
import {
  buildRuntimeCameraStreams,
} from "../../../features/annotation/runtime/workbench-adapter";
import type {
  AnnotationWorkbenchMode, RuntimeAnnotationBundle, RuntimeAnnotationScope, RuntimeAnnotationTag, RuntimeReviewDecision,
} from "../../../features/annotation/runtime/contracts";
import {
  buildTagSchemaIndex,
  evaluateAnnotationTags,
} from "../model/tag-validation";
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
  errorMessage,
  idlePreSubmitCheck,
  intervalHierarchyRows,
  type AnnotationWorkspaceMode,
  type DialogDecision,
  type PendingAction,
  type PreSubmitCheckState,
} from "../model/annotation-workbench-helpers";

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
    resetTagEditor();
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
  const {
    selection,
    setSelection,
    selectedTagId,
    setSelectedTagId,
    deletedTag,
    timelineSelection,
    onTagsChange,
    selectTag,
    deleteTag,
    commitTagRange,
    onTimeRangeSelect,
    onTimeRangeCreate,
    resetTagEditor,
  } = useAnnotationTagEditor({
    canEdit: permissions.canEdit,
    workspaceMode,
    actionInFlightRef,
    currentTagsRef,
    stepCount,
    frequencyHz,
    clock,
    onTagsChange: props.onTagsChange,
  });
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
  const displayNameReferences = useMemo(
    () => buildDisplayNameReferences(props.bundle.tasks),
    [props.bundle.tasks],
  );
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
  const adapter = useMemo(
    () =>
      buildAnnotatedWorkbenchAdapter({
        names: displayNames.data,
        bundle: props.bundle,
        scope: props.scope,
        workspaceMode,
        clock,
        tags: props.tags,
        canEdit: permissions.canEdit,
        pending,
        hasOnSelectTask: Boolean(props.onSelectTask),
        requestTask,
        timelineSelection,
        onTimeRangeSelect,
        onTimeRangeCreate,
        onResourceError,
        selectedTagId,
        selectTag,
        commitTagRange,
        deleteTag,
        cameraStreams,
      }),
    [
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
    ],
  );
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
    () =>
      buildVisualWorkbenchAdapter({
        adapter,
        titleOverride: props.titleOverride,
        robotScene: props.robotScene,
        robotSceneUnavailableReason: props.robotSceneUnavailableReason,
        jointName,
        clock,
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
    <AnnotationMediaHeader
      cameraView={cameraView}
      allCameraStreams={allCameraStreams}
      cameraStreams={cameraStreams}
      hasDepthCameras={hasDepthCameras}
      showDepth={showDepth}
      onViewChange={setCameraView}
      onShowDepthChange={setShowDepth}
      hasReportHandler={Boolean(props.onReportDataIssue)}
      canReportDataIssue={props.canReportDataIssue}
      reportDataIssueUnavailableReason={props.reportDataIssueUnavailableReason}
      hasReportSelection={Boolean(reportSelection)}
      onOpenReportDialog={openReportDialog}
      episodeOutcome={props.episodeOutcome}
      workspaceMode={workspaceMode}
      canEdit={permissions.canEdit}
      pending={pending}
      switchingTask={props.switchingTask}
      onEpisodeOutcomeChange={props.onEpisodeOutcomeChange}
    />
  );

  const content = (
    <div className={styles.page} data-p08-mode={props.mode}>
      <AnnotationWorkbenchNotices
        recoveryAvailable={props.recoveryAvailable}
        onRecover={props.onRecover}
        onDiscardRecovery={props.onDiscardRecovery}
        visibleError={visibleError}
        writesBlocked={writesBlocked}
        requiresRefresh={requiresRefresh}
        pending={pending}
        onRefresh={
          props.onRefresh
            ? () => void invoke("refresh", props.onRefresh!)
            : undefined
        }
        reportSuccess={reportSuccess}
        taskStatus={props.bundle.task.status}
        latestNeedsRevisionReview={latestNeedsRevisionReview}
        resourceErrors={resourceErrors}
      />
      <AnnotationWorkbenchStage
        visualAdapter={visualAdapter}
        synchronizedWorkspace={synchronizedWorkspace}
        workspaceMode={workspaceMode}
        jointAngleStream={jointAngleStream}
        jointName={jointName}
        bundle={props.bundle}
        tags={props.tags}
        permissions={permissions}
        navigationPermissions={props.permissions}
        requestedRouteMode={props.mode}
        dirty={props.dirty}
        pending={pending}
        localError={localError}
        preSubmitCheck={preSubmitCheck}
        selectedTagId={selectedTagId}
        selection={selection}
        deletedTag={deletedTag}
        clock={clock}
        reviewComment={reviewComment}
        reviewIssueIds={reviewIssueIds}
        reviewChecks={reviewChecks}
        restoreCandidates={restoreCandidates}
        restoreTargetRevision={restoreTargetRevision}
        dataInfoOpen={dataInfoOpen}
        dataInfoTriggerRef={dataInfoTriggerRef}
        revisionFilesOpen={revisionFilesOpen}
        revisionFilesTriggerRef={revisionFilesTriggerRef}
        hasRevisionFilesPanel={Boolean(props.revisionFilesPanel)}
        renderPanel={props.renderPanel}
        mediaHeader={mediaHeader}
        onSelectTag={selectTag}
        onDeleteTag={deleteTag}
        onTagsChange={onTagsChange}
        onReviewCommentChange={setReviewComment}
        onToggleReviewIssue={(annotationId) =>
          setReviewIssueIds((current) => {
            const next = new Set(current);
            if (next.has(annotationId)) next.delete(annotationId);
            else next.add(annotationId);
            return next;
          })
        }
        onCreateAnnotation={createAnnotation}
        onReopenAnnotation={reopenAnnotation}
        onRestoreTargetChange={setRestoreTargetRevision}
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
        onToggleDataInfo={() => setDataInfoOpen((open) => !open)}
        onOpenRevisionFiles={() => setRevisionFilesOpen(true)}
        onOpenRevisions={props.onOpenRevisions}
      />
      <AnnotationWorkbenchOverlays
        adapter={adapter}
        bundle={props.bundle}
        tags={props.tags}
        workspaceMode={workspaceMode}
        pending={pending}
        canSave={permissions.canSave}
        canReportDataIssue={props.canReportDataIssue}
        frequencyHz={frequencyHz}
        logical={logical}
        reportSelection={reportSelection}
        reportStreamRef={reportStreamRef}
        revisionFilesPanel={props.revisionFilesPanel}
        revisionFilesOpen={revisionFilesOpen}
        revisionFilesTriggerRef={revisionFilesTriggerRef}
        onCloseRevisionFiles={() => setRevisionFilesOpen(false)}
        taskSwitchTarget={taskSwitchTarget}
        onCancelTaskSwitch={() => {
          if (pending !== "save") setTaskSwitchTarget(null);
        }}
        onDiscardTaskSwitch={() => {
          if (!taskSwitchTarget) return;
          props.onDiscardChanges?.();
          prepareSelection(taskSwitchTarget);
          setTaskSwitchTarget(null);
        }}
        onSaveTaskSwitch={() => {
          const target = taskSwitchTarget;
          if (!target || !permissions.canSave) return;
          void (async () => {
            if (await invoke("save", props.onSave)) {
              setTaskSwitchTarget(null);
              prepareSelection(target);
            }
          })();
        }}
        visibleErrorMessage={visibleError ? visibleError.message : null}
        hasDiscardChanges={Boolean(props.onDiscardChanges)}
        dataInfoOpen={dataInfoOpen}
        dataInfoTriggerRef={dataInfoTriggerRef}
        onCloseDataInfo={() => setDataInfoOpen(false)}
        reportDialogOpen={reportDialogOpen}
        onReportDataIssue={props.onReportDataIssue}
        onReportPendingChange={setReportPending}
        onCloseReportDialog={closeReportDialog}
        onReportSuccess={setReportSuccess}
        modeSwitchTarget={modeSwitchTarget}
        onCancelModeSwitch={() => {
          if (pending !== "save") setModeSwitchTarget(null);
        }}
        onDiscardModeSwitch={discardAndSwitch}
        onSaveModeSwitch={saveAndSwitch}
        dialogDecision={dialogDecision}
        restoreTargetRevision={restoreTargetRevision}
        preSubmitCheck={preSubmitCheck}
        reviewIssueRowsCount={reviewIssueRows.length}
        reviewComment={reviewComment}
        onReviewCommentChange={setReviewComment}
        onCancelDecision={() => {
          if (dialogDecision === "SUBMIT")
            setPreSubmitCheckState(idlePreSubmitCheck);
          setDialogDecision(null);
        }}
        onConfirmDecision={confirmDecision}
      />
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
