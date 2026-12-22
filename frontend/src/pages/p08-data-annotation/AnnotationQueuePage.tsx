import { TimeRangeFilter } from "../../shared/ui/forms/TimeRangeFilter";
import { withinTimeRange } from "../../shared/lib/time-range";
import { formatMediaDuration } from "../../shared/lib/metric-presentation";
import {
  ResourceLabel,
  formatReadableDataTitle,
  readableFallback,
  taskNumber,
  useResourceNames,
} from "../../shared/lib/resource-labels";
import { annotationDataLabel } from "../../features/annotation/runtime/annotation-package";
import { useDeferredValue, useMemo, useRef, useState } from "react";
import type { JSX } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Pagination } from "antd";
import {
  BadgeCheck,
  CircleX,
  ClipboardCheck,
  History,
  PencilLine,
  RefreshCw,
  RotateCcw,
} from "lucide-react";
import type { LucideIcon } from "lucide-react";
import {
  Link,
  useLocation,
  useNavigate,
  useSearchParams,
} from "react-router-dom";
import { useCapabilities } from "../../shared/auth/use-capabilities";
import { isDomainError } from "../../shared/api/domain-error";
import { useShellStore } from "../../shared/scope/shell-store";
import { AnnotationPageState } from "../../features/annotation";
import { WorkflowQueuePage } from "../../shared/ui/workflow/WorkflowQueuePage";
import {
  annotationTaskStatusLabel,
  runtimeAnnotationScopeFromShell,
} from "../../features/annotation/runtime/contracts";
import {
  claimRuntimeAnnotationTask,
  listRuntimeAnnotationTasks,
  reopenRuntimeAnnotationTask,
} from "../../features/annotation/runtime/runtime-annotation-adapter";
import type {
  AnnotationWorkbenchMode, RuntimeAnnotationScope, RuntimeAnnotationTask,
} from "../../features/annotation/runtime/contracts";
import {
  annotationQueueQueryCodec,
  type AnnotationQueueStage,
} from "../../features/annotation/query-codec";
import { annotationRoutes } from "../../features/annotation/routing";
import { annotationTaskListKey } from "../../features/annotation/runtime/task-preload";
import { QueueUploadFilters } from "./components/navigator/QueueUploadFilters";
import { collectionIdForTaskNumber, compareAnnotationTasks, matchesQueueUploadBatch } from "../../features/annotation/runtime/task-order";
import { useScopeQueryRevision } from "../../shared/api/use-scoped-query";
import "./p08.css";

interface QueueStageDefinition {
  readonly status: Exclude<AnnotationQueueStage, "REJECTED">;
  readonly label: string;
  readonly description: string;
  readonly queueDescription: string;
  readonly emptyDescription: string;
  readonly icon: LucideIcon;
}

export const ANNOTATION_QUEUE_STAGES: readonly QueueStageDefinition[] = [
  {
    status: "DRAFT",
    label: "待标注",
    description: "选择任务开始标注",
    queueDescription: "点击任务进入工作台，可先划分片段，再直接标注，无需重新入库。",
    emptyDescription: "录制入库完成并关联标注规则后，会进入此队列。",
    icon: PencilLine,
  },
  {
    status: "SUBMITTED",
    label: "待审核",
    description: "审核固定提交版本",
    queueDescription: "标注已提交，等待审核固定版本。",
    emptyDescription: "当前没有等待审核的提交；已提交任务会自动进入这里。",
    icon: ClipboardCheck,
  },
  {
    status: "NEEDS_REVISION",
    label: "待修改",
    description: "根据审核意见返工",
    queueDescription: "根据审核意见修改标注并重新提交。",
    emptyDescription: "当前没有被要求修改的任务；审核意见会随任务保留。",
    icon: RotateCcw,
  },
  {
    status: "APPROVED",
    label: "标注完成",
    description: "查看结果或修改标注",
    queueDescription: "审核已通过，仍可修改标注。修改会保留历史记录，并需重新提交审核。",
    emptyDescription: "当前没有审核通过的标注结果。",
    icon: BadgeCheck,
  },
];

