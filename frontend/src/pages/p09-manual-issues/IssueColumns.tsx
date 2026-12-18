import { Avatar, Button, Dropdown, Tooltip, Typography } from "antd";
import type { MenuProps } from "antd";
import type { ColumnDef } from "@tanstack/react-table";
import { LocateFixed, MoreHorizontal } from "lucide-react";
import { useState } from "react";
import type { ManualIssueListItem } from "../../entities/manual-issue";
import type { AutoQualityProblem } from "../../features/cleaning/api";
import {
  DiscardReportedPackageModal,
  useCanDiscardReportedPackage,
} from "../../features/cleaning/DiscardReportedPackage";
import { DataTraceLink } from "../../features/datasets/components/DataTraceLink";
import { formatMediaDuration } from "../../shared/lib/metric-presentation";
import { ResourceLabel, readableSourceTitle } from "../../shared/lib/resource-labels";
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

function ManualIssueRowActions({
  issue,
  currentReturn,
  canTriageCapability,
  canResolveCapability,
  listFetching,
  changing,
  onSelectIssue,
  onOpenTriage,
  onOpenResolve,
}: {
  issue: ManualIssueListItem;
  currentReturn: string;
  canTriageCapability: boolean;
  canResolveCapability: boolean;
  listFetching: boolean;
  changing: boolean;
  onSelectIssue: (issueId: string) => void;
  onOpenTriage: (issue: ManualIssueListItem) => void;
  onOpenResolve: (issue: ManualIssueListItem) => void;
}) {
  const canDiscard = useCanDiscardReportedPackage(issue);
  const [discardConfirmation, setDiscardConfirmation] = useState<string | null>(null);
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
        known && issue.status.value === "IN_PROGRESS" ? "调整分派" : "分诊与分派",
      disabled: !canTriage || changing,
    },
    {
      key: "resolve",
      label: "标记已完成",
      disabled: !canResolve || changing,
    },
    ...(canDiscard
      ? [
          { type: "divider" as const },
          {
            key: "discard-package",
            label: "丢弃数据包",
            danger: true,
          },
        ]
      : []),
  ];

  return (
    <div className={styles.rowActions}>
      {href ? (
        <Button
          size="small"
          type="primary"
          href={href}
          icon={<LocateFixed aria-hidden="true" size={14} />}
        >
          定位问题片段
        </Button>
      ) : (
        <Button size="small" disabled>
          无法定位
        </Button>
      )}
      <Button size="small" onClick={() => onSelectIssue(issue.id)}>
        查看
      </Button>
      <Dropdown
        menu={{
          items: menuItems,
          onClick: ({ key }) => {
            if (key === "triage") onOpenTriage(issue);
            else if (key === "resolve") onOpenResolve(issue);
            else if (key === "discard-package") {
              setDiscardConfirmation(crypto.randomUUID());
            }
          },
        }}
        trigger={["click"]}
      >
        <Button
          size="small"
          className={styles.moreButton}
          aria-label={`更多操作：${ISSUE_TYPE_LABELS[issue.issueType]}`}
          icon={<MoreHorizontal aria-hidden="true" size={16} />}
        />
      </Dropdown>
      {canDiscard ? (
        <DiscardReportedPackageModal
          issue={issue}
          confirmation={discardConfirmation}
          onClose={() => setDiscardConfirmation(null)}
        />
      ) : null}
    </div>
  );
}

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
      id: "summary",
      header: manualLeaf ? "问题描述与来源" : "问题样本与上下文",
      size: 320,
      cell: ({ row: { original: row } }) => {
        const issue = row.manualIssue;
        const auto = row.autoProblem;
        const durationLabel =
          issue?.durationSec != null
            ? formatMediaDuration({ durationSec: issue.durationSec })
            : formatDuration(row.startNs, row.endNs);
        const episodeLabel = issue
          ? issue.recordingName ??
            readableSourceTitle(issue.sourceFileName) ?? (
              <ResourceLabel
                kind="episode"
                id={issue.source.episodeId}
                datasetId={issue.source.datasetId}
              />
            )
          : auto?.recordingEpisodeId === "episode_full_recording"
            ? "整段 Episode"
            : auto?.recordingEpisodeId ??
              (auto?.sourceEpisodeIndex != null
                ? `Episode ${auto.sourceEpisodeIndex}`
                : "整段录制");
        const primaryTitle = issue
          ? issue.note?.trim() || ISSUE_TYPE_LABELS[issue.issueType]
          : readableSourceTitle(auto?.sourceFileName) ??
            auto?.sourceFileName ??
            row.sourceTitle ??
            "自动质检异常";
        const metaParts = [
          issue?.taskName,
          issue?.robotName,
          typeof episodeLabel === "string" ? episodeLabel : undefined,
          durationLabel,
        ].filter(Boolean);

        return (
          <div className={styles.compositeCell}>
            {issue ? (
              <button
                type="button"
                className={styles.compositeTitleBtn}
                onClick={() => onSelectIssue(row.id)}
                title={typeof primaryTitle === "string" ? primaryTitle : undefined}
              >
                {primaryTitle}
              </button>
            ) : (
              <strong className={styles.compositeTitle}>
                {primaryTitle}
              </strong>
            )}
            <small className={styles.compositeSub}>
              {metaParts.length > 0 ? metaParts.join(" · ") : episodeLabel}
            </small>
          </div>
        );
      },
    },
    {
      id: "state",
      header: "状态 / 级别 / 来源",
      size: 210,
      cell: ({ row }) => (
        <div className={styles.stateCell}>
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
            status={SEVERITY_LABELS[row.original.severity]}
            tone={severityTone(row.original.severity)}
          />
          <StatusTag
            status={DISCOVERY_SOURCE_LABELS[row.original.discoverySource]}
            tone={row.original.kind === "auto" ? "warning" : "info"}
          />
        </div>
      ),
    },
    {
      id: "assignee",
      header: "处理人",
      size: 110,
      meta: { responsive: ["xl"] },
      cell: ({ row }) =>
        row.original.assignee ? (
          <div className={styles.assigneeCell}>
            <Avatar size={24}>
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
      size: 95,
      meta: { responsive: ["xxl"] },
      cell: ({ row }) => (
        <time dateTime={row.original.updatedAt}>
          {formatUpdatedAt(row.original.updatedAt)}
        </time>
      ),
    },
    {
      id: "actions",
      header: "操作",
      size: 220,
      cell: ({ row }) => {
        if (row.original.autoProblem) {
          const problem = row.original.autoProblem;
          const href = autoProblemHref(problem, currentReturn);
          const original = canPreviewOriginal(problem);
          return (
            <div className={styles.rowActions}>
              {original || href ? (
                <Button
                  size="small"
                  type="primary"
                  {...(original
                    ? { onClick: () => openRawProblem(problem) }
                    : { href: href! })}
                  icon={<LocateFixed aria-hidden="true" size={14} />}
                >
                  {problem.progress === "OPEN" ? "查看与处理" : "查看详情"}
                </Button>
              ) : (
                <Tooltip title="该质检记录未关联可预览的原始数据来源或上传会话。">
                  <Button size="small" disabled>
                    暂无原始文件
                  </Button>
                </Tooltip>
              )}
              <DataTraceLink
                identifier={
                  problem.sourceImportId ||
                  problem.sessionId ||
                  problem.rolloutId
                }
              />
            </div>
          );
        }
        const issue = row.original.manualIssue;
        if (!issue) return null;
        return (
          <ManualIssueRowActions
            issue={issue}
            currentReturn={currentReturn}
            canTriageCapability={canTriageCapability}
            canResolveCapability={canResolveCapability}
            listFetching={listFetching}
            changing={changing}
            onSelectIssue={onSelectIssue}
            onOpenTriage={onOpenTriage}
            onOpenResolve={onOpenResolve}
          />
        );
      },
    },
  ];
}
