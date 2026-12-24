import { Button, Select } from "antd";
import { ArrowRight, Plus, RefreshCw, Scissors, ShieldCheck, Tags, TriangleAlert } from "lucide-react";
import { useMemo, useState, type ReactNode } from "react";
import { Link, useSearchParams } from "react-router-dom";
import {
  useDashboardAnalytics,
  useDashboardTaskStatus,
} from "../../features/dashboard/api/queries";
import {
  DASHBOARD_PROJECT_TIMEZONE_ASSUMPTION,
  type DashboardScope,
  type DashboardTaskStatus,
} from "../../features/dashboard/types";
import { isDomainError } from "../../shared/api/domain-error";
import { useCapabilities } from "../../shared/auth/use-capabilities";
import { useShellStore } from "../../shared/scope/shell-store";
import { formatMediaDuration } from "../../shared/lib/metric-presentation";
import { dataAnnotationRoutes, dataUploadRoutes } from "../../shared/routing/navigation-routes";
import {
  PageState,
  ProportionalBar,
  StandardPageScaffold,
  type PageStateKind,
} from "../../shared/ui";
import { AssetCapacityBoard } from "./components/AssetCapacityBoard";
import { AnalyticsPanel } from "./components/AnalyticsPanel";
import { ModelQcOverviewCard } from "./components/ModelQcOverviewCard";
import { TimeRangeFilter } from "../../shared/ui/forms/TimeRangeFilter";
import { dashboardQueryCodec, type DashboardRange } from "./query-codec";
import styles from "./styles.module.css";

const taskStageOrder = [
  "TASK_EXECUTION",
  "PACKAGE_UPLOAD",
  "RAW_RECEIPT",
  "AUTOMATIC_VALIDATION",
  "STANDARDIZATION",
  "ANNOTATION",
  "REVIEW",
  "PUBLICATION",
] as const;

function stateFromError(error: unknown): PageStateKind {
  if (!isDomainError(error)) return "contract-mismatch";
  switch (error.code) {
    case "FORBIDDEN":
    case "UNAUTHENTICATED":
      return "forbidden";
    case "NOT_FOUND":
      return "not-found";
    case "GONE":
      return "gone";
    case "VERSION_CONFLICT":
    case "PRECONDITION_FAILED":
      return "conflict";
    case "RATE_LIMITED":
      return "rate-limited";
    case "NETWORK_ERROR":
      return "offline";
    case "CONTRACT_MISMATCH":
      return "contract-mismatch";
    default:
      return "error";
  }
}

function requestId(error: unknown): string | null {
  return isDomainError(error) ? error.requestId : null;
}

function queryState(
  query: Readonly<{
    data?: unknown;
    isPending: boolean;
    isFetching: boolean;
    error: unknown;
  }>,
): PageStateKind | "ready" {
  if (query.isPending && query.data === undefined) return "loading";
  if (query.error && query.data !== undefined) return "partial";
  if (query.error) return stateFromError(query.error);
  if (query.isFetching && query.data !== undefined) return "refreshing";
  return "ready";
}

function rangeWindow(
  range: DashboardRange,
  from: string | undefined,
  to: string | undefined,
  anchor: Date,
) {
  if (range === "custom" && from && to) return { from, to };
  const hours = range === "7d" ? 7 * 24 : range === "30d" ? 30 * 24 : 24;
  return {
    from: new Date(anchor.getTime() - hours * 60 * 60 * 1_000).toISOString(),
    to: anchor.toISOString(),
  };
}

function formatAsOf(value: string | undefined): string {
  if (!value) return "数据时间待返回";
  return `数据截至 ${new Intl.DateTimeFormat("zh-CN", {
    timeZone: DASHBOARD_PROJECT_TIMEZONE_ASSUMPTION,
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).format(new Date(value))}`;
}

function fullDateTime(value: string | undefined): string | undefined {
  if (!value) return undefined;
  return new Intl.DateTimeFormat("zh-CN", {
    timeZone: DASHBOARD_PROJECT_TIMEZONE_ASSUMPTION,
    dateStyle: "medium",
    timeStyle: "medium",
  }).format(new Date(value));
}