const rejectedStageDefinition = {
  status: "REJECTED",
  label: "已拒绝",
  queueDescription: "审核已拒绝，仅查看驳回事实与提交版本。",
  emptyDescription: "当前没有被拒绝的标注提交。",
  icon: CircleX,
} as const satisfies {
  readonly status: AnnotationQueueStage;
  readonly label: string;
  readonly queueDescription: string;
  readonly emptyDescription: string;
  readonly icon: LucideIcon;
};

const stageDefinitions: Readonly<
  Record<
    AnnotationQueueStage,
    Pick<
      QueueStageDefinition,
      "label" | "queueDescription" | "emptyDescription" | "icon"
    >
  >
> = {
  DRAFT: ANNOTATION_QUEUE_STAGES[0]!,
  SUBMITTED: ANNOTATION_QUEUE_STAGES[1]!,
  NEEDS_REVISION: ANNOTATION_QUEUE_STAGES[2]!,
  APPROVED: ANNOTATION_QUEUE_STAGES[3]!,
  REJECTED: rejectedStageDefinition,
};

function queueErrorKind(
  error: unknown,
): Parameters<typeof AnnotationPageState>[0]["kind"] {
  if (!isDomainError(error)) return "fatal-error";
  if (error.code === "FORBIDDEN" || error.code === "UNAUTHENTICATED")
    return "forbidden";
  if (error.code === "RATE_LIMITED") return "rate-limited";
  if (error.code === "NETWORK_ERROR") return "offline-reconnecting";
  if (error.code === "CONTRACT_MISMATCH") return "contract-mismatch";
  return "fatal-error";
}

function displayTime(value: string | undefined): string {
  if (!value) return "未返回";
  const date = new Date(value);
  if (Number.isNaN(date.valueOf())) return value;
  return new Intl.DateTimeFormat("zh-CN", {
    dateStyle: "medium",
    timeStyle: "short",
  }).format(date);
}

function taskTarget(task: RuntimeAnnotationTask, returnTo: string): string {
  if (task.status === "SUBMITTED")
    return annotationRoutes.tagReviewTask.build({ taskId: task.task_id }, returnTo.includes("?") ? { returnTo } : undefined);
  return annotationRoutes.task.build({ taskId: task.task_id }, { returnTo });
}

const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function formatAssignee(
  assigneeId: string | null | undefined,
  actorId: string | null,
  actorLabel: string | null,
): string {
  if (!assigneeId) return "未领取";
  if (actorId && assigneeId === actorId) return actorLabel || "当前用户";
  if (UUID_PATTERN.test(assigneeId)) return `成员 ${assigneeId.slice(0, 8)}`;
  return assigneeId;
}

