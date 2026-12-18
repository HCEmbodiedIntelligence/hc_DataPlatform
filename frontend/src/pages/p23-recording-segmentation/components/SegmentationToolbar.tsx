import { Alert, Button, Tag, Tooltip } from "antd";
import {
  ArrowLeft,
  CheckCircle2,
  Keyboard,
  Plus,
  Save,
  Scissors,
  Split,
  X,
} from "lucide-react";
import type { ReactNode } from "react";
import { Link } from "react-router-dom";
import { qualityReasonLabels, qualityRuleLabels } from "../../../features/quality/labels";
import { ProblemProcessingButton } from "../../../features/quality/ProblemProcessingButton";
import { RecordingQualityReview } from "../../../features/quality/RecordingQualityReview";
import { StatusTag } from "../../../shared/ui/state/StatusTag";
import type {
  ContinuousRecording,
  RecordingGateway,
  RecordingScope,
} from "../model/api";

type RecordingDetailEnvelope = Awaited<ReturnType<RecordingGateway["detail"]>>;
type SliceRevision = NonNullable<RecordingDetailEnvelope["current_slice_revision"]>;
import { formatTimecode, type EditableSlice } from "../model/model";
import { recordingFileName } from "../model/presentation";
import styles from "../styles.module.css";

export function SegmentationHeaderToolbar({
  scope,
  recordingId,
  recording,
  detailData,
  revision,
  previewOnly,
  hasCameraStreams,
  canReadUpload,
  canManage,
  canReadDataset,
  dirty,
  readOnly,
  issuesCount,
  needsHumanReview,
  finalizeAllowed,
  canReuse,
  slicesCount,
  qualityLabel,
  report,
  code,
  finalizedNoticeClosed,
  savePending,
  finalizePending,
  retryPending,
  hasRetryQuality,
  diagnosticPanel,
  onLeaveToList,
  onOpenOriginalFiles,
  onSaveDraft,
  onFinalizeConfirm,
  onRetryQuality,
  onCloseFinalizedNotice,
}: Readonly<{
  scope: RecordingScope;
  recordingId: string;
  recording: ContinuousRecording;
  detailData: RecordingDetailEnvelope | undefined;
  revision: SliceRevision | null;
  previewOnly: boolean;
  hasCameraStreams: boolean;
  canReadUpload: boolean;
  canManage: boolean;
  canReadDataset: boolean;
  dirty: boolean;
  readOnly: boolean;
  issuesCount: number;
  needsHumanReview: boolean;
  finalizeAllowed: boolean;
  canReuse: boolean;
  slicesCount: number;
  qualityLabel: string | null;
  report: string | undefined;
  code: string | null | undefined;
  finalizedNoticeClosed: boolean;
  savePending: boolean;
  finalizePending: boolean;
  retryPending: boolean;
  hasRetryQuality: boolean;
  diagnosticPanel: ReactNode;
  onLeaveToList: () => void;
  onOpenOriginalFiles: () => void;
  onSaveDraft: () => void;
  onFinalizeConfirm: (slicesCount: number) => void;
  onRetryQuality: () => void;
  onCloseFinalizedNotice: () => void;
}>) {
  return (
    <div className={styles.sharedWorkbenchToolbar}>
      {diagnosticPanel}
      <div className={styles.headerIdentity}>
        <Button
          type="text"
          icon={<ArrowLeft size={17} />}
          onClick={onLeaveToList}
          aria-label="返回录制列表"
        />
        <div>
          <nav aria-label="面包屑">
            <Link
              to="/recordings"
              onClick={(event) => {
                event.preventDefault();
                onLeaveToList();
              }}
            >
              录制切片
            </Link>
            <span>/</span>
            <span aria-current="page" title={recordingFileName(recording)}>
              {recording.source_file_name ?? recordingFileName(recording)}
            </span>
          </nav>
          <p>
            {hasCameraStreams
              ? "视频、关节角、时间轴与 URDF 使用同一录制时钟。"
              : "按声明的关节状态时钟切片；曲线保留缺失区间，原始文件可追溯。"}
          </p>
        </div>
      </div>
      <div className={styles.headerActions}>
        {canReadUpload && (
          <Button onClick={onOpenOriginalFiles}>原始文件</Button>
        )}
        {previewOnly &&
          report &&
          code &&
          recording.quality_summary?.report_id !== "recording_qc_" + report && (
            <ProblemProcessingButton
              key={report}
              scope={scope}
              recordingId={recordingId}
              digest={report}
              canManage={canManage}
              canReadDataset={canReadDataset}
            />
          )}
        {previewOnly ? (
          <Tag>只读预览</Tag>
        ) : (
          <>
            {dirty ? (
              <Tag color="warning">有未保存修改</Tag>
            ) : (
              <Tag color="default">
                {recording.current_revision
                  ? `已保存 r${recording.current_revision}`
                  : "尚未保存"}
              </Tag>
            )}
            <Button
              icon={<Save size={16} />}
              disabled={readOnly || finalizePending || issuesCount > 0}
              loading={savePending}
              onClick={onSaveDraft}
            >
              {needsHumanReview ? "确认并保存人工草稿" : "保存草稿"}
            </Button>
            <Tooltip
              title={
                !finalizeAllowed
                  ? "请先确认模型建议并修复边界问题"
                  : undefined
              }
            >
              <Button
                type="primary"
                icon={<CheckCircle2 size={16} />}
                disabled={!finalizeAllowed}
                loading={finalizePending}
                onClick={() => onFinalizeConfirm(slicesCount)}
              >
                {canReuse ? "沿用上次切片并继续入库" : "提交成片"}
              </Button>
            </Tooltip>
          </>
        )}
      </div>
      {recording.status === "QC_FAILED" &&
      recording.quality_summary &&
      detailData ? (
        <RecordingQualityReview
          key={recording.recording_id + recording.quality_summary.report_id}
          scope={scope}
          detail={detailData}
        />
      ) : qualityLabel ? (
        <Alert
          type={
            recording.status === "QC_FAILED" || recording.status === "QC_ERROR"
              ? "error"
              : "info"
          }
          showIcon
          title={qualityLabel}
          description={
            <>
              上传完成后自动检查整段录制，通过后才能切片。
              {recording.quality_summary?.finding_codes?.length ? (
                <div>
                  检查结果：
                  {recording.quality_summary.finding_codes
                    .map(
                      (c) => qualityRuleLabels[c] ?? qualityReasonLabels[c] ?? c,
                    )
                    .join("、")}
                </div>
              ) : null}
              {recording.quality_error_code ? (
                <div>
                  执行错误：
                  {qualityReasonLabels[recording.quality_error_code] ??
                    recording.quality_error_code}
                </div>
              ) : null}
            </>
          }
          action={
            canManage &&
            hasRetryQuality &&
            ["QC_FAILED", "QC_ERROR"].includes(recording.status) ? (
              <Button
                size="small"
                loading={retryPending}
                onClick={onRetryQuality}
              >
                重新质检
              </Button>
            ) : undefined
          }
        />
      ) : !previewOnly &&
        recording.status === "SLICED" &&
        !finalizedNoticeClosed ? (
        <div className={styles.finalizedNotice} role="status">
          <CheckCircle2 size={15} aria-hidden="true" />
          <span>
            {revision?.reused_from ? "已沿用上次确认的切片" : "切片已最终提交"}
          </span>
          <span className={styles.finalizedNoticeDetail}>
            · 已生成 Episode，区间只读
          </span>
          <Button
            type="text"
            size="small"
            aria-label="关闭提交提示"
            icon={<X size={14} />}
            onClick={onCloseFinalizedNotice}
          />
        </div>
      ) : recording.status !== "SLICED" && !canManage ? (
        <Alert
          type="info"
          showIcon
          message="当前为只读模式"
          description="需要数据上传管理或标注编辑权限才能修改并提交切片。"
        />
      ) : null}
    </div>
  );
}

