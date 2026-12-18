import { Alert, Button, Modal } from "antd";
import { Database, LoaderCircle, ShieldCheck } from "lucide-react";
import type { ReactNode, RefObject } from "react";
import { DangerousActionDialog } from "../../../../features/annotation";
import type {
  RuntimeAnnotationBundle,
  RuntimeAnnotationTag,
} from "../../../../features/annotation/runtime/contracts";
import { resolveReviewSubmission } from "../../../../features/annotation/runtime/workbench-adapter";
import {
  WorkbenchCollectionPanel,
  type DataVisualizationWorkbenchAdapter,
} from "../../../../features/viewer";
import { EntityDrawer } from "../../../../shared/ui/layout/EntityDrawer";
import type { DataIssueReportInput } from "./AnnotationWorkbenchView";
import { DataViewInspector } from "./AnnotationWorkbenchInspectors";
import { AnnotationReportIssueModal } from "../dialogs/AnnotationReportIssueModal";
import {
  reviewDecisionLabels,
  type AnnotationWorkspaceMode,
  type DialogDecision,
  type PendingAction,
  type PreSubmitCheckState,
  type StepSelection,
} from "../../model/workbench/annotation-workbench-helpers";
import styles from "../../workbench.module.css";

export interface AnnotationWorkbenchOverlaysProps {
  readonly adapter: DataVisualizationWorkbenchAdapter;
  readonly bundle: RuntimeAnnotationBundle;
  readonly tags: readonly RuntimeAnnotationTag[];
  readonly workspaceMode: AnnotationWorkspaceMode;
  readonly pending: PendingAction;
  readonly canSave: boolean;
  readonly canReportDataIssue: boolean | undefined;
  readonly frequencyHz: number;
  readonly logical: RuntimeAnnotationBundle["logical"] | undefined;
  readonly reportSelection: StepSelection | null;
  readonly reportStreamRef: string | undefined;
  readonly revisionFilesPanel: ReactNode;
  readonly revisionFilesOpen: boolean;
  readonly revisionFilesTriggerRef: RefObject<HTMLButtonElement | null>;
  readonly onCloseRevisionFiles: () => void;
  readonly taskSwitchTarget: string | null;
  readonly onCancelTaskSwitch: () => void;
  readonly onDiscardTaskSwitch: () => void;
  readonly onSaveTaskSwitch: () => void;
  readonly visibleErrorMessage: string | null;
  readonly hasDiscardChanges: boolean;
  readonly dataInfoOpen: boolean;
  readonly dataInfoTriggerRef: RefObject<HTMLButtonElement | null>;
  readonly onCloseDataInfo: () => void;
  readonly reportDialogOpen: boolean;
  readonly onReportDataIssue:
    | ((input: DataIssueReportInput) => Promise<void>)
    | undefined;
  readonly onReportPendingChange: (pending: boolean) => void;
  readonly onCloseReportDialog: () => void;
  readonly onReportSuccess: (message: string) => void;
  readonly modeSwitchTarget: AnnotationWorkspaceMode | null;
  readonly onCancelModeSwitch: () => void;
  readonly onDiscardModeSwitch: () => void;
  readonly onSaveModeSwitch: () => void;
  readonly dialogDecision: DialogDecision;
  readonly restoreTargetRevision: number | null;
  readonly preSubmitCheck: PreSubmitCheckState;
  readonly reviewIssueRowsCount: number;
  readonly reviewComment: string;
  readonly onReviewCommentChange: (value: string) => void;
  readonly onCancelDecision: () => void;
  readonly onConfirmDecision: () => void;
}

