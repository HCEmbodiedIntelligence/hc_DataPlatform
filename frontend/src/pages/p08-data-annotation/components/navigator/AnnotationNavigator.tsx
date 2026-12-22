import { Button, Checkbox, Input, Segmented, Tag } from "antd";
import {
  ChevronLeft,
  ChevronRight,
  PanelLeftClose,
  PanelLeftOpen,
} from "lucide-react";
import { useEffect, useId, useRef } from "react";
import type {
  AnnotationWorkbenchMode, RuntimeAnnotationTask,
} from "../../../../features/annotation/runtime/contracts";
import {
  annotationTaskStatusLabel,
} from "../../../../features/annotation/runtime/contracts";
import type { AnnotationQueueSearch } from "../../../../features/annotation/query-codec";
import { withinTimeRange } from "../../../../shared/lib/time-range";
import { collectionIdForTaskNumber, compareAnnotationTasks, matchesQueueUploadBatch } from "../../../../features/annotation/runtime/task-order";
import type { WorkbenchCollectionItem } from "../../../../features/viewer/model/playback/workbench-contract";
import styles from "./AnnotationNavigator.module.css";

export interface AnnotationNavigatorPreferences {
  readonly collapsed: boolean;
  readonly search: string;
  readonly sameDataset: boolean;
  readonly stage: "all" | "pending" | "review";
}

export const defaultAnnotationNavigatorPreferences: AnnotationNavigatorPreferences =
  {
    collapsed: false,
    search: "",
    sameDataset: true,
    stage: "all",
  };

