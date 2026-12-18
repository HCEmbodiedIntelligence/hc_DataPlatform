import { Button, Input, Popover, Select } from "antd";
import { RotateCcw, SlidersHorizontal } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import type { ManualIssueSeverity } from "../../entities/manual-issue";
import type { AutoQualityProblem } from "../../features/cleaning/api";
import { manualIssuesQueryCodec } from "../../features/cleaning/routing";
import { PageState } from "../../shared/ui";
import { TimeRangeFilter } from "../../shared/ui/forms/TimeRangeFilter";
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
      aria-label="搜索"
      placeholder="搜索原始文件名 / 问题类型 / 说明"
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
      label: "待处理问题",
      count: countWithAutomatic(
        summaryCounts?.open,
        countPackages(summaryAutoProblems, "OPEN"),
      ),
    },
    {
      key: "working" as const,
      label: "处理中",
      count: countWithAutomatic(
        summaryCounts?.inProgress,
        countPackages(summaryAutoProblems, "IN_PROGRESS"),
      ),
    },
    {
      key: "resolved" as const,
      label: "已完成",
      count: countWithAutomatic(
        summaryCounts?.resolved,
        countPackages(summaryAutoProblems, "RESOLVED"),
      ),
    },
    {
      key: "discarded" as const,
      label: "已丢弃",
      count: countWithAutomatic(
        discardedManual,
        countPackages(summaryAutoProblems, "DISCARDED"),
      ),
    },
    {
      key: "all" as const,
      label: "全部问题",
      count: countWithAutomatic(
        summaryCounts?.total,
        countPackages(summaryAutoProblems),
      ),
    },
  ];

  return (
    <nav className={styles.statusTabs} aria-label="问题工作视图">
      {views.map((view) => (
        <button
          key={view.key}
          type="button"
          className={styles.statusTab}
          data-active={currentView === view.key || undefined}
          aria-pressed={currentView === view.key}
          onClick={() => onSelectView(view.key)}
        >
          <span>{view.label}</span>
          {view.count !== undefined ? (
            <b className={styles.statusTabCount}>{view.count}</b>
          ) : null}
        </button>
      ))}
    </nav>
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
  const secondaryCount =
    (search.timeRange ? 1 : 0) +
    (search.sort !== "updatedAtDesc" ? 1 : 0) +
    (search.status?.length === 1 ? 1 : 0);

  const moreContent = (
    <div className={styles.moreFiltersPopover}>
      <div className={styles.moreFilterRow}>
        <span>更新时间</span>
        <TimeRangeFilter
          label="问题更新时间"
          range={search.timeRange}
          onChange={(timeRange) => onUpdate({ timeRange, issueId: undefined })}
        />
      </div>
      <label className={styles.moreFilterRow}>
        <span>进度</span>
        <Select
          aria-label="进度"
          value={search.status?.length === 1 ? search.status[0] : ""}
          onChange={(value) =>
            onUpdate({
              view: value ? undefined : "all",
              discarded: false,
              status: value
                ? [value as "OPEN" | "IN_PROGRESS" | "RESOLVED"]
                : undefined,
            })
          }
          options={[
            { value: "", label: "全部进度" },
            { value: "OPEN", label: "待处理问题" },
            { value: "IN_PROGRESS", label: "处理中" },
            { value: "RESOLVED", label: "已完成" },
          ]}
        />
      </label>
      <label className={styles.moreFilterRow}>
        <span>排序</span>
        <Select
          aria-label="排序"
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
    </div>
  );

  return (
    <section className={styles.singleRowToolbar} aria-label="问题数据筛选">
      <div className={styles.searchGrow}>
        <IssueSearchField value={search.q ?? ""} onCommit={onCommitSearch} />
      </div>
      <Select
        aria-label="严重程度"
        className={styles.compactSelect}
        value={search.severity?.length === 1 ? search.severity[0] : ""}
        onChange={(value) =>
          onUpdate({
            severity: value ? [value as ManualIssueSeverity] : undefined,
          })
        }
        options={[
          { value: "", label: "严重程度：全部" },
          ...(["CRITICAL", "HIGH", "MEDIUM", "LOW"] as const).map((value) => ({
            value,
            label: SEVERITY_LABELS[value],
          })),
        ]}
      />
      <Select
        aria-label="发现来源"
        className={styles.compactSelect}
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
          { value: "", label: "来源：全部" },
          { value: "AUTO_QC", label: "自动质检" },
          { value: "DATA_VIEWER", label: "数据查看" },
          { value: "ANNOTATOR", label: "标注员上报" },
          { value: "REVIEWER", label: "审核员上报" },
        ]}
      />
      <Select
        aria-label="处理人"
        className={styles.compactSelect}
        showSearch
        optionFilterProp="label"
        value={search.assigneeId ?? ""}
        onChange={(value) => onUpdate({ assigneeId: value || undefined })}
        options={[
          { value: "", label: "处理人：全部" },
          ...assignees.map((assignee) => ({
            value: assignee.id,
            label: assignee.display_name,
          })),
        ]}
      />
      <Popover content={moreContent} trigger="click" placement="bottomRight">
        <Button icon={<SlidersHorizontal size={14} aria-hidden="true" />}>
          {secondaryCount > 0 ? `更多筛选 (${secondaryCount})` : "更多筛选"}
        </Button>
      </Popover>
      {filtered ? (
        <Button
          type="text"
          icon={<RotateCcw size={14} aria-hidden="true" />}
          onClick={onReset}
        >
          重置
        </Button>
      ) : null}
    </section>
  );
}
