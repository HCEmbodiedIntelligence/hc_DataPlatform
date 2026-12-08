import { Input, Select } from "antd";
import {
  CheckCircle2,
  CircleDotDashed,
  ListChecks,
  Wrench,
} from "lucide-react";
import { useEffect, useRef, useState } from "react";
import type { ManualIssueSeverity } from "../../entities/manual-issue";
import type { AutoQualityProblem } from "../../features/cleaning/api";
import { manualIssuesQueryCodec } from "../../features/cleaning/routing";
import { FilterToolbar, PageState } from "../../shared/ui";
import { TimeRangeFilter } from "../../shared/ui/TimeRangeFilter";
import {
  SEVERITY_LABELS,
  type WorkView,
  countPackages,
  requestId,
  stateFromError,
} from "./issue-helpers";
import styles from "./styles.module.css";

type SearchState = ReturnType<typeof manualIssuesQueryCodec.parse>;
type UpdateFn = (
  changes: Parameters<typeof manualIssuesQueryCodec.withChanges>[1],
) => void;

function IssueSearchField({
  value,
  onCommit,
}: {
  value: string;
  onCommit: (value: string) => void;
}) {
  const [draft, setDraft] = useState(value);
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  useEffect(() => {
    setDraft(value);
    return () => clearTimeout(timer.current);
  }, [value]);
  return (
    <Input
      allowClear
      value={draft}
      placeholder="原始文件名 / 问题类型 / 说明"
      onChange={(event) => {
        const next = event.target.value;
        setDraft(next);
        clearTimeout(timer.current);
        timer.current = setTimeout(() => onCommit(next), 250);
      }}
    />
  );
}

export function IssueSummaryNav({
  summaryError,
  onRetrySummary,
  currentView,
  summaryCounts,
  summaryAutoProblems,
  countWithAutomatic,
  onSelectView,
}: Readonly<{
  summaryError: unknown;
  onRetrySummary: () => void;
  currentView: WorkView | null;
  summaryCounts:
    | {
        readonly total: string;
        readonly open: string;
        readonly inProgress: string;
        readonly resolved: string;
      }
    | undefined;
  summaryAutoProblems: readonly AutoQualityProblem[];
  countWithAutomatic: (
    value: string | undefined,
    automaticCount: number,
  ) => string | number | undefined;
  onSelectView: (view: WorkView) => void;
}>) {
  if (summaryError) {
    return (
      <PageState
        state={stateFromError(summaryError)}
        label="问题统计"
        requestId={requestId(summaryError)}
        onRetry={onRetrySummary}
      />
    );
  }

  const discardedManual = summaryCounts
    ? (
        BigInt(summaryCounts.total) -
        BigInt(summaryCounts.open) -
        BigInt(summaryCounts.inProgress) -
        BigInt(summaryCounts.resolved)
      ).toString()
    : undefined;

  const views = [
    {
      key: "untriaged" as const,
      label: "待分诊",
      description: "等待确认与分派",
      count: countWithAutomatic(
        summaryCounts?.open,
        countPackages(summaryAutoProblems, "OPEN"),
      ),
      icon: CircleDotDashed,
    },
    {
      key: "working" as const,
      label: "处理中",
      description: "清洗或补充证据",
      count: countWithAutomatic(
        summaryCounts?.inProgress,
        countPackages(summaryAutoProblems, "IN_PROGRESS"),
      ),
      icon: Wrench,
    },
    {
      key: "resolved" as const,
      label: "已完成",
      description: "问题已处理完成",
      count: countWithAutomatic(
        summaryCounts?.resolved,
        countPackages(summaryAutoProblems, "RESOLVED"),
      ),
      icon: CheckCircle2,
    },
    {
      key: "discarded" as const,
      label: "已丢弃",
      description: "保留原始数据",
      count: countWithAutomatic(
        discardedManual,
        countPackages(summaryAutoProblems, "DISCARDED"),
      ),
      icon: ListChecks,
    },
    {
      key: "all" as const,
      label: "全部问题",
      description: "完整问题记录",
      count: countWithAutomatic(
        summaryCounts?.total,
        countPackages(summaryAutoProblems),
      ),
      icon: ListChecks,
    },
  ];

  return (
    <div className={styles.summaryStack}>
      <nav className={styles.workViews} aria-label="问题工作视图">
        {views.map((view) => {
          const Icon = view.icon;
          return (
            <button
              key={view.key}
              type="button"
              className={styles.workView}
              data-active={currentView === view.key || undefined}
              aria-pressed={currentView === view.key}
              onClick={() => onSelectView(view.key)}
            >
              <span className={styles.workViewIcon}>
                <Icon aria-hidden="true" size={18} />
              </span>
              <span className={styles.workViewCopy}>
                <strong>{view.label}</strong>
                <small>{view.description}</small>
              </span>
              {view.count !== undefined ? <b>{view.count}</b> : null}
            </button>
          );
        })}
      </nav>
    </div>
  );
}

