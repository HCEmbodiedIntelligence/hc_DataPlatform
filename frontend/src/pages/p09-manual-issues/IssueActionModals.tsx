import { Alert, Button, Form, Input, Modal, Select, Space, Typography } from "antd";
import type { ManualIssueSeverity } from "../../entities/manual-issue";
import {
  useResolveManualIssue,
  useTriageManualIssue,
} from "../../features/cleaning/api";
import { isDomainError } from "../../shared/api/domain-error";
import { ResourceLabel } from "../../shared/lib/resource-labels";
import {
  type DialogState,
  ISSUE_TYPE_LABELS,
  SEVERITY_LABELS,
  mutationKey,
} from "./issue-helpers";
import styles from "./styles.module.css";

export function IssueActionModals({
  dialog,
  setDialog,
  severity,
  setSeverity,
  assigneeId,
  setAssigneeId,
  reason,
  setReason,
  resolutionVersionId,
  setResolutionVersionId,
  resolutionNote,
  setResolutionNote,
  assignees,
  triage,
  resolve,
}: Readonly<{
  dialog: DialogState;
  setDialog: (next: DialogState) => void;
  severity: ManualIssueSeverity;
  setSeverity: (next: ManualIssueSeverity) => void;
  assigneeId: string;
  setAssigneeId: (next: string) => void;
  reason: string;
  setReason: (next: string) => void;
  resolutionVersionId: string;
  setResolutionVersionId: (next: string) => void;
  resolutionNote: string;
  setResolutionNote: (next: string) => void;
  assignees: readonly { readonly id: string; readonly display_name: string }[];
  triage: ReturnType<typeof useTriageManualIssue>;
  resolve: ReturnType<typeof useResolveManualIssue>;
}>) {
  return (
    <>
      <Modal
        open={dialog?.kind === "triage"}
        title="分诊问题数据"
        footer={null}
        destroyOnHidden
        onCancel={() => {
          if (!triage.isPending) setDialog(null);
        }}
      >
        {dialog?.kind === "triage" ? (
          <Form
            layout="vertical"
            onFinish={() => {
              const returningToTriage =
                dialog.issue.status.kind === "known" &&
                dialog.issue.status.value === "IN_PROGRESS";
              triage.mutate(
                {
                  manualIssueId: dialog.issue.id,
                  expectedVersion: dialog.issue.etag,
                  idempotencyKey: mutationKey(),
                  targetStatus: returningToTriage ? "OPEN" : "IN_PROGRESS",
                  severity,
                  assigneeId: returningToTriage ? null : assigneeId || null,
                  reason,
                },
                { onSuccess: () => setDialog(null) },
              );
            }}
          >
            <Typography.Paragraph>
              <strong>{ISSUE_TYPE_LABELS[dialog.issue.issueType]}</strong> ·{" "}
              <ResourceLabel
                kind="episode"
                id={dialog.issue.source.episodeId}
                datasetId={dialog.issue.source.datasetId}
              />
            </Typography.Paragraph>
            <Form.Item label="严重程度">
              <Select
                aria-label="严重程度"
                value={severity}
                onChange={setSeverity}
                options={(["LOW", "MEDIUM", "HIGH", "CRITICAL"] as const).map(
                  (value) => ({ value, label: SEVERITY_LABELS[value] }),
                )}
              />
            </Form.Item>
            {dialog.issue.status.kind === "known" &&
            dialog.issue.status.value === "IN_PROGRESS" ? null : (
              <Form.Item label="处理人" required>
                <Select
                  showSearch
                  optionFilterProp="label"
                  aria-label="处理人"
                  value={assigneeId || undefined}
                  onChange={setAssigneeId}
                  placeholder="选择处理人"
                  options={assignees.map((assignee) => ({
                    value: assignee.id,
                    label: assignee.display_name,
                  }))}
                />
              </Form.Item>
            )}
            <Form.Item
              label={
                dialog.issue.status.kind === "known" &&
                dialog.issue.status.value === "IN_PROGRESS"
                  ? "退回待分诊的原因"
                  : "分诊说明"
              }
              required
            >
              <Input.TextArea
                aria-label={
                  dialog.issue.status.kind === "known" &&
                  dialog.issue.status.value === "IN_PROGRESS"
                    ? "退回待分诊的原因"
                    : "分诊说明"
                }
                rows={4}
                value={reason}
                onChange={(event) => setReason(event.target.value)}
              />
            </Form.Item>
            {triage.error ? (
              <Alert
                type="error"
                showIcon
                title={
                  isDomainError(triage.error)
                    ? triage.error.message
                    : "分诊失败；输入已保留。"
                }
              />
            ) : null}
            <Space className={styles.modalActions}>
              <Button
                disabled={triage.isPending}
                onClick={() => setDialog(null)}
              >
                取消
              </Button>
              <Button
                type="primary"
                htmlType="submit"
                loading={triage.isPending}
                disabled={
                  !reason.trim() ||
                  (dialog.issue.status.kind === "known" &&
                    dialog.issue.status.value !== "IN_PROGRESS" &&
                    !assigneeId)
                }
              >
                确认
              </Button>
            </Space>
          </Form>
        ) : null}
      </Modal>

      <Modal
        open={dialog?.kind === "resolve"}
        title="标记问题已完成"
        footer={null}
        destroyOnHidden
        onCancel={() => {
          if (!resolve.isPending) setDialog(null);
        }}
      >
        {dialog?.kind === "resolve" ? (
          <Form
            layout="vertical"
            onFinish={() => {
              resolve.mutate(
                {
                  manualIssueId: dialog.issue.id,
                  expectedVersion: dialog.issue.etag,
                  idempotencyKey: mutationKey(),
                  resolutionVersionId,
                  resolutionNote,
                },
                { onSuccess: () => setDialog(null) },
              );
            }}
          >
            <Typography.Paragraph>
              <strong>{ISSUE_TYPE_LABELS[dialog.issue.issueType]}</strong> ·
              只有关联了经审核的解决结果后才能完成问题。
            </Typography.Paragraph>
            <Form.Item
              label="解决结果版本 ID"
              help="填写清洗审核通过后生成的精确数据版本。"
              required
            >
              <Input
                aria-label="解决结果版本 ID"
                value={resolutionVersionId}
                onChange={(event) => setResolutionVersionId(event.target.value)}
              />
            </Form.Item>
            <Form.Item label="解决说明" required>
              <Input.TextArea
                aria-label="解决说明"
                rows={4}
                value={resolutionNote}
                onChange={(event) => setResolutionNote(event.target.value)}
              />
            </Form.Item>
            {resolve.error ? (
              <Alert
                type="error"
                showIcon
                title={
                  isDomainError(resolve.error)
                    ? resolve.error.message
                    : "提交失败；输入已保留。"
                }
              />
            ) : null}
            <Space className={styles.modalActions}>
              <Button
                disabled={resolve.isPending}
                onClick={() => setDialog(null)}
              >
                取消
              </Button>
              <Button
                type="primary"
                htmlType="submit"
                loading={resolve.isPending}
                disabled={!resolutionVersionId.trim() || !resolutionNote.trim()}
              >
                确认完成
              </Button>
            </Space>
          </Form>
        ) : null}
      </Modal>
    </>
  );
}
