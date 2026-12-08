import type { ColumnDef } from "@tanstack/react-table";
import {
  Avatar,
  Button,
  Dropdown,
  Space,
  Tooltip,
  Typography,
  type MenuProps,
} from "antd";
import { LocateFixed, MoreHorizontal } from "lucide-react";
import type { ManualIssueListItem } from "../../entities/manual-issue";
import type { AutoQualityProblem } from "../../features/cleaning/api";
import { DiscardReportedPackage } from "../../features/cleaning/DiscardReportedPackage";
import { DataTraceLink } from "../../features/datasets/episodes/DataTraceLink";
import { ResourceLabel } from "../../shared/lib/resource-labels";
import { StatusTag } from "../../shared/ui";
import {
  DISCOVERY_SOURCE_LABELS,
  ISSUE_TYPE_LABELS,
  type ProblemDataRow,
  SEVERITY_LABELS,
  autoProblemHref,
  formatDuration,
  formatUpdatedAt,
  severityTone,
  statusLabel,
  statusTone,
  viewerHref,
} from "./issue-helpers";
import styles from "./styles.module.css";

export function buildIssueColumns({
  manualLeaf,
  currentReturn,
  canPreviewOriginal,
  openRawProblem,
  canTriageCapability,
  canResolveCapability,
  listFetching,
  changing,
  onSelectIssue,
  onOpenTriage,
  onOpenResolve,
}: Readonly<{
  manualLeaf: boolean;
  currentReturn: string;
  canPreviewOriginal: (problem: AutoQualityProblem) => boolean;
  openRawProblem: (problem: AutoQualityProblem | null) => void;
  canTriageCapability: boolean;
  canResolveCapability: boolean;
  listFetching: boolean;
  changing: boolean;
  onSelectIssue: (issueId: string) => void;
  onOpenTriage: (issue: ManualIssueListItem) => void;
  onOpenResolve: (issue: ManualIssueListItem) => void;
}>): ColumnDef<ProblemDataRow, unknown>[] {
  return [
    {
      id: "episode",
      header: "Episode / 录制",
      size: 170,
      cell: ({ row: { original: row } }) =>
        row.manualIssue ? (
          <button
            className={styles.textButton}
            onClick={() => onSelectIssue(row.id)}
          >
            <ResourceLabel
              kind="episode"
              id={row.manualIssue.source.episodeId}
              datasetId={row.manualIssue.source.datasetId}
            />
          </button>
        ) : (
          <span>
            {row.autoProblem?.recordingEpisodeId === "episode_full_recording"
              ? "整段 Episode"
              : (row.autoProblem?.recordingEpisodeId ??
                (row.autoProblem?.sourceEpisodeIndex != null
                  ? `Episode ${row.autoProblem.sourceEpisodeIndex}`
                  : "整段录制"))}
          </span>
        ),
    },
    {
      id: "source",
      header: manualLeaf ? "上报说明" : "原始文件",
      size: 270,
      cell: ({ row: { original: row } }) => (
        <span
          className={styles.filename}
          title={
            row.manualIssue?.note ||
            row.autoProblem?.sourceFileName ||
            row.sourceTitle
          }
        >
          {row.manualIssue?.note ||
            (row.autoProblem?.sourceFileName ??
              (row.manualIssue ? (
                <ResourceLabel
                  kind="dataset"
                  id={row.manualIssue.source.datasetId}
                />
              ) : row.autoProblem?.sourceImportId ? (
                "查看原始文件清单"
              ) : (
                "文件名未记录"
              )))}
        </span>
      ),
    },
    {
      id: "range",
      header: "问题时长",
      size: 165,
      cell: ({ row }) => (
        <div className={styles.rangeCell}>
          {formatDuration(row.original.startNs, row.original.endNs)}
        </div>
      ),
    },
    {
      id: "state",
      header: "优先级与进度",
      size: 155,
      cell: ({ row }) => (
        <Space wrap size={4} className={styles.stateCell}>
          <StatusTag
            status={
              row.original.autoProblem?.discarded
                ? "已丢弃"
                : statusLabel(row.original)
            }
            tone={statusTone(row.original)}
            known={row.original.status.kind === "known"}
          />
          <StatusTag
            status={`严重程度：${SEVERITY_LABELS[row.original.severity]}`}
            tone={severityTone(row.original.severity)}
          />
          <StatusTag
            status={DISCOVERY_SOURCE_LABELS[row.original.discoverySource]}
            tone={row.original.kind === "auto" ? "warning" : "info"}
          />
        </Space>
      ),
    },
    {
      id: "assignee",
      header: "处理人",
      size: 140,
      meta: { responsive: ["xl"] },
      cell: ({ row }) =>
        row.original.assignee ? (
          <div className={styles.assigneeCell}>
            <Avatar size={28}>
              {row.original.assignee.displayName.trim().slice(0, 1)}
            </Avatar>
            <span>{row.original.assignee.displayName}</span>
          </div>
        ) : (
          <Typography.Text type="secondary">尚未分派</Typography.Text>
        ),
    },
    {
      id: "updatedAt",
      header: "最近更新",
      size: 120,
      meta: { responsive: ["xxl"] },
      cell: ({ row }) => (
        <time dateTime={row.original.updatedAt}>
          {formatUpdatedAt(row.original.updatedAt)}
        </time>
      ),
    },
    {
      id: "actions",
      header: "下一步",
      size: 230,
      cell: ({ row }) => {
        if (row.original.autoProblem) {
          const problem = row.original.autoProblem;
          const href = autoProblemHref(problem, currentReturn);
          const original = canPreviewOriginal(problem);
          return (
            <Space>
              {original || href ? (
                <Button
                  type="primary"
                  {...(original
                    ? { onClick: () => openRawProblem(problem) }
                    : { href: href! })}
                  icon={<LocateFixed aria-hidden="true" size={16} />}
                >
                  {problem.progress === "OPEN" ? "查看与处理" : "查看详情"}
                </Button>
              ) : (
                <Tooltip title="该质检记录未关联可预览的原始数据来源或上传会话。">
                  <Button disabled>Raw 入口不可用</Button>
                </Tooltip>
              )}
              <DataTraceLink
                identifier={
                  problem.sourceImportId ||
                  problem.sessionId ||
                  problem.rolloutId
                }
              />
            </Space>
          );
        }
        const issue = row.original.manualIssue;
        if (!issue) return null;
        const known = issue.status.kind === "known";
        const mutable =
          known &&
          issue.status.value !== "RESOLVED" &&
          issue.status.value !== "DISCARDED";
        const href = viewerHref(issue, currentReturn);
        const canTriage =
          mutable &&
          canTriageCapability &&
          issue.allowedActions.includes("TRIAGE") &&
          !listFetching;
        const canResolve =
          mutable &&
          canResolveCapability &&
          issue.allowedActions.includes("RESOLVE") &&
          !listFetching;
        const menuItems: MenuProps["items"] = [
          {
            key: "triage",
            label:
              known && issue.status.value === "IN_PROGRESS"
                ? "调整分派"
                : "分诊与分派",
            disabled: !canTriage || changing,
          },
          { type: "divider" },
          {
            key: "resolve",
            label: "标记已完成",
            danger: true,
            disabled: !canResolve || changing,
          },
        ];

        return (
          <Space size="small" className={styles.rowActions}>
            <Button onClick={() => onSelectIssue(issue.id)}>查看上报</Button>
            <DiscardReportedPackage key={issue.id} issue={issue} />
            {href ? (
              <Button
                type="primary"
                href={href}
                icon={<LocateFixed aria-hidden="true" size={16} />}
              >
                定位问题片段
              </Button>
            ) : (
              <Button disabled>无法定位</Button>
            )}
            <Dropdown
              menu={{
                items: menuItems,
                onClick: ({ key }) => {
                  if (key === "triage") onOpenTriage(issue);
                  else if (key === "resolve") onOpenResolve(issue);
                },
              }}
              trigger={["click"]}
            >
              <Button
                className={styles.moreButton}
                aria-label={`更多操作：${ISSUE_TYPE_LABELS[issue.issueType]}`}
                icon={<MoreHorizontal aria-hidden="true" size={18} />}
              />
            </Dropdown>
          </Space>
        );
      },
    },
  ];
}