function QueueRow(props: {
  readonly task: RuntimeAnnotationTask;
  readonly label?: string;
  readonly scope: RuntimeAnnotationScope;
  readonly actorId: string | null;
  readonly actorLabel: string | null;
  readonly canClaim: boolean;
  readonly canEdit: boolean;
  readonly canSave: boolean;
  readonly canOpen: boolean;
  readonly canReview: boolean;
  readonly returnTo: string;
  readonly onChanged: () => Promise<unknown>;
}): JSX.Element {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const scopeRevision = useScopeQueryRevision();
  const entering = useRef(false);
  const [claiming, setClaiming] = useState(false);
  const [claimError, setClaimError] = useState<string | null>(null);
  const unassignedDraft =
    props.task.status === "DRAFT" && props.task.assignee_id === null;
  const assignedToCurrent =
    props.actorId !== null && props.task.assignee_id === props.actorId;
  const fixedSubmissionExists =
    !!props.task.current_submission_id &&
    props.task.submitted_revision !== null &&
    props.task.submitted_revision !== undefined;
  const canStartReview =
    props.task.status === "SUBMITTED" &&
    props.canReview &&
    fixedSubmissionExists;
  const canModify = assignedToCurrent && props.canEdit;
  const canReopen =
    props.canOpen && canModify && props.canSave &&
    props.task.status === "APPROVED" &&
    props.task.approved_revision === props.task.current_revision;

  const reopenTask = async () => {
    if (!canReopen || entering.current) return;
    entering.current = true;
    setClaiming(true);
    setClaimError(null);
    try {
      await reopenRuntimeAnnotationTask(props.scope, props.task);
      await queryClient.invalidateQueries({
        queryKey: ["p08-runtime-annotation", props.scope.organizationId, scopeRevision,
          props.scope.projectId, props.scope.regionCode, props.task.task_id],
        refetchType: "none",
      });
      await props.onChanged();
      await navigate(taskTarget(props.task, props.returnTo));
    } catch (error) {
      setClaimError(isDomainError(error) || error instanceof Error
        ? error.message : "重新打开标注失败，请重试。");
    } finally {
      entering.current = false;
      setClaiming(false);
    }
  };

  const openTask = async () => {
    if (!props.canOpen || entering.current) return;
    entering.current = true;
    setClaiming(true);
    setClaimError(null);
    try {
      let target = props.task;
      if (unassignedDraft && props.canClaim) {
        target = await claimRuntimeAnnotationTask(props.scope, props.task);
        props.onChanged();
      }
      await navigate(taskTarget(target, props.returnTo));
    } catch (error) {
      setClaimError(
        error instanceof Error ? error.message : "进入标注失败，请重试。",
      );
    } finally {
      entering.current = false;
      setClaiming(false);
    }
  };

  const operationLabel =
    props.task.status === "DRAFT"
      ? unassignedDraft
        ? props.canClaim
          ? "进入标注"
          : "查看任务"
        : canModify
          ? "继续标注"
          : "打开任务"
      : props.task.status === "SUBMITTED"
        ? canStartReview
          ? "开始审核"
          : "查看提交"
        : props.task.status === "NEEDS_REVISION"
          ? canModify
            ? "修改标注"
            : "打开任务"
          : props.task.status === "REJECTED"
            ? "查看驳回"
            : "查看结果";

  return (
    <tr
      className={props.canOpen ? "p08-clickable-row" : undefined}
      tabIndex={props.canOpen ? 0 : undefined}
      aria-busy={claiming}
      onClick={(event) => {
        if (
          event.target instanceof Element &&
          event.target.closest(
            "a, button, input, select, textarea, [role='button']",
          )
        )
          return;
        void openTask();
      }}
      onKeyDown={(event) => {
        if (event.target !== event.currentTarget) return;
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          void openTask();
        }
      }}
    >
      <th scope="row">
        <span
          className="p08-cell-primary p08-truncate"
          title={props.label ? `${props.label} (${props.task.rollout_id})` : props.task.rollout_id}
        >
          {props.label ??
            (props.task.collection_task_name || props.task.source_display_name || props.task.source_file_name
              ? formatReadableDataTitle({
                  taskName: props.task.collection_task_name,
                  sourceDisplayName: props.task.source_display_name,
                  rawPath: props.task.source_file_name,
                })
              : readableFallback("rollout", props.task.rollout_id))}
        </span>
      </th>
      <td>
        <span
          className={`p08-status p08-status--${props.task.status.toLowerCase()}${
            props.task.status === "SUBMITTED" &&
            props.task.current_submission_kind === "DELETE_DATA"
              ? " p08-status--delete-review"
              : ""
          }`}
        >
          {annotationTaskStatusLabel(
            props.task.status,
            props.task.current_submission_kind,
          )}
        </span>
      </td>
      <td>
        <span
          className="p08-cell-primary p08-truncate"
          title={props.task.dataset_id}
        >
          <ResourceLabel kind="dataset" id={props.task.dataset_id} />
        </span>
        <small>
          Dataset v{props.task.dataset_version} ·{" "}
          {annotationDataLabel(props.task)}
        </small>
      </td>
      <td>
        {props.task.duration_sec == null && props.task.base_step_count == null
          ? "未返回"
          : formatMediaDuration({
              durationSec: props.task.duration_sec ?? null,
              frameCount: props.task.base_step_count ?? null,
            })}
      </td>
      <td>
        <span
          className="p08-truncate"
          title={props.task.assignee_id ?? "未领取"}
        >
          {formatAssignee(props.task.assignee_id, props.actorId, props.actorLabel)}
        </span>
      </td>
      <td>{props.task.uploaded_at
        ? <time dateTime={props.task.uploaded_at}>{displayTime(props.task.uploaded_at)}</time>
        : "—"}
        {Boolean(props.task.upload_batches?.length) && <small>
          批次 {props.task.upload_batches!.map(batch => batch.batch_number).join("、")}
        </small>}
      </td>
      <td>
        <time dateTime={props.task.updated_at} title={props.task.updated_at}>
          {displayTime(props.task.updated_at)}
        </time>
      </td>
      <td>
        {unassignedDraft ? (
          <button
            className="p08-row-action"
            disabled={!props.canOpen || claiming}
            title={
              !props.canOpen
                ? "当前账号没有读取任务详情的权限。"
                : !props.canClaim
                  ? "当前账号可查看任务，没有领取标注任务的权限。"
                  : undefined
            }
            type="button"
            onClick={() => void openTask()}
          >
            {claiming ? "正在进入…" : operationLabel}
          </button>
        ) : props.canOpen ? (
          <Link
            className="p08-row-action"
            to={taskTarget(props.task, props.returnTo)}
            onClick={(event) => { if (claiming) event.preventDefault(); }}
          >
            {operationLabel}
          </Link>
        ) : (
          <button
            className="p08-row-action"
            disabled
            title="当前账号没有读取任务详情的权限。"
            type="button"
          >
            {operationLabel}
          </button>
        )}
        {props.task.status === "APPROVED" ? (
          <button
            className="p08-row-action p08-reopen-action"
            disabled={!canReopen || claiming}
            title={canReopen
              ? "保留标注内容和历史记录，重新打开为待标注任务。"
              : !assignedToCurrent ? "请由该任务的标注人员修改标注。"
                : "当前账号没有修改已完成标注的权限。"}
            type="button"
            onClick={() => void reopenTask()}
          >
            {claiming ? "正在打开…" : "修改标注"}
          </button>
        ) : null}
        {claimError ? (
          <small className="p08-row-error" role="alert">
            {claimError}
          </small>
        ) : null}
      </td>
    </tr>
  );
}

