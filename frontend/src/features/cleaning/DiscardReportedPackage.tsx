import { useState } from "react";
import { Alert, Button, Modal } from "antd";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import type { ManualIssue, ManualIssueListItem } from "../../entities/manual-issue";
import { request } from "../../shared/api/http-client";
import { useCapabilities } from "../../shared/auth/use-capabilities";

export function useCanDiscardReportedPackage(issue: ManualIssue | ManualIssueListItem): boolean {
  const caps = useCapabilities();
  return (
    issue.status.kind === "known" &&
    ["OPEN", "IN_PROGRESS"].includes(issue.status.value) &&
    caps.has("manual_issue.triage") &&
    caps.has("quality.discard")
  );
}

export function DiscardReportedPackageModal({
  issue,
  confirmation,
  onClose,
}: {
  issue: ManualIssue | ManualIssueListItem;
  confirmation: string | null;
  onClose: () => void;
}) {
  const client = useQueryClient();
  const discard = useMutation({
    mutationFn: () =>
      request<void>({
        method: "POST",
        path: `/projects/${encodeURIComponent(issue.scope.projectId)}/regions/${encodeURIComponent(issue.scope.regionCode)}/manual-issues/${encodeURIComponent(issue.id)}:discard-package`,
        scope: issue.scope,
        ifMatch: issue.etag,
        idempotencyKey: confirmation!,
      }),
    onSuccess: () => {
      onClose();
      for (const key of [
        "manual-issues",
        "dashboard",
        "quality-problems",
        "annotation",
        "capture-progress",
        "episode-delivery",
      ]) {
        void client.invalidateQueries({ queryKey: [key] });
      }
    },
  });
  return (
    <Modal
      title="丢弃这条上报对应的数据包？"
      open={confirmation !== null}
      okText="确认丢弃数据包"
      cancelText="取消"
      okButtonProps={{ danger: true }}
      confirmLoading={discard.isPending}
      closable={!discard.isPending}
      onCancel={() => {
        if (!discard.isPending) onClose();
      }}
      onOk={() => {
        if (!discard.isPending) discard.mutate();
      }}
    >
      <p>{issue.note}</p>
      <p>条目 {issue.source.episodeId}</p>
      <p>确认后，整份数据包将从后续训练数据和导出中移除，原始录制和上报记录会保留。</p>
      {discard.isError && (
        <Alert type="error" title="丢弃失败" description={discard.error.message} />
      )}
    </Modal>
  );
}

export function DiscardReportedPackage({
  issue,
}: {
  issue: ManualIssue | ManualIssueListItem;
}) {
  const canDiscard = useCanDiscardReportedPackage(issue);
  const [confirmation, confirm] = useState<string | null>(null);
  if (!canDiscard) return null;
  return (
    <>
      <Button danger onClick={() => confirm(crypto.randomUUID())}>
        丢弃数据包
      </Button>
      <DiscardReportedPackageModal
        issue={issue}
        confirmation={confirmation}
        onClose={() => confirm(null)}
      />
    </>
  );
}