export function AnnotationNavigator({
  task,
  tasks,
  items,
  mode,
  principalId,
  queueContext,
  preferences,
  onChange,
  onSelect,
  onPrefetch,
  loadingTaskId,
  error,
  disabled,
}: {
  readonly task: RuntimeAnnotationTask;
  readonly tasks: readonly RuntimeAnnotationTask[];
  readonly items: readonly WorkbenchCollectionItem[];
  readonly mode: AnnotationWorkbenchMode;
  readonly principalId?: string;
  readonly queueContext?: AnnotationQueueSearch;
  readonly preferences: AnnotationNavigatorPreferences;
  readonly onChange: (next: AnnotationNavigatorPreferences) => void;
  readonly onSelect: (id: string) => void;
  readonly onPrefetch?: (id: string) => void;
  readonly loadingTaskId?: string | null;
  readonly error?: string | null;
  readonly disabled: boolean;
}) {
  const contentId = useId();
  const selectedRow = useRef<HTMLButtonElement>(null);
  const { collapsed, search, sameDataset, stage } = preferences;
  useEffect(() => {
    selectedRow.current?.scrollIntoView?.({ block: "nearest" });
  }, [task.task_id, collapsed]);
  const review =
    stage === "review" || (stage === "all" && mode === "tag-review");
  const pendingLabel = review ? "待审核" : "待标注";
  const isPending = (item: RuntimeAnnotationTask) =>
    review
      ? item.status === "SUBMITTED"
      : (item.status === "DRAFT" || item.status === "NEEDS_REVISION") &&
        (!item.assignee_id || !principalId || item.assignee_id === principalId);
  const selectedCollection = queueContext?.collectionTaskId ?? collectionIdForTaskNumber(tasks, queueContext?.q);
  const labels = new Map(items.map((item) => [item.id, item]));
  // Use the fresh task detail after saving/submitting; keep ordering stable across edits.
  const scoped = [
    task,
    ...tasks.filter((item) => item.task_id !== task.task_id),
  ]
    .filter((item) =>
      (!sameDataset || item.dataset_id === task.dataset_id) &&
      (!selectedCollection || item.collection_task_id === selectedCollection) &&
      matchesQueueUploadBatch(item, queueContext?.batchNumbers, queueContext?.uploadDays, queueContext?.uploadRange) &&
      withinTimeRange(item.updated_at, queueContext?.timeRange),
    )
    .sort(
      (a, b) =>
        compareAnnotationTasks(
          a,
          b,
          a.display_label ?? labels.get(a.task_id)?.label,
          b.display_label ?? labels.get(b.task_id)?.label,
          queueContext?.sort,
        ),
    );
  const query = search.trim().toLocaleLowerCase("zh-CN");
  const matches = scoped.filter((item) => {
    const label = labels.get(item.task_id);
    return (
      (stage === "all" || isPending(item)) &&
      (!query ||
        [label?.label, label?.description, ...(item.current_tag_labels ?? [])].some((value) =>
          value?.toLocaleLowerCase("zh-CN").includes(query),
        ))
    );
  });
  const visible = matches.some((item) => item.task_id === task.task_id)
    ? matches
    : [task, ...matches];
  const index = visible.findIndex((item) => item.task_id === task.task_id);
  const previous = visible[index - 1];
  const next = visible[index + 1];
  const nextPending = [
    ...visible.slice(index + 1),
    ...visible.slice(0, index),
  ].find(isPending);
  const hoverTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const cancelHover = () => clearTimeout(hoverTimer.current);
  useEffect(() => () => clearTimeout(hoverTimer.current), [task.task_id, onPrefetch]);
  const warmOnHover = (id: string | undefined) => {
    cancelHover();
    if (id && onPrefetch) hoverTimer.current = setTimeout(() => onPrefetch(id), 150);
  };
  return (
    <aside
      className={styles.navigator}
      data-collapsed={collapsed}
      aria-label="标注数据切换"
      onKeyDown={(event) => event.stopPropagation()}
    >
      <div className={styles.heading}>
        {!collapsed && <strong>标注数据</strong>}
        <Button
          type="text"
          size="small"
          icon={
            collapsed ? (
              <PanelLeftOpen size={17} />
            ) : (
              <PanelLeftClose size={17} />
            )
          }
          aria-label={collapsed ? "展开标注数据" : "收起标注数据"}
          title={collapsed ? "展开标注数据" : "收起标注数据"}
          aria-expanded={!collapsed}
          aria-controls={contentId}
          onClick={() => onChange({ ...preferences, collapsed: !collapsed })}
        />
      </div>
      <div id={contentId} hidden={collapsed} className={styles.content}>
        <div className={styles.metaBar}>
          <span className={styles.count}>
            {scoped.length} 条 · {pendingLabel} {scoped.filter(isPending).length}{" "}
            条
          </span>
          <Checkbox
            checked={sameDataset}
            onChange={(event) =>
              onChange({ ...preferences, sameDataset: event.target.checked })
            }
          >
            仅当前数据集
          </Checkbox>
        </div>
        <Input
          size="small"
          allowClear
          aria-label="搜索标注数据"
          placeholder="搜索数据、Episode 或动作标签"
          value={search}
          onChange={(event) =>
            onChange({ ...preferences, search: event.target.value })
          }
        />
        <Segmented<AnnotationNavigatorPreferences["stage"]>
          size="small"
          block
          aria-label="标注数据状态"
          value={stage}
          options={[
            { label: "全部", value: "all" },
            { label: "待标注", value: "pending" },
            { label: "待审核", value: "review" },
          ]}
          onChange={(value) => onChange({ ...preferences, stage: value })}
        />
        <div className={styles.controls}>
          <Button
            size="small"
            icon={<ChevronLeft size={14} />}
            disabled={disabled || !previous}
            onClick={() => previous && onSelect(previous.task_id)}
            onPointerEnter={() => warmOnHover(previous?.task_id)}
            onPointerLeave={cancelHover}
            onFocus={() => previous && onPrefetch?.(previous.task_id)}
          >
            上一条
          </Button>
          <Button
            size="small"
            disabled={disabled || !next}
            onClick={() => next && onSelect(next.task_id)}
            onPointerEnter={() => warmOnHover(next?.task_id)}
            onPointerLeave={cancelHover}
            onFocus={() => next && onPrefetch?.(next.task_id)}
          >
            下一条 <ChevronRight size={14} />
          </Button>
        </div>
        <Button
          size="small"
          disabled={disabled || !nextPending}
          onClick={() => nextPending && onSelect(nextPending.task_id)}
          onPointerEnter={() => warmOnHover(nextPending?.task_id)}
            onPointerLeave={cancelHover}
          onFocus={() => nextPending && onPrefetch?.(nextPending.task_id)}
        >
          下一条{pendingLabel}
        </Button>
        <div className={styles.items}>
          {visible.map((item, visibleIdx) => {
            const label = labels.get(item.task_id);
            const steps = item.base_step_count ?? 0;
            const durationText =
              steps > 0 ? `${(steps / 30).toFixed(1)}s` : undefined;
            const updatedTime = item.updated_at
              ? new Date(item.updated_at).toLocaleTimeString("zh-CN", {
                  hour: "2-digit",
                  minute: "2-digit",
                  hour12: false,
                })
              : undefined;
            const metaLine = [
              `第 ${visibleIdx + 1} 条`,
              durationText,
              updatedTime,
            ]
              .filter(Boolean)
              .join(" · ");
            return (
              <button
                key={item.task_id}
                ref={item.task_id === task.task_id ? selectedRow : undefined}
                type="button"
                className={styles.item}
                aria-current={
                  item.task_id === task.task_id ? "page" : undefined
                }
                aria-label={`切换到标注数据 ${label?.label ?? "Episode"}`}
                disabled={disabled}
                aria-busy={item.task_id === loadingTaskId || undefined}
                onClick={() => onSelect(item.task_id)}
                onPointerEnter={() => warmOnHover(item.task_id)}
                onPointerLeave={cancelHover}
                onFocus={() => onPrefetch?.(item.task_id)}
              >
                <div className={styles.itemTop}>
                  <Tag
                    color={
                      item.status === "APPROVED"
                        ? "success"
                        : item.status === "REJECTED" ||
                            (item.status === "SUBMITTED" &&
                              item.current_submission_kind === "DELETE_DATA")
                          ? "error"
                          : item.status === "SUBMITTED" ||
                              item.status === "NEEDS_REVISION"
                            ? "warning"
                            : "blue"
                    }
                  >
                    {annotationTaskStatusLabel(
                      item.status,
                      item.current_submission_kind,
                    )}
                  </Tag>
                  <span className={styles.itemMeta}>{metaLine}</span>
                </div>
                <strong title={label?.label}>
                  {label?.label ?? "Episode"}
                </strong>
                <small title={label?.description}>
                  {label?.description ?? `ID ${item.task_id.slice(0, 8)}`}
                </small>
                {item.task_id === loadingTaskId && <span className={styles.loading} role="status">加载中</span>}
              </button>
            );
          })}
          {matches.length === 0 && (
            <p className={styles.empty} role="status">
              没有符合条件的数据，当前条目保留显示。
            </p>
          )}
          {error && <p className={styles.empty} role="alert">{error}</p>}
        </div>
      </div>
    </aside>
  );
}
