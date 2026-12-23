import { Tooltip } from "antd";
import { Database, LockKeyhole, Trash2 } from "lucide-react";
import type { ReactNode, RefObject } from "react";
import type { TagScheme } from "../../../../features/capture-schemes/model/api";
import type {
  AnnotationWorkbenchMode,
  RuntimeAnnotationBundle,
  RuntimeAnnotationTag,
  RuntimeReviewCheckKind,
} from "../../../../features/annotation/runtime/contracts";
import type {
  DataVisualizationWorkbenchAdapter,
  PlaybackClock,
  StreamDescriptor,
  ViewerPanelRenderer,
} from "../../../../features/viewer";
import { SynchronizedEpisodeWorkbench } from "../../../../features/viewer";
import type {
  AnnotationWorkspaceMode,
  DialogDecision,
  PendingAction,
  PreSubmitCheckState,
  StepSelection,
} from "../../model/workbench/annotation-workbench-helpers";
import type { AnnotationWorkbenchPermissions } from "./AnnotationWorkbenchView";
import {
  ActionDock,
  WorkspaceToolbar,
} from "./AnnotationWorkbenchChrome";
import {
  PreSubmitCheckPanel,
  ReviewInspector,
  RevisionHistoryInspector,
  TagEditorInspector,
} from "./AnnotationWorkbenchInspectors";
import styles from "../../workbench.module.css";

export interface AnnotationWorkbenchStageProps {
  readonly visualAdapter: DataVisualizationWorkbenchAdapter;
  readonly synchronizedWorkspace: boolean;
  readonly workspaceMode: AnnotationWorkspaceMode;
  readonly jointAngleStream: StreamDescriptor | null;
  readonly jointName: string | undefined;
  readonly bundle: RuntimeAnnotationBundle;
  readonly tagSchemes?: readonly TagScheme[];
  readonly tagSchemesLoading?: boolean;
  readonly selectedTagScheme?: string | null;
  readonly onSelectTagScheme?: (schemeKey: string) => void;
  readonly tags: readonly RuntimeAnnotationTag[];
  readonly permissions: AnnotationWorkbenchPermissions;
  readonly navigationPermissions: AnnotationWorkbenchPermissions;
  readonly requestedRouteMode: AnnotationWorkbenchMode;
  readonly dirty: boolean;
  readonly pending: PendingAction;
  readonly localError: { readonly error: unknown; readonly taskEtag: string } | null;
  readonly preSubmitCheck: PreSubmitCheckState;
  readonly selectedTagId: string | null;
  readonly selection: StepSelection | null;
  readonly deletedTag: {
    readonly before: readonly RuntimeAnnotationTag[];
    readonly after: readonly RuntimeAnnotationTag[];
  } | null;
  readonly clock: PlaybackClock;
  readonly reviewComment: string;
  readonly reviewIssueIds: ReadonlySet<string>;
  readonly reviewChecks: readonly {
    readonly kind: RuntimeReviewCheckKind;
    readonly status: "PASS" | "FAIL";
  }[];
  readonly restoreCandidates: readonly RuntimeAnnotationBundle["history"]["revisions"][number][];
  readonly restoreTargetRevision: number | null;
  readonly dataInfoOpen: boolean;
  readonly dataInfoTriggerRef: RefObject<HTMLButtonElement | null>;
  readonly revisionFilesOpen: boolean;
  readonly revisionFilesTriggerRef: RefObject<HTMLButtonElement | null>;
  readonly hasRevisionFilesPanel: boolean;
  readonly renderPanel: ViewerPanelRenderer | undefined;
  readonly mediaHeader: () => ReactNode;
  readonly onSelectTag: (tag: RuntimeAnnotationTag | null) => void;
  readonly onDeleteTag: (annotationId: string) => void;
  readonly onTagsChange: (tags: readonly RuntimeAnnotationTag[]) => void;
  readonly onUpdateExclusions?: (
    target: readonly import("../../../../features/annotation/runtime/exclusions").RuntimeExclusionRange[],
  ) => void;
  readonly onReviewCommentChange: (comment: string) => void;
  readonly onToggleReviewIssue: (annotationId: string) => void;
  readonly onCreateAnnotation: () => void;
  readonly onReopenAnnotation: () => void;
  readonly onRestoreTargetChange: (revision: number | null) => void;
  readonly onOpenRestore: (revision: number | null) => void;
  readonly onOpenReview: (decision: DialogDecision) => void;
  readonly onSave: () => void;
  readonly onSaveAndSubmit: () => void;
  readonly isDeleteSubmission?: boolean;
  readonly onOpenDelete?: (() => void) | undefined;
  readonly onOpenSubmit: () => void;
  readonly onRequestMode: (mode: AnnotationWorkspaceMode) => void;
  readonly onToggleDataInfo: () => void;
  readonly onOpenRevisionFiles: () => void;
  readonly onOpenRevisions?: (() => void) | undefined;
}