export function IssueFiltersBar({
  search,
  filtered,
  assignees,
  onReset,
  onUpdate,
  onCommitSearch,
}: Readonly<{
  search: SearchState;
  filtered: boolean;
  assignees: readonly { readonly id: string; readonly display_name: string }[];
  onReset: () => void;
  onUpdate: UpdateFn;
  onCommitSearch: (value: string) => void;
}>) {
  return (
    <FilterToolbar
      label="问题数据筛选"
      onReset={filtered ? onReset : undefined}
      disabled={false}
    >
      <div className={styles.filterField}>
        更新时间
        <TimeRangeFilter
          label="问题更新时间"
          range={search.timeRange}
          onChange={(timeRange) => onUpdate({ timeRange, issueId: undefined })}
        />
      </div>
      <label className={styles.filterField}>
        搜索
        <IssueSearchField value={search.q ?? ""} onCommit={onCommitSearch} />
      </label>
      <label className={styles.filterField}>
        进度
        <Select
          value={search.status?.length === 1 ? search.status[0] : ""}
          onChange={(value) =>
            onUpdate({
              discarded: false,
              status: value
                ? [value as "OPEN" | "IN_PROGRESS" | "RESOLVED"]
                : undefined,
            })
          }
          options={[
            { value: "", label: "全部进度" },
            { value: "OPEN", label: "待分诊" },
            { value: "IN_PROGRESS", label: "处理中" },
            { value: "RESOLVED", label: "已完成" },
          ]}
        />
      </label>
      <label className={styles.filterField}>
        严重程度
        <Select
          value={search.severity?.length === 1 ? search.severity[0] : ""}
          onChange={(value) =>
            onUpdate({
              severity: value ? [value as ManualIssueSeverity] : undefined,
            })
          }
          options={[
            { value: "", label: "全部级别" },
            ...(["CRITICAL", "HIGH", "MEDIUM", "LOW"] as const).map((value) => ({
              value,
              label: SEVERITY_LABELS[value],
            })),
          ]}
        />
      </label>
      <label className={styles.filterField}>
        发现来源
        <Select
          value={
            search.discoverySource?.length === 1
              ? search.discoverySource[0]
              : ""
          }
          onChange={(value) =>
            onUpdate({
              discoverySource: value
                ? [
                    value as
                      | "AUTO_QC"
                      | "DATA_VIEWER"
                      | "ANNOTATOR"
                      | "REVIEWER",
                  ]
                : undefined,
            })
          }
          options={[
            { value: "", label: "全部来源" },
            { value: "AUTO_QC", label: "自动质检" },
            { value: "DATA_VIEWER", label: "数据查看" },
            { value: "ANNOTATOR", label: "标注员上报" },
            { value: "REVIEWER", label: "审核员上报" },
          ]}
        />
      </label>
      <label className={styles.filterField}>
        处理人
        <Select
          showSearch
          optionFilterProp="label"
          value={search.assigneeId ?? ""}
          onChange={(value) => onUpdate({ assigneeId: value || undefined })}
          options={[
            { value: "", label: "全部人员" },
            ...assignees.map((assignee) => ({
              value: assignee.id,
              label: assignee.display_name,
            })),
          ]}
        />
      </label>
      <label className={styles.filterField}>
        排序
        <Select
          value={search.sort}
          onChange={(value) => onUpdate({ sort: value })}
          options={[
            { value: "updatedAtDesc", label: "最近更新" },
            { value: "updatedAtAsc", label: "最早更新" },
            { value: "severityDesc", label: "严重程度从高到低" },
            { value: "createdAtDesc", label: "最近创建" },
          ]}
        />
      </label>
      <label className={styles.filterField}>
        每页数量
        <Select
          value={search.limit}
          onChange={(value) => onUpdate({ limit: value })}
          options={([20, 50, 100] as const).map((value) => ({
            value,
            label: `${value} 条`,
          }))}
        />
      </label>
    </FilterToolbar>
  );
}
