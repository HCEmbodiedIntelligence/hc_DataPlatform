import { memo, useEffect, useRef, useState } from "react";
import { Alert, Button, Form, Input, Modal, Space } from "antd";
import { CircleAlert, LoaderCircle } from "lucide-react";
import type { ManualIssueType } from "../../../../entities/manual-issue";
import { fetchLogicalSamples } from "../../../../features/datasets/api/logical/logical-data";
import {
  stepToTimelineNs,
  type RuntimeAnnotationBundle,
} from "../../../../features/annotation/runtime/contracts";
import type { DataIssueReportInput } from "../workbench/AnnotationWorkbenchView";
import {
  errorMessage,
  reportPresets,
  stepRange,
  type StepSelection,
} from "../../model/workbench/annotation-workbench-helpers";
import styles from "../../workbench.module.css";

export interface AnnotationReportIssueModalProps {
  readonly open: boolean;
  readonly taskId: string;
  readonly frequencyHz: number;
  readonly logical: RuntimeAnnotationBundle["logical"];
  readonly selection: StepSelection | null;
  readonly streamRef: string | undefined;
  readonly canReportDataIssue: boolean | undefined;
  readonly onReportDataIssue?: (input: DataIssueReportInput) => Promise<void>;
  readonly onPendingChange: (pending: boolean) => void;
  readonly onClose: () => void;
  readonly onSuccess: (message: string) => void;
}

export const AnnotationReportIssueModal = memo(function AnnotationReportIssueModal({
  open,
  taskId,
  frequencyHz,
  logical,
  selection,
  streamRef,
  canReportDataIssue,
  onReportDataIssue,
  onPendingChange,
  onClose,
  onSuccess,
}: AnnotationReportIssueModalProps) {
  const [note, setNote] = useState("");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const inFlightRef = useRef(false);
  const taskIdRef = useRef(taskId);
  taskIdRef.current = taskId;

  useEffect(() => {
    inFlightRef.current = false;
    setNote("");
    setPending(false);
    setError(null);
    onPendingChange(false);
  }, [taskId, onPendingChange]);

  useEffect(() => {
    if (open) {
      setNote("");
      setError(null);
    }
  }, [open]);

  const problem = errorMessage(error);

  const submitDataIssue = async (issueType: ManualIssueType, issueNote: string) => {
    if (
      !onReportDataIssue ||
      !canReportDataIssue ||
      !selection ||
      !streamRef ||
      !issueNote.trim() ||
      inFlightRef.current
    )
      return;
    const submittedTaskId = taskId;
    inFlightRef.current = true;
    setPending(true);
    onPendingChange(true);
    setError(null);
    try {
      const { startStep, endStep } = selection;
      let relativeStartNs = stepToTimelineNs(startStep, frequencyHz);
      let relativeEndNs = stepToTimelineNs(endStep, frequencyHz);
      if (logical) {
        const stream = logical.view.snapshot.streams.find(
          (item) => item.stream_id === streamRef,
        );
        if (!stream?.start_ns || !stream.end_ns)
          throw new Error("当前固定版本缺少所选数据流的时间范围。");
        const signal = new AbortController().signal;
        const boundary = async (step: number) => {
          if (step === stream.sample_count) return stream.end_ns!;
          const [sample] = await fetchLogicalSamples(
            logical.selection,
            logical.view,
            stream,
            step,
            step + 1,
            signal,
          );
          if (sample?.timestamp_ns == null)
            throw new Error("当前数据流缺少所选步骤的时间戳。");
          return sample.timestamp_ns;
        };
        const [start, end] = await Promise.all([
          boundary(startStep),
          boundary(endStep),
        ]);
        relativeStartNs = (BigInt(start) - BigInt(stream.start_ns)).toString();
        relativeEndNs = (BigInt(end) - BigInt(stream.start_ns)).toString();
      }
      if (submittedTaskId !== taskIdRef.current) return;
      await onReportDataIssue({
        streamRef,
        relativeStartNs,
        relativeEndNs,
        issueType,
        severity: "MEDIUM",
        note: issueNote.trim(),
      });
      if (submittedTaskId !== taskIdRef.current) return;
      setNote("");
      onClose();
      onSuccess("已登记为问题数据，可到“问题数据”页面继续分诊和处理。");
    } catch (err) {
      if (submittedTaskId === taskIdRef.current) setError(err);
    } finally {
      inFlightRef.current = false;
      if (submittedTaskId === taskIdRef.current) {
        setPending(false);
        onPendingChange(false);
      }
    }
  };

  return (
    <Modal
      centered
      destroyOnHidden
      footer={null}
      open={open}
      title="报告数据问题"
      onCancel={() => {
        if (!pending) onClose();
      }}
    >
      <Form layout="vertical" onFinish={() => void submitDataIssue("OTHER", note)}>
        <Alert
          className={styles.reportRangeAlert}
          showIcon
          type="info"
          title={
            selection
              ? `异常片段：${selection.startStep}–${selection.endStep} 步（${stepRange(selection.startStep, selection.endStep, frequencyHz)}）`
              : "尚未选择异常片段"
          }
        />
        <p>点击一个问题即可上报所选片段。</p>
        <Space wrap>
          {reportPresets.map((preset) => (
            <Button
              key={preset.label}
              disabled={pending || !streamRef}
              onClick={() => void submitDataIssue(preset.type, preset.label)}
            >
              {preset.label}
            </Button>
          ))}
        </Space>
        {!streamRef && (
          <Alert type="warning" title="当前片段缺少可定位的数据流。" />
        )}
        <Form.Item label="其他问题（可填写说明后上报）">
          <Input.TextArea
            aria-label="问题说明"
            disabled={pending}
            maxLength={8192}
            rows={4}
            showCount
            placeholder="描述预设选项以外的问题"
            value={note}
            onChange={(event) => setNote(event.target.value)}
          />
        </Form.Item>
        {problem ? (
          <Alert
            showIcon
            type="error"
            title="问题数据登记失败"
            description={`${problem.message}${problem.requestId ? `（请求 ID：${problem.requestId}）` : ""}`}
          />
        ) : null}
        <div className={styles.reportModalActions}>
          <button
            disabled={pending}
            type="button"
            onClick={() => onClose()}
          >
            取消
          </button>
          <button
            aria-busy={pending || undefined}
            className={styles.reportSubmitAction}
            disabled={
              pending || !selection || !streamRef || !note.trim()
            }
            type="submit"
          >
            {pending ? (
              <LoaderCircle
                aria-hidden="true"
                className={styles.loadingIcon}
                size={15}
              />
            ) : (
              <CircleAlert aria-hidden="true" size={15} />
            )}
            登记到问题数据
          </button>
        </div>
      </Form>
    </Modal>
  );
});