export function AnnotationWorkbenchOverlays({
  adapter,
  bundle,
  tags,
  workspaceMode,
  pending,
  canSave,
  canReportDataIssue,
  frequencyHz,
  logical,
  reportSelection,
  reportStreamRef,
  revisionFilesPanel,
  revisionFilesOpen,
  revisionFilesTriggerRef,
  onCloseRevisionFiles,
  taskSwitchTarget,
  onCancelTaskSwitch,
  onDiscardTaskSwitch,
  onSaveTaskSwitch,
  visibleErrorMessage,
  hasDiscardChanges,
  dataInfoOpen,
  dataInfoTriggerRef,
  onCloseDataInfo,
  reportDialogOpen,
  onReportDataIssue,
  onReportPendingChange,
  onCloseReportDialog,
  onReportSuccess,
  modeSwitchTarget,
  onCancelModeSwitch,
  onDiscardModeSwitch,
  onSaveModeSwitch,
  dialogDecision,
  restoreTargetRevision,
  preSubmitCheck,
  reviewIssueRowsCount,
  reviewComment,
  onReviewCommentChange,
  onCancelDecision,
  onConfirmDecision,
}: AnnotationWorkbenchOverlaysProps) {
  return (
    <>
      <EntityDrawer
        open={revisionFilesOpen}
        returnFocusRef={revisionFilesTriggerRef}
        title="标注文件与 Episode 派生"
        width={400}
        onClose={onCloseRevisionFiles}
      >
        {revisionFilesOpen ? revisionFilesPanel : null}
      </EntityDrawer>
      <Modal
        title="当前数据有未保存的标注"
        open={taskSwitchTarget !== null}
        closable={pending !== "save"}
        keyboard={pending !== "save"}
        mask={{ closable: false }}
        onCancel={onCancelTaskSwitch}
        footer={
          <>
            <Button
              danger
              disabled={pending !== null || !hasDiscardChanges}
              onClick={onDiscardTaskSwitch}
            >
              放弃修改并切换
            </Button>
            <Button disabled={pending !== null} onClick={onCancelTaskSwitch}>
              继续标注
            </Button>
            <Button
              type="primary"
              loading={pending === "save"}
              disabled={pending !== null || !canSave}
              onClick={onSaveTaskSwitch}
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
        {visibleErrorMessage && (
          <Alert type="error" showIcon title={visibleErrorMessage} />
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
        onClose={onCloseDataInfo}
      >
        {workspaceMode === "view" ? (
          <div className={styles.dataViewSummary}>
            <DataViewInspector bundle={bundle} tags={tags} />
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
        taskId={bundle.task.task_id}
        frequencyHz={frequencyHz}
        logical={logical}
        selection={reportSelection}
        streamRef={reportStreamRef}
        canReportDataIssue={canReportDataIssue}
        onReportDataIssue={onReportDataIssue}
        onPendingChange={onReportPendingChange}
        onClose={onCloseReportDialog}
        onSuccess={onReportSuccess}
      />
      <Modal
        centered
        closable={pending !== "save"}
        footer={
          <div className={styles.modeSwitchActions}>
            <button
              type="button"
              disabled={pending === "save"}
              onClick={onCancelModeSwitch}
            >
              继续编辑
            </button>
            <button
              className={styles.discardSwitchAction}
              type="button"
              disabled={pending === "save"}
              onClick={onDiscardModeSwitch}
            >
              放弃修改
            </button>
            <button
              aria-busy={pending === "save" || undefined}
              className={styles.saveSwitchAction}
              type="button"
              disabled={pending === "save" || !canSave}
              onClick={onSaveModeSwitch}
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
        onCancel={onCancelModeSwitch}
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
        blockedReasons={
          dialogDecision === "NEEDS_REVISION" &&
          !reviewIssueRowsCount &&
          !reviewComment.trim()
            ? ["请填写修改要求，以便标注员处理。"]
            : undefined
        }
        stableResourceId={bundle.task.task_id}
        title={
          dialogDecision === "SUBMIT"
            ? "确认提交审核？"
            : dialogDecision === "RESTORE"
              ? "回退标注数据修订"
              : dialogDecision
                ? reviewDecisionLabels[dialogDecision]
                : "确认操作"
        }
        onCancel={onCancelDecision}
        onConfirm={onConfirmDecision}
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
            {resolveReviewSubmission(bundle)?.episode_version ?? "不可用"}
            （提交{" "}
            {resolveReviewSubmission(bundle)?.submission_id ?? "不可用"}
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
              {reviewIssueRowsCount > 0 &&
                `已标记 ${reviewIssueRowsCount} 处问题。`}
              退回后任务将进入“待修改”，标注员可修改 Tag 并重新提交审核。
            </p>
            <label className={styles.commentField}>
              修改要求
              <textarea
                value={reviewComment}
                maxLength={500}
                placeholder="例如：请将抓取阶段的 Tag 改为放置。"
                onChange={(event) => onReviewCommentChange(event.target.value)}
              />
            </label>
          </>
        ) : null}
      </DangerousActionDialog>
    </>
  );
}
