import type { JSX, ReactNode } from "react";
import type { AnnotationQueueSearch } from "../../../../features/annotation/query-codec";
import type { RobotSceneCoreProps, StreamDescriptor, ViewerPanelRenderer } from "../../../../features/viewer";
import type {
  ManualIssueSeverity,
  ManualIssueType,
} from "../../../../entities/manual-issue";
import type {
  AnnotationWorkbenchMode,
  RuntimeAnnotationBundle,
  RuntimeAnnotationScope,
  RuntimeAnnotationTag,
  RuntimeReviewDecision,
} from "../../../../features/annotation/runtime/contracts";
import type { TagReviewCheckResult } from "../../model/tagging/tag-validation";
import {
  AnnotationNavigator,
  type AnnotationNavigatorPreferences,
} from "../navigator/AnnotationNavigator";
import {
  AnnotationMediaHeader,
  AnnotationWorkbenchNotices,
} from "./AnnotationWorkbenchBanners";
import { AnnotationWorkbenchOverlays } from "./AnnotationWorkbenchOverlays";
import { AnnotationWorkbenchStage } from "./AnnotationWorkbenchStage";
import {
  idlePreSubmitCheck,
  type AnnotationWorkspaceMode,
} from "../../model/workbench/annotation-workbench-helpers";
import { useAnnotationWorkbenchState } from "./useAnnotationWorkbenchState";
import styles from "../../workbench.module.css";
import "../../p08.css";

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
  const {
    setLocalNavigatorPreferences,
    navigatorPreferences,
    taskSwitchTarget,
    setTaskSwitchTarget,
    cameraView,
    setCameraView,
    showDepth,
    setShowDepth,
    reviewComment,
    setReviewComment,
    reviewIssueIds,
    setReviewIssueIds,
    pending,
    preSubmitCheck,
    setPreSubmitCheckState,
    localError,
    dialogDecision,
    setDialogDecision,
    dataInfoOpen,
    setDataInfoOpen,
    revisionFilesOpen,
    setRevisionFilesOpen,
    reportDialogOpen,
    reportPending,
    setReportPending,
    reportSuccess,
    setReportSuccess,
    dataInfoTriggerRef,
    revisionFilesTriggerRef,
    workspaceMode,
    synchronizedWorkspace,
    modeSwitchTarget,
    setModeSwitchTarget,
    restoreTargetRevision,
    setRestoreTargetRevision,
    resourceErrors,
    loadingTaskId,
    navigationError,
    visibleError,
    requiresRefresh,
    writesBlocked,
    permissions,
    frequencyHz,
    clock,
    reviewChecks,
    reviewIssueRows,
    restoreCandidates,
    selection,
    selectedTagId,
    deletedTag,
    onTagsChange,
    selectTag,
    deleteTag,
    allCameraStreams,
    hasDepthCameras,
    cameraStreams,
    prepareSelection,
    requestTask,
    prefetchTask,
    adapter,
    jointAngleStream,
    jointName,
    visualAdapter,
    invoke,
    runPreSubmitCheck,
    confirmDecision,
    requestWorkspaceMode,
    createAnnotation,
    reopenAnnotation,
    discardAndSwitch,
    saveAndSwitch,
    reportSelection,
    logical,
    reportStreamRef,
    openReportDialog,
    closeReportDialog,
    latestNeedsRevisionReview,
  } = useAnnotationWorkbenchState(props);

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