function renderRegion(
  state: PageStateKind | "ready",
  label: string,
  error: unknown,
  content: ReactNode,
  onRetry: () => void,
): ReactNode {
  if (state === "ready" || state === "refreshing" || state === "partial") {
    // Keep the content at the same position while polling. Wrapping it only
    // during a refresh unmounts the board and closes its issue drawer.
    return (
      <>
        {state === "partial" ? (
          <PageState
            state="partial"
            label={label}
            description="刷新失败，当前保留上次成功返回的数据。"
            onRetry={onRetry}
          />
        ) : null}
        {content}
      </>
    );
  }
  return (
    <div className={styles.regionState}>
      <PageState
        state={state}
        label={label}
        requestId={requestId(error)}
        onRetry={state === "loading" ? undefined : onRetry}
      />
    </div>
  );
}

export function DashboardPage() {
  const shellScope = useShellStore((state) => state.scope);
  const unscopedAccount = useShellStore(
    (state) =>
      state.bootstrapLoaded &&
      !state.authorizationFailed &&
      state.scope === null,
  );
  const scopeKey = useShellStore((state) => state.scopeKey);
  const scope: DashboardScope | null =
    shellScope?.projectId && shellScope.regionCode
      ? {
          organizationId: shellScope.organizationId,
          projectId: shellScope.projectId,
          regionCode: shellScope.regionCode,
          timezone: DASHBOARD_PROJECT_TIMEZONE_ASSUMPTION,
        }
      : null;
  const capabilities = useCapabilities();
  const dashboardReadGranted = capabilities.has("dashboard.read");
  const [searchParams, setSearchParams] = useSearchParams();
  const search = dashboardQueryCodec.parse(searchParams);
  const [anchor, setAnchor] = useState(
    // Match the one-minute freshness budget so a quick return can reuse data.
    // Explicit refresh still uses the exact current second below.
    () => new Date(Math.floor(Date.now() / 60_000) * 60_000),
  );
  const browserFixtureEnabled =
    import.meta.env.MODE !== "test" &&
    import.meta.env.VITE_MOCK_MODE === "browser";
  const routeAllowed =
    !capabilities.loading &&
    !capabilities.failed &&
    (dashboardReadGranted || browserFixtureEnabled);
  const window = useMemo(
    () => rangeWindow(search.range, search.from, search.to, anchor),
    [anchor, search.from, search.range, search.to],
  );
  const analytics = useDashboardAnalytics(scope, window, routeAllowed, search.taskId);
  const taskStatus = useDashboardTaskStatus(scope, search.taskId, routeAllowed);
  const unscopedData = useMemo(() => {
    const section = {
      status: "EMPTY" as const,
      asOf: window.to,
      error: null,
    };
    return {
      taskStatus: {
        asOf: window.to,
        section,
        tasks: [],
        pipeline: {
          taskCount: 0,
          packageCount: 0,
          qc: {
            awaitingSlice: 0,
            waiting: 0,
            passed: 0,
            risk: 0,
            rejected: 0,
            unavailable: 0,
          },
          stages: taskStageOrder.map((stage) => ({
            stage,
            notStarted: 0,
            waiting: 0,
            running: 0,
            succeeded: 0,
            risk: 0,
            isolated: 0,
            cancelled: 0,
            blocked: 0,
            failed: 0,
            unavailable: 0,
          })),
          unavailableSources: [],
        },
        selectedTaskId: null,
        selected: null,
      } satisfies DashboardTaskStatus,
    };
  }, [window.to]);
  const taskStatusData = unscopedAccount
    ? unscopedData.taskStatus
    : taskStatus.data;
  const queries = [taskStatus, analytics] as const;
  const fatal = queries.every(
    (query) => query.error && query.data === undefined,
  );
  const pageState: PageStateKind | "ready" = capabilities.loading
    ? "loading"
    : unscopedAccount
      ? "ready"
      : !scope
        ? "feature-unavailable"
        : capabilities.failed || !routeAllowed
          ? "forbidden"
          : fatal
            ? stateFromError(taskStatus.error ?? analytics.error)
            : "ready";
  const taskStatusState = unscopedAccount ? "ready" : queryState(taskStatus);
  const analyticsState = unscopedAccount ? "ready" : queryState(analytics);

  const countFormatter = new Intl.NumberFormat("zh-CN");
  const percentFormatter = new Intl.NumberFormat("zh-CN", { style: "percent", maximumFractionDigits: 1 });
  const ALL_TASKS_VALUE = "__all_tasks__";
  const selectedTask = taskStatusData?.selected ?? null;
  const activeQc = selectedTask?.qc ?? taskStatusData?.pipeline.qc;
  const activeStages = selectedTask?.stages ?? taskStatusData?.pipeline.stages ?? [];
  const packageTotal = selectedTask
    ? selectedTask.task.receivedCount
    : (taskStatusData?.pipeline.packageCount ?? 0);
  const taskTotal = selectedTask ? 1 : (taskStatusData?.pipeline.taskCount ?? 0);
  const analyticsData = analytics.data?.analytics;
  const ingestedEpisodes = (analyticsData?.buckets ?? []).reduce((sum, bucket) => sum + bucket.episodes, 0);
  const ingestedSeconds = (analyticsData?.buckets ?? []).reduce((sum, bucket) => sum + bucket.seconds, 0);
  const outcomes = analyticsData?.outcomes;
  const modelQc = analyticsData?.model_qc;
  const passCount = outcomes !== undefined ? (outcomes.PASS ?? 0) : (activeQc?.passed ?? 0);
  const riskCount = outcomes !== undefined ? (outcomes.RISK ?? 0) : (activeQc?.risk ?? 0);
  const rejectCount = outcomes !== undefined ? (outcomes.REJECT ?? 0) : (activeQc?.rejected ?? 0);
  const qcEvaluated = passCount + riskCount + rejectCount;
  const annotationStage = activeStages.find((stage) => stage.stage === "ANNOTATION");
  const pendingAnnotationCount = annotationStage
    ? annotationStage.waiting + annotationStage.running
    : 0;
  const qcSegments = qcEvaluated > 0
    ? [
        { key: "pass", label: "通过", value: passCount, color: "#10B981" },
        { key: "risk", label: "风险", value: riskCount, color: "#F59E0B" },
        { key: "reject", label: "拒绝", value: rejectCount, color: "#EF4444" },
      ]
    : [{ key: "empty", label: "暂无", value: 1, color: "#E2E8F0" }];

  const readyContent = (
    <div className={styles.contentStack}>
      <section className={styles.kpiGrid} aria-label="关键运行指标">
        <article className={styles.kpiCard}>
          <div className={styles.kpiTop}>
            <span className={styles.kpiLabel}>采集数据包</span>
          </div>
          <strong className={styles.kpiValue}>{countFormatter.format(packageTotal)}</strong>
          <div className={styles.kpiMeta}>
            <span className={styles.kpiSub}>
              {selectedTask
                ? `当前任务 ${selectedTask.task.taskCode}${selectedTask.task.target?.packageCount ? ` · 目标 ${countFormatter.format(selectedTask.task.target.packageCount)} 个` : ""}`
                : `${countFormatter.format(taskTotal)} 个采集任务汇总`}
            </span>
          </div>
        </article>
        <article className={styles.kpiCard}>
          <div className={styles.kpiTop}>
            <span className={styles.kpiLabel}>入库总时长</span>
          </div>
          <strong className={styles.kpiValue}>
            {ingestedSeconds > 0 ? formatMediaDuration({ durationSec: ingestedSeconds }) : "0 秒"}
          </strong>
          <div className={styles.kpiMeta}>
            <span className={styles.kpiSub}>
              本时段已入库 {countFormatter.format(ingestedEpisodes)} 条
            </span>
          </div>
        </article>
        <article className={styles.kpiCard}>
          <div className={styles.kpiTop}>
            <span className={styles.kpiLabel}>质检通过率</span>
          </div>
          <strong className={styles.kpiValue}>
            {qcEvaluated > 0 ? percentFormatter.format(passCount / qcEvaluated) : "暂无"}
          </strong>
          <div className={styles.kpiMeta}>
            <ProportionalBar height={4} ariaLabel="质检通过率分布" segments={qcSegments} />
            <span className={styles.kpiSub}>
              {qcEvaluated > 0
                ? `${countFormatter.format(passCount)} 通过 · ${countFormatter.format(riskCount + rejectCount)} 风险/拒绝`
                : "本时段暂无质检判定结果"}
            </span>
            {modelQc && modelQc.total_checked > 0 ? (
              <Link className={styles.kpiLink} to="/model-qc?tab=checked&result=Reject">
                模型质检已检 {countFormatter.format(modelQc.total_checked)} 条 · 不合格{" "}
                {countFormatter.format(modelQc.rejected)} 条
              </Link>
            ) : null}
          </div>
        </article>
        <article className={styles.kpiCard}>
          <div className={styles.kpiTop}>
            <span className={styles.kpiLabel}>待标注积压</span>
            <Link className={styles.kpiLink} to={dataAnnotationRoutes.annotate}>
              去标注 <ArrowRight size={13} aria-hidden="true" />
            </Link>
          </div>
          <strong className={styles.kpiValue}>{countFormatter.format(pendingAnnotationCount)} 条</strong>
          <div className={styles.kpiMeta}>
            <span className={styles.kpiSub}>
              当前等待或进行中标注条目
            </span>
          </div>
        </article>
      </section>
      {renderRegion(
        taskStatusState,
        "数据生产链路",
        taskStatus.error,
        taskStatusData ? (
          <AssetCapacityBoard
            key={`${scopeKey}:${taskStatusData.selectedTaskId ?? "all"}`}
            scope={scope ?? undefined}
            taskStatus={taskStatusData}
            hideTaskSelector={taskStatusData.tasks.length > 0}
            onTaskChange={(taskId) =>
              setSearchParams(
                dashboardQueryCodec.build({
                  ...search,
                  taskId: taskId ?? undefined,
                }),
              )
            }
          />
        ) : null,
        () => void taskStatus.refetch(),
      )}
      {renderRegion(
        analyticsState,
        "时段统计",
        analytics.error,
        <>
          <AnalyticsPanel data={analytics.data?.analytics} window={window} />
          <ModelQcOverviewCard summary={modelQc} />
        </>,
        () => void analytics.refetch(),
      )}
      <nav className={styles.quickActionsGrid} aria-label="快捷业务入口">
        <Link className={styles.quickActionCard} to="/data-trim">
          <span className={styles.quickActionLeft}>
            <span className={styles.quickActionIcon} aria-hidden="true">
              <Scissors size={18} />
            </span>
            <span className={styles.quickActionText}>
              <strong>数据裁剪</strong>
              <span>批量检测并裁剪首尾无效静止段，查看裁剪明细</span>
            </span>
          </span>
          <ArrowRight size={16} className={styles.quickActionArrow} aria-hidden="true" />
        </Link>
        <Link className={styles.quickActionCard} to="/model-qc">
          <span className={styles.quickActionLeft}>
            <span className={styles.quickActionIcon} aria-hidden="true">
              <ShieldCheck size={18} />
            </span>
            <span className={styles.quickActionText}>
              <strong>
                模型质检
                {modelQc && modelQc.rejected > 0 ? (
                  <small style={{ marginLeft: 6, color: "#dc2626", fontWeight: 600 }}>
                    {countFormatter.format(modelQc.rejected)} 条不合格
                  </small>
                ) : null}
              </strong>
              <span>查看模型语义质检结果、不合格原因与质检报告</span>
            </span>
          </span>
          <ArrowRight size={16} className={styles.quickActionArrow} aria-hidden="true" />
        </Link>
        <Link className={styles.quickActionCard} to={dataAnnotationRoutes.annotate}>
          <span className={styles.quickActionLeft}>
            <span className={styles.quickActionIcon} aria-hidden="true">
              <Tags size={18} />
            </span>
            <span className={styles.quickActionText}>
              <strong>人工标注</strong>
              <span>进入多路同步工作台完成 Tag 与审核提交</span>
            </span>
          </span>
          <ArrowRight size={16} className={styles.quickActionArrow} aria-hidden="true" />
        </Link>
        <Link className={styles.quickActionCard} to="/manual/issues">
          <span className={styles.quickActionLeft}>
            <span className={styles.quickActionIcon} aria-hidden="true">
              <TriangleAlert size={18} />
            </span>
            <span className={styles.quickActionText}>
              <strong>问题数据</strong>
              <span>集中处理质检风险、失败与隔离数据</span>
            </span>
          </span>
          <ArrowRight size={16} className={styles.quickActionArrow} aria-hidden="true" />
        </Link>
      </nav>
    </div>
  );

  const firstError = queries.find((query) => query.error)?.error;
  const blockingState: PageStateKind =
    pageState === "ready" ? "error" : pageState;
  const asOf = analytics.data?.as_of ?? taskStatusData?.asOf;
  const refreshing = queries.some(
    (query) => query.isFetching && query.data !== undefined,
  );

  return (
    <section className={styles.page} data-page-id="P01">
      <StandardPageScaffold
        header={{
          title: "工作台",
          breadcrumbs: [{ key: "dashboard", label: "工作台" }],
          actions: (
            <>
              <span className={styles.statusPill} data-syncing={refreshing ? "true" : undefined}>
                <i className={styles.statusDot} aria-hidden="true" />
                <span>{refreshing ? "同步中" : "正常"}</span>
                <span aria-hidden="true">·</span>
                <time
                  className={styles.asOfInline}
                  dateTime={asOf}
                  title={fullDateTime(asOf)}
                >
                  {formatAsOf(asOf)}
                </time>
              </span>
              {taskStatusData && taskStatusData.tasks.length > 0 ? (
                <Select
                  className={styles.headerTaskSelect}
                  aria-label="筛选采集任务"
                  value={taskStatusData.selectedTaskId ?? ALL_TASKS_VALUE}
                  options={[
                    {
                      value: ALL_TASKS_VALUE,
                      label: `全部任务（${countFormatter.format(taskStatusData.tasks.length)}）`,
                    },
                    ...taskStatusData.tasks.map((task) => ({
                      value: task.taskId,
                      label: `${task.taskCode} · ${task.name}`,
                    })),
                  ]}
                  onChange={(value) =>
                    setSearchParams(
                      dashboardQueryCodec.build({
                        ...search,
                        taskId: value === ALL_TASKS_VALUE ? undefined : value,
                      }),
                    )
                  }
                />
              ) : null}
              <TimeRangeFilter
                label="工作台统计时间段"
                required
                maxDays={31}
                range={window}
                onChange={(range) => {
                  if (range)
                    setSearchParams(
                      dashboardQueryCodec.build({
                        ...search,
                        ...range,
                        range: "custom",
                      }),
                    );
                }}
              />
              {browserFixtureEnabled ? (
                <span className={styles.fixtureBadge}>测试数据</span>
              ) : null}
              <Button
                icon={<RefreshCw aria-hidden="true" size={16} />}
                aria-label="刷新工作台"
                disabled={!scope}
                loading={refreshing}
                onClick={() => {
                  const next = new Date(Math.floor(Date.now() / 1_000) * 1_000);
                  if (
                    search.range === "custom" ||
                    next.getTime() === anchor.getTime()
                  ) {
                    void Promise.all(queries.map((query) => query.refetch()));
                  } else {
                    // Changing the window starts a new analytics query.
                    setAnchor(next);
                    void taskStatus.refetch();
                  }
                }}
              >
                刷新
              </Button>
              <Link className={styles.uploadCta} to={dataUploadRoutes.newUpload}>
                <Plus size={15} aria-hidden="true" />
                <span>上传数据</span>
              </Link>
            </>
          ),
        }}
        state={
          pageState === "ready" ? (
            readyContent
          ) : (
            <PageState
              state={blockingState}
              label="工作台"
              layout="dashboard"
              requestId={requestId(firstError)}
              onRetry={
                fatal
                  ? () =>
                      void Promise.all(queries.map((query) => query.refetch()))
                  : undefined
              }
            />
          )
        }
      />
    </section>
  );
}

export default DashboardPage;