export function AnnotationWorkbenchStage({
  visualAdapter,
  synchronizedWorkspace,
  workspaceMode,
  jointAngleStream,
  jointName,
  bundle,
  tagSchemes,
  tagSchemesLoading,
  selectedTagScheme,
  onSelectTagScheme,
  tags,
  permissions,
  navigationPermissions,
  requestedRouteMode,
  dirty,
  pending,
  localError,
  preSubmitCheck,
  selectedTagId,
  selection,
  deletedTag,
  clock,
  reviewComment,
  reviewIssueIds,
  reviewChecks,
  restoreCandidates,
  restoreTargetRevision,
  dataInfoOpen,
  dataInfoTriggerRef,
  revisionFilesOpen,
  revisionFilesTriggerRef,
  hasRevisionFilesPanel,
  renderPanel,
  mediaHeader,
  onSelectTag,
  onDeleteTag,
  onTagsChange,
  onUpdateExclusions,
  onReviewCommentChange,
  onToggleReviewIssue,
  onCreateAnnotation,
  onReopenAnnotation,
  onRestoreTargetChange,
  onOpenRestore,
  onOpenReview,
  onSave,
  onSaveAndSubmit,
  isDeleteSubmission,
  onOpenDelete,
  onOpenSubmit,
  onRequestMode,
  onToggleDataInfo,
  onOpenRevisionFiles,
  onOpenRevisions,
}: AnnotationWorkbenchStageProps) {
  return (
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
            onDeleteTag(selectedTagId);
          } else if (event.key === "Escape") onSelectTag(null);
        }}
        data-workspace-mode={workspaceMode}
        synchronized={synchronizedWorkspace}
        adapter={visualAdapter}
        jointAngleStream={jointAngleStream}
        numericStreams={bundle.logical?.streams}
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
          headerActions: () =>
            onOpenDelete && bundle.task.status !== "REJECTED" ? (
              bundle.task.status === "SUBMITTED" && isDeleteSubmission ? (
                <Tooltip
                  title="该数据已提交删除审核，等待审核人员处理。"
                  trigger={["hover", "focus"]}
                >
                  <button
                    type="button"
                    className={styles.deleteDataAction}
                    data-submitted="true"
                    disabled
                  >
                    <Trash2 aria-hidden="true" size={14} />
                    已提交删除审核
                  </button>
                </Tooltip>
              ) : (
                <Tooltip
                  title={
                    permissions.canRequestDelete
                      ? "遇到不合适的数据时可申请删除，提交后进入审核流程。"
                      : (permissions.deleteUnavailableReason ??
                        "当前状态不允许申请删除此数据。")
                  }
                  trigger={["hover", "focus"]}
                >
                  <span
                    className={styles.actionTooltipTarget}
                    tabIndex={!permissions.canRequestDelete ? 0 : undefined}
                  >
                    <button
                      type="button"
                      aria-busy={pending === "delete" || undefined}
                      className={styles.deleteDataAction}
                      disabled={!permissions.canRequestDelete || pending !== null}
                      onClick={onOpenDelete}
                    >
                      <Trash2 aria-hidden="true" size={14} />
                      删除数据
                    </button>
                  </span>
                </Tooltip>
              )
            ) : null,
          mediaHeader,
          ...(synchronizedWorkspace
            ? {
                timelineTools: () =>
                  workspaceMode === "annotation" ? (
                    <div className={styles.timelineTagTools}>
                      <TagEditorInspector
                        key={`${bundle.task.task_id}:${selectedTagId ?? "new"}`}
                        bundle={bundle}
                        clock={clock}
                        tagSchemes={tagSchemes}
                        tagSchemesLoading={tagSchemesLoading}
                        selectedTagScheme={selectedTagScheme}
                        onSelectTagScheme={onSelectTagScheme}
                        disabled={!permissions.canEdit || pending !== null}
                        selection={selection}
                        tags={tags}
                        onChange={onTagsChange}
                        editingId={selectedTagId}
                        onSelectTag={onSelectTag}
                        onDeleteTag={onDeleteTag}
                        onUpdateExclusions={onUpdateExclusions}
                      />
                      {deletedTag &&
                      tags.length === deletedTag.after.length &&
                      tags.every(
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
                        bundle={bundle}
                        clock={clock}
                        comment={reviewComment}
                        selectedIssueIds={reviewIssueIds}
                        tags={tags}
                        onCommentChange={onReviewCommentChange}
                        onToggleIssue={onToggleReviewIssue}
                      />
                    </div>
                  ) : (
                    <div className={styles.readOnlyTimelineStatus}>
                      <LockKeyhole aria-hidden="true" size={13} />
                      <span>只读查看 · {tags.length} 个 Tag</span>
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
              dirty={dirty}
              mode={workspaceMode}
              navigationPermissions={navigationPermissions}
              pending={pending}
              permissions={permissions}
              requestedRouteMode={requestedRouteMode}
              restoreCandidates={restoreCandidates}
              restoreTargetRevision={restoreTargetRevision}
              isDeleteSubmission={isDeleteSubmission}
              reviewBlocked={reviewChecks.some(
                (check) => check.status === "FAIL",
              )}
              reviewIssueCount={reviewIssueIds.size}
              taskStatus={bundle.task.status}
              onCreate={onCreateAnnotation}
              onReopen={onReopenAnnotation}
              onOpenRestore={onOpenRestore}
              onOpenReview={onOpenReview}
              onSave={onSave}
              onSaveAndSubmit={onSaveAndSubmit}
              onOpenSubmit={onOpenSubmit}
              onRequestMode={onRequestMode}
              onRestoreTargetChange={onRestoreTargetChange}
              utilityActions={
                <>
                  <button
                    aria-expanded={dataInfoOpen}
                    aria-haspopup="dialog"
                    aria-label="数据信息"
                    className={styles.dataInfoTrigger}
                    ref={dataInfoTriggerRef}
                    type="button"
                    onClick={onToggleDataInfo}
                  >
                    <Database aria-hidden="true" size={13} />
                    查看数据信息
                  </button>
                  {hasRevisionFilesPanel ? (
                    <button
                      type="button"
                      ref={revisionFilesTriggerRef}
                      className={styles.dataInfoTrigger}
                      aria-expanded={revisionFilesOpen}
                      aria-haspopup="dialog"
                      onClick={onOpenRevisionFiles}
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
                    bundle={bundle}
                    disabled={pending !== null || !permissions.canRevise}
                    selectedRevision={restoreTargetRevision}
                    onSelectRevision={onRestoreTargetChange}
                  />
                ),
              }
            : {}),
          ...(!synchronizedWorkspace
            ? {
                actionDock: () => (
                  <ActionDock
                    bundle={bundle}
                    dirty={dirty}
                    surface={workspaceMode}
                    permissions={permissions}
                    preSubmitCheck={preSubmitCheck}
                    tags={tags}
                    onOpenRevisionLedger={onOpenRevisions}
                  />
                ),
              }
            : {}),
          ...(renderPanel ? { renderPanel } : {}),
        }}
      />
  );
}
