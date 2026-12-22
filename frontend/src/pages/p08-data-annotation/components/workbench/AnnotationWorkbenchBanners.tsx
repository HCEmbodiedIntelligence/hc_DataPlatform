import { Select, Tooltip } from "antd";
import { AlertTriangle, Check, CircleAlert, RotateCcw } from "lucide-react";
import type { ReactNode } from "react";
import {
  CameraViewToolbar,
  formatCameraDisplayName,
  type StreamDescriptor,
} from "../../../../features/viewer";
import type {
  RuntimeAnnotationBundle,
  RuntimeEpisodeOutcome,
} from "../../../../features/annotation/runtime/contracts";
import {
  displayRevisionTime,
  type AnnotationWorkspaceMode,
  type PendingAction,
} from "../../model/workbench/annotation-workbench-helpers";
import styles from "../../workbench.module.css";

export interface AnnotationMediaHeaderProps {
  readonly cameraView: string;
  readonly allCameraStreams: readonly StreamDescriptor[];
  readonly cameraStreams: readonly StreamDescriptor[];
  readonly hasDepthCameras: boolean;
  readonly showDepth: boolean;
  readonly onViewChange: (view: string) => void;
  readonly onShowDepthChange: (show: boolean) => void;
  readonly hasReportHandler: boolean;
  readonly canReportDataIssue: boolean | undefined;
  readonly reportDataIssueUnavailableReason: string | undefined;
  readonly hasReportSelection: boolean;
  readonly onOpenReportDialog: () => void;
  readonly episodeOutcome: RuntimeEpisodeOutcome | undefined;
  readonly workspaceMode: AnnotationWorkspaceMode;
  readonly canEdit: boolean;
  readonly pending: PendingAction;
  readonly switchingTask: boolean | undefined;
  readonly onEpisodeOutcomeChange: ((outcome: RuntimeEpisodeOutcome) => void) | undefined;
}

export function AnnotationMediaHeader({
  cameraView,
  allCameraStreams,
  cameraStreams,
  hasDepthCameras,
  showDepth,
  onViewChange,
  onShowDepthChange,
  hasReportHandler,
  canReportDataIssue,
  reportDataIssueUnavailableReason,
  hasReportSelection,
  onOpenReportDialog,
  episodeOutcome,
  workspaceMode,
  canEdit,
  pending,
  switchingTask,
  onEpisodeOutcomeChange,
}: AnnotationMediaHeaderProps): ReactNode {
  return (
    <CameraViewToolbar
      view={cameraView}
      cameras={allCameraStreams.map((stream) => ({
        id: stream.id,
        label: formatCameraDisplayName(stream),
      }))}
      visibleStreams={cameraStreams}
      onViewChange={onViewChange}
      hasDepthCameras={hasDepthCameras}
      showDepth={showDepth}
      onShowDepthChange={onShowDepthChange}
    >
      {hasReportHandler ? (
        <Tooltip
          title={
            !canReportDataIssue
              ? (reportDataIssueUnavailableReason ??
                "当前账号没有报告数据问题的权限。")
              : !hasReportSelection
                ? "先在时间轴拖选异常片段；审核时也可以先勾选有问题的 Tag 区间。"
                : "将当前异常片段登记到统一问题数据中心。"
          }
          trigger={["hover", "focus"]}
        >
          <span className={styles.reportIssueTooltipTarget}>
            <button
              className={styles.reportIssueTrigger}
              disabled={!canReportDataIssue || !hasReportSelection}
              type="button"
              onClick={onOpenReportDialog}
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
          value={episodeOutcome ?? "success"}
          disabled={
            workspaceMode !== "annotation" ||
            !canEdit ||
            pending !== null ||
            switchingTask ||
            !onEpisodeOutcomeChange
          }
          options={[
            { value: "success", label: "成功" },
            { value: "fail", label: "失败" },
          ]}
          onChange={onEpisodeOutcomeChange}
        />
      </div>
    </CameraViewToolbar>
  );
}

export interface AnnotationWorkbenchNoticesProps {
  readonly recoveryAvailable: boolean | undefined;
  readonly onRecover: (() => void) | undefined;
  readonly onDiscardRecovery: (() => void) | undefined;
  readonly visibleError: {
    readonly stateChanged: boolean;
    readonly conflict: boolean;
    readonly message: string;
    readonly requestId?: string | null;
  } | null;
  readonly writesBlocked: boolean;
  readonly requiresRefresh: boolean;
  readonly pending: PendingAction;
  readonly onRefresh: (() => void) | undefined;
  readonly reportSuccess: string | null;
  readonly taskStatus: RuntimeAnnotationBundle["task"]["status"];
  readonly isDeleteSubmission?: boolean;
  readonly deleteSubmissionReason?: string;
  readonly submittedBy?: string | null;
  readonly latestNeedsRevisionReview:
    | RuntimeAnnotationBundle["history"]["reviews"][number]
    | undefined;
  readonly resourceErrors: readonly string[];
}

export function AnnotationWorkbenchNotices({
  recoveryAvailable,
  onRecover,
  onDiscardRecovery,
  visibleError,
  writesBlocked,
  requiresRefresh,
  pending,
  onRefresh,
  reportSuccess,
  taskStatus,
  isDeleteSubmission,
  deleteSubmissionReason,
  submittedBy,
  latestNeedsRevisionReview,
  resourceErrors,
}: AnnotationWorkbenchNoticesProps) {
  return (
    <>
      {recoveryAvailable ? (
        <section className={styles.recoveryBanner} role="status">
          <RotateCcw aria-hidden="true" size={15} />
          <span>
            <strong>发现本会话未保存的标注草稿</strong>
            恢复前不会覆盖服务器草稿。
          </span>
          <button type="button" onClick={onRecover}>
            恢复
          </button>
          <button type="button" onClick={onDiscardRecovery}>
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
                  ? writesBlocked
                    ? "并发版本冲突，写操作已暂停"
                    : "任务版本已更新"
                  : "操作未完成"}
            </strong>
            {visibleError.message}
            {visibleError.requestId
              ? `（请求 ID：${visibleError.requestId}）`
              : ""}
          </span>
          {requiresRefresh && onRefresh ? (
            <button
              type="button"
              disabled={pending !== null}
              onClick={onRefresh}
            >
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
      {taskStatus === "SUBMITTED" && isDeleteSubmission ? (
        <section className={styles.deleteReviewBanner} role="status">
          <CircleAlert aria-hidden="true" size={16} />
          <span>
            <strong>删除审核申请</strong>
            <small>
              提交人 {submittedBy ?? "未知"} · 删除原因：
              {deleteSubmissionReason?.trim() || "未填写原因"}
            </small>
            <span>
              审核通过后将删除该 Episode（从标注队列、数据集与导出中移除）；如数据可用请点击“退回（保留数据）”。
            </span>
          </span>
        </section>
      ) : null}
      {taskStatus === "NEEDS_REVISION" && latestNeedsRevisionReview ? (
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
    </>
  );
}