function RuntimeAnnotationQueuePage({
  mode,
}: {
  readonly mode: AnnotationWorkbenchMode;
}): JSX.Element {
  const capabilities = useCapabilities();
  const scopeRevision = useScopeQueryRevision();
  const shellScope = useShellStore((state) => state.scope);
  const unscopedAccount = useShellStore(
    (state) =>
      state.bootstrapLoaded &&
      !state.authorizationFailed &&
      state.scope === null,
  );
  const actorId = useShellStore((state) => state.principal?.actorId ?? null);
  const actorLabel = useShellStore((state) => state.principal?.displayName ?? null);
  const location = useLocation();
  const [searchParams, setSearchParams] = useSearchParams();
  const defaultStage: AnnotationQueueStage =
    mode === "tag-review" ? "SUBMITTED" : "DRAFT";
  const queueSearch = annotationQueueQueryCodec.parse(
    searchParams,
    false,
    defaultStage,
  );

  const queryText = queueSearch.q ?? "";
  const deferredQueryText = useDeferredValue(queryText);
  const scope = useMemo<RuntimeAnnotationScope | null>(() => {
    return runtimeAnnotationScopeFromShell(shellScope);
  }, [
    shellScope?.organizationId,
    shellScope?.projectId,
    shellScope?.regionCode,
  ]);
  const canRead = capabilities.has("annotation_task.read");
  const tasks = useQuery({
    queryKey: scope
      ? annotationTaskListKey(scope, scopeRevision)
      : ["p08-runtime-annotation-list", "disabled"],
    queryFn: ({ signal }) => listRuntimeAnnotationTasks(scope!, signal),
    enabled:
      !!scope && canRead && !capabilities.loading && !capabilities.failed,
    placeholderData: (previous, previousQuery) => {
      const oldKey = previousQuery?.queryKey;
      if (!scope || !oldKey || !canRead) return undefined;
      const nextKey = annotationTaskListKey(scope, scopeRevision);
      return [0, 1, 3, 4].every((index) => oldKey[index] === nextKey[index])
        ? previous
        : undefined;
    },
    retry: false,
    staleTime: 15_000,
    gcTime: 120_000,
  });
  const numericCollectionId = collectionIdForTaskNumber(tasks.data ?? [], queryText);
  const effectiveCollectionId = queueSearch.collectionTaskId ?? numericCollectionId;
  const collectionOptions = useMemo(() => {
    const names = new Map<string, string>();
    for (const task of tasks.data ?? []) {
      if (!task.collection_task_id) continue;
      const code = task.collection_task_code;
      const label = code && /^\d+$/u.test(code) ? taskNumber(code) : code || task.collection_task_id;
      names.set(task.collection_task_id, `任务 ${label}`);
    }
    return [...names].sort((a, b) => a[1].localeCompare(b[1], "zh-CN", { numeric: true }));
  }, [tasks.data]);
  const collectionRows = useMemo(() => (tasks.data ?? []).filter(task =>
    !effectiveCollectionId || task.collection_task_id === effectiveCollectionId,
  ), [tasks.data, effectiveCollectionId]);
  const { batchNumbers = [], uploadDays = [] } = queueSearch;
  const rangeFrom = queueSearch.timeRange?.from;
  const rangeTo = queueSearch.timeRange?.to;
  const uploadedFrom = queueSearch.uploadRange?.from;
  const uploadedTo = queueSearch.uploadRange?.to;
  const rangedTasks = useMemo(() => {
    const range = rangeFrom && rangeTo ? { from: rangeFrom, to: rangeTo } : undefined;
    const uploadRange = uploadedFrom && uploadedTo ? { from: uploadedFrom, to: uploadedTo } : undefined;
    return collectionRows.filter(task =>
      matchesQueueUploadBatch(task, batchNumbers, uploadDays, uploadRange) &&
      withinTimeRange(task.updated_at, range),
    );
  }, [collectionRows, rangeFrom, rangeTo, uploadedFrom, uploadedTo, batchNumbers, uploadDays]);

  const taskReferences = useMemo(
    () =>
      rangedTasks
        .filter((task) => task.status === queueSearch.stage && !task.display_label)
        .map((task) => ({ kind: "annotation_task" as const, id: task.task_id })),
    [rangedTasks, queueSearch.stage],
  );
  // Older tasks without a current Episode projection resolve names in the background.
  const taskNames = useResourceNames(taskReferences);
  const counts = useMemo<Record<AnnotationQueueStage, number>>(() => {
    const next: Record<AnnotationQueueStage, number> = {
      DRAFT: 0,
      SUBMITTED: 0,
      NEEDS_REVISION: 0,
      APPROVED: 0,
      REJECTED: 0,
    };
    for (const task of rangedTasks) next[task.status] += 1;
    return next;
  }, [rangedTasks]);
  const visible = useMemo(() => {
    const normalized = deferredQueryText
      .normalize("NFC")
      .trim()
      .toLocaleLowerCase("zh-CN");
    return rangedTasks
      .filter((task) => {
        if (task.status !== queueSearch.stage) return false;
        if (numericCollectionId) return task.collection_task_id === numericCollectionId;
        if (!normalized) return true;
        return [
          task.task_id,
          task.rollout_id,
          task.display_label ?? taskNames.data?.[task.task_id] ?? "",
          task.collection_task_code ?? "",
          task.dataset_id,
          task.tag_schema_id,
          task.assignee_id ?? "",
          ...(task.current_tag_labels ?? []),
        ].some((value) =>
          value.normalize("NFC").toLocaleLowerCase("zh-CN").includes(normalized),
        );
      })
      .toSorted((left, right) =>
        compareAnnotationTasks(
          left,
          right,
          left.display_label ?? taskNames.data?.[left.task_id],
          right.display_label ?? taskNames.data?.[right.task_id],
          queueSearch.sort,
        ),
      );
  }, [numericCollectionId, deferredQueryText, queueSearch.stage, queueSearch.sort, rangedTasks, taskNames.data]);
  const page = Math.min(
    queueSearch.page,
    Math.max(1, Math.ceil(visible.length / queueSearch.limit)),
  );
  const pageTasks = visible.slice(
    (page - 1) * queueSearch.limit,
    page * queueSearch.limit,
  );
  const hasFilters = Boolean(effectiveCollectionId || queueSearch.timeRange || queueSearch.uploadRange || uploadDays.length || batchNumbers.length);
  const currentStage = stageDefinitions[queueSearch.stage];
  const returnTo = `${location.pathname}${location.search}`;

  const stageHref = (stage: AnnotationQueueStage) =>
    annotationRoutes.annotate.build({
      ...queueSearch,
      stage,
      page: 1,
      after: undefined,
      before: undefined,
    });

  const updateFilters = (changes: Partial<typeof queueSearch>) =>
    setSearchParams(annotationQueueQueryCodec.build({
      ...queueSearch, ...changes, page: 1, after: undefined, before: undefined,
    }));
  const updateQuery = (value: string) => {
    const next = new URLSearchParams(searchParams);
    const normalized = value.normalize("NFC").trim().slice(0, 100);
    if (!queueSearch.collectionTaskId && numericCollectionId !== collectionIdForTaskNumber(tasks.data ?? [], normalized)) {
      next.delete("batch");
      next.delete("uploadDay");
    }
    if (normalized) next.set("q", normalized);
    else next.delete("q");
    next.delete("after");
    next.delete("before");
    next.delete("page");
    setSearchParams(next, { replace: true });
  };

  const updatePage = (nextPage: number, pageSize: number) => {
    const next = new URLSearchParams(searchParams);
    const limit = pageSize === 50 || pageSize === 100 ? pageSize : 20;
    const targetPage = limit === queueSearch.limit ? nextPage : 1;
    if (targetPage > 1) next.set("page", String(targetPage));
    else next.delete("page");
    if (limit !== 20) next.set("limit", String(limit));
    else next.delete("limit");
    next.delete("after");
    next.delete("before");
    setSearchParams(next);
  };

  if (
    !unscopedAccount &&
    (capabilities.loading || tasks.isLoading)
  )
    return <AnnotationPageState kind="first-loading" />;
  if (!unscopedAccount && (capabilities.failed || !canRead))
    return <AnnotationPageState kind="forbidden" />;
  if (!scope && !unscopedAccount)
    return (
      <AnnotationPageState
        kind="feature-unavailable"
        detail="需要选择有效项目和 Region。"
      />
    );
  if (tasks.error) {
    return (
      <AnnotationPageState
        kind={queueErrorKind(tasks.error)}
        detail={tasks.error.message}
        problemCode={
          isDomainError(tasks.error)
            ? (tasks.error.problemCode ?? undefined)
            : undefined
        }
        requestId={
          isDomainError(tasks.error)
            ? (tasks.error.requestId ?? undefined)
            : undefined
        }
        retryable={
          isDomainError(tasks.error) ? tasks.error.retryable : undefined
        }
        onRetry={() => void tasks.refetch()}
      />
    );
  }

  return (
    <WorkflowQueuePage
      title={mode === "tag-review" ? "Tag 审核" : "数据标注"}
      breadcrumbs={[
        { key: "production", label: "数据生产" },
        { key: "annotate", label: mode === "tag-review" ? "Tag 审核" : "数据标注" },
      ]}
      density="compact"
      headerActions={
        <>
          <TimeRangeFilter
            label="按上传时间筛选"
            range={queueSearch.uploadRange}
            onChange={range => updateFilters({ uploadRange: range, timeRange: undefined })} />
          <Link
            className="p08-secondary-action"
            to={annotationRoutes.revisions.pattern}
          >
            <History aria-hidden="true" size={16} />
            修订记录
          </Link>
          <button
            className="p08-secondary-action"
            disabled={!scope || tasks.isFetching}
            type="button"
            onClick={() => {
              if (scope) void tasks.refetch();
            }}
          >
            <RefreshCw aria-hidden="true" size={16} />
            {tasks.isFetching ? "刷新中…" : "刷新"}
          </button>
        </>
      }
      stages={ANNOTATION_QUEUE_STAGES.map((stage) => ({
        key: stage.status,
        label: stage.label,
        description: stage.description,
        queueDescription: stage.queueDescription,
        emptyDescription: stage.emptyDescription,
        icon: stage.icon,
        count: counts[stage.status],
        href: stageHref(stage.status),
      }))}
      selectedStage={queueSearch.stage}
      stageNavigationLabel="标注任务状态"
      visibleCount={visible.length}
      search={{
        id: "p08-task-search",
        name: "annotation-task-search",
        label: "搜索任务、Rollout、Dataset、数据结构或动作标签",
        placeholder: "搜索任务 / Rollout / Dataset / 动作标签…",
        value: queryText,
        meta: "",
        onChange: updateQuery,
      }}
      searchControls={
        <div className="p08-queue-filters">
          <select aria-label="采集任务" value={effectiveCollectionId ?? ""}
            onChange={event => updateFilters({
              collectionTaskId: event.target.value || undefined, uploadDays: [], batchNumbers: [],
              ...(numericCollectionId ? { q: undefined } : {}),
            })}>
            <option value="">全部采集任务</option>
            {collectionOptions.map(([id, label]) => <option key={id} value={id}>{label}</option>)}
          </select>
          <QueueUploadFilters tasks={collectionRows} uploadDays={uploadDays}
            batchNumbers={batchNumbers} onChange={updateFilters} />
          <select aria-label="排序方式"
            value={["priority_desc", "due_at_asc"].includes(queueSearch.sort) ? "task_episode" : queueSearch.sort}
            onChange={event => updateFilters({ sort: event.target.value as typeof queueSearch.sort })}>
            <option value="uploaded_at_desc">上传时间：最新在前</option>
            <option value="uploaded_at_asc">上传时间：最早在前</option>
            <option value="task_episode">任务编号 / Episode 编号</option>
            <option value="updated_at_desc">更新时间：最新在前</option>
            <option value="updated_at_asc">更新时间：最早在前</option>
          </select>
        </div>
      }
      tableLabel="任务表"
      table={
        <table>
          <caption>{currentStage.label}任务列表</caption>
          <thead>
            <tr>
              <th>采集条目 / 任务</th>
              <th>当前状态</th>
              <th>数据基线</th>
              <th>对齐范围</th>
              <th>处理人</th>
              <th>上传时间</th>
              <th>最近更新</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            {pageTasks.map((task) => (
              <QueueRow
                actorId={actorId}
                actorLabel={actorLabel}
                canClaim={capabilities.has("annotation_task.claim")}
                canEdit={
                  capabilities.has("annotation.edit") &&
                  capabilities.has("annotation_draft.edit")
                }
                canOpen={capabilities.has("episode.workspace")}
                canReview={capabilities.has("annotation.review")}
                key={task.task_id}
                label={task.display_label ?? taskNames.data?.[task.task_id]}
                returnTo={returnTo}
                scope={scope!}
                task={task}
                canSave={capabilities.has("annotation.save")}
                onChanged={() => tasks.refetch()}
              />
            ))}
          </tbody>
        </table>
      }
      pagination={
        <Pagination
          current={page}
          pageSize={queueSearch.limit}
          total={visible.length}
          pageSizeOptions={[20, 50, 100]}
          showSizeChanger
          showTotal={(total, [start, end]) =>
            `第 ${start}–${end} 条，共 ${total} 条`
          }
          onChange={updatePage}
        />
      }
      emptyTitle={hasFilters ? "没有匹配的任务" : undefined}
      emptyDescription={hasFilters ? "可调整采集任务、上传日期、上传批次或时间范围。" : undefined}
      emptyActionLabel={hasFilters ? "清除筛选" : queryText ? "清除搜索" : "重新检查队列"}
      emptyActionDisabled={!queryText && !scope}
      onEmptyAction={() => {
        if (hasFilters) {
          updateFilters({ collectionTaskId: undefined, timeRange: undefined, uploadRange: undefined, uploadDays: [], batchNumbers: [], q: undefined });
        } else if (queryText) updateQuery("");
        else if (scope) void tasks.refetch();
      }}
    />
  );
}

export function AnnotationQueuePage(): JSX.Element {
  return <RuntimeAnnotationQueuePage mode="annotation" />;
}

export function TagReviewQueuePage(): JSX.Element {
  return <RuntimeAnnotationQueuePage mode="tag-review" />;
}