export function SegmentationTimelineControls({
  slicesCount,
  selectedId,
  readOnly,
  dirty,
  issuesCount,
  markInNs,
  onNewSliceMode,
  onSetMarkIn,
  onAddSlice,
  onClearMarkIn,
  onSplitSelected,
}: Readonly<{
  slicesCount: number;
  selectedId: string | null;
  readOnly: boolean;
  dirty: boolean;
  issuesCount: number;
  markInNs: number | null;
  onNewSliceMode: () => void;
  onSetMarkIn: () => void;
  onAddSlice: () => void;
  onClearMarkIn: () => void;
  onSplitSelected: () => void;
}>) {
  return (
    <div className={styles.sharedTimelineTools}>
      <div className={styles.markControls}>
        <span className={styles.episodeSummary}>
          <Scissors size={15} aria-hidden="true" />
          <strong>Episode</strong>
          <Tag>{slicesCount}</Tag>
        </span>
        <Button size="small" disabled={readOnly} onClick={onNewSliceMode}>
          新增 Episode
        </Button>
        <Button size="small" disabled={readOnly} onClick={onSetMarkIn}>
          设为入点 <kbd>I</kbd>
        </Button>
        <Button
          size="small"
          type="primary"
          icon={<Plus size={16} />}
          disabled={readOnly}
          onClick={onAddSlice}
        >
          {markInNs === null ? "开始标记" : "设为出点并添加"} <kbd>O</kbd>
        </Button>
        {markInNs !== null ? (
          <span>
            入点 {formatTimecode(markInNs)}{" "}
            <Button size="small" type="link" onClick={onClearMarkIn}>
              取消
            </Button>
          </span>
        ) : null}
      </div>

      <Button
        size="small"
        icon={<Split size={14} />}
        disabled={readOnly || !selectedId}
        onClick={onSplitSelected}
      >
        播放头拆分
      </Button>
      <StatusTag
        status={issuesCount ? "INVALID" : dirty ? "DIRTY" : "VALID"}
        label={
          issuesCount
            ? `${issuesCount} 个边界问题`
            : dirty
              ? "待保存"
              : "边界有效"
        }
        tone={issuesCount ? "danger" : dirty ? "warning" : "success"}
      />
      <Tooltip title="拖拽创建或调整 Episode；I 设入点，O 设出点并添加，空格播放或暂停">
        <Button
          size="small"
          type="text"
          aria-label="切片快捷键"
          icon={<Keyboard size={16} />}
        />
      </Tooltip>
    </div>
  );
}
