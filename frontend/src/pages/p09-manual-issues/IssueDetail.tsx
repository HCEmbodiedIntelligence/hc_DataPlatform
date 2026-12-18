import { Alert, Button, Collapse, Descriptions, Space, Typography } from "antd";
import { LocateFixed } from "lucide-react";
import type { ManualIssue } from "../../entities/manual-issue";
import { DiscardReportedPackage } from "../../features/cleaning/DiscardReportedPackage";
import { DataTraceLink } from "../../features/datasets/components/DataTraceLink";
import { formatTimeRange } from "../../shared/lib/metric-presentation";
import { ResourceLabel } from "../../shared/lib/resource-labels";
import { PageState, StatusTag } from "../../shared/ui";
import {
  DISCOVERY_SOURCE_LABELS,
  ISSUE_TYPE_LABELS,
  SEVERITY_LABELS,
  formatDuration,
  formatUpdatedAt,
  requestId,
  severityTone,
  stateFromError,
  statusLabel,
  statusTone,
  viewerHref,
} from "./issue-helpers";
import styles from "./styles.module.css";

export function IssueDetail({
  issue,
  returnTo,
}: Readonly<{ issue: ManualIssue; returnTo: string }>) {
  const href = viewerHref(issue, returnTo);
  return (
    <Space
      orientation="vertical"
      size="middle"
      className={styles.drawerContent}
    >
      <section className={styles.detailSummary} aria-label="问题摘要">
        <div>
          <Typography.Text type="secondary">
            {ISSUE_TYPE_LABELS[issue.issueType]}
          </Typography.Text>
          <Typography.Title level={3}>
            {issue.note || ISSUE_TYPE_LABELS[issue.issueType]}
          </Typography.Title>
        </div>
        <Space wrap size="small">
          <StatusTag
            status={statusLabel(issue)}
            tone={statusTone(issue)}
            known={issue.status.kind === "known"}
          />
          <StatusTag
            status={`严重程度：${SEVERITY_LABELS[issue.severity]}`}
            tone={severityTone(issue.severity)}
          />
          <StatusTag
            status={DISCOVERY_SOURCE_LABELS[issue.discoverySource]}
            tone="info"
          />
        </Space>
      </section>

      <section className={styles.evidenceCard} aria-label="问题证据">
        <div className={styles.evidenceIcon}>
          <LocateFixed aria-hidden="true" size={20} />
        </div>
        <div>
          <strong>已绑定到具体数据段</strong>
          <span>
            片段时长 {formatDuration(issue.source.startNs, issue.source.endNs)}
          </span>
        </div>
        <DataTraceLink identifier={issue.source.episodeId} />
        <DiscardReportedPackage key={issue.id} issue={issue} />
        {href ? (
          <Button type="primary" href={href}>
            在工作台定位
          </Button>
        ) : (
          <Typography.Text type="warning">来源定位信息不可用</Typography.Text>
        )}
      </section>

      <Descriptions
        className={styles.businessFacts}
        bordered
        column={1}
        size="small"
      >
        <Descriptions.Item label="数据位置">
          数据集 <ResourceLabel kind="dataset" id={issue.source.datasetId} />
          {" · "}采集条目{" "}
          <ResourceLabel
            kind="episode"
            id={issue.source.episodeId}
            datasetId={issue.source.datasetId}
          />
        </Descriptions.Item>
        <Descriptions.Item label="处理人">
          {issue.assignee?.displayName ?? "尚未分派"}
        </Descriptions.Item>
        <Descriptions.Item label="最近更新">
          <time dateTime={issue.updatedAt}>
            {formatUpdatedAt(issue.updatedAt)}
          </time>
        </Descriptions.Item>
      </Descriptions>

      {issue.blockedReasons.map((reason) => (
        <Alert
          key={reason.code}
          type="warning"
          showIcon
          title={reason.code}
          description={reason.message}
        />
      ))}

      <Collapse
        ghost
        className={styles.technicalDetails}
        items={[
          {
            key: "technical",
            label: "技术详情",
            children: (
              <Descriptions bordered column={1} size="small">
                <Descriptions.Item label="问题 ID">
                  <Typography.Text code copyable>
                    {issue.id}
                  </Typography.Text>
                </Descriptions.Item>
                <Descriptions.Item label="数据版本 / 修订 / 通道">
                  <Typography.Text code>
                    {issue.source.versionId}
                  </Typography.Text>{" "}
                  /{" "}
                  <Typography.Text code>
                    {issue.source.revisionId}
                  </Typography.Text>{" "}
                  /{" "}
                  <Typography.Text code>
                    {issue.source.streamId}
                  </Typography.Text>
                </Descriptions.Item>
                <Descriptions.Item label="精确范围">
                  {formatTimeRange(issue.source.startNs, issue.source.endNs)}
                </Descriptions.Item>
                {issue.annotationTaskId ? (
                  <Descriptions.Item label="发现于标注任务">
                    <Typography.Text code copyable>
                      {issue.annotationTaskId}
                    </Typography.Text>
                  </Descriptions.Item>
                ) : null}
              </Descriptions>
            ),
          },
        ]}
      />
    </Space>
  );
}

export function IssueDetailPanel({
  isPending,
  error,
  data,
  returnTo,
  onRetry,
}: Readonly<{
  isPending: boolean;
  error: unknown;
  data: ManualIssue | undefined;
  returnTo: string;
  onRetry: () => void;
}>) {
  if (isPending) return <PageState state="loading" label="问题详情" />;
  if (error) {
    return (
      <PageState
        state={stateFromError(error)}
        label="问题详情"
        requestId={requestId(error)}
        onRetry={onRetry}
      />
    );
  }
  return data ? <IssueDetail issue={data} returnTo={returnTo} /> : null;
}
