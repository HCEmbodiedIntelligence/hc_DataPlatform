import { Button, Grid, Pagination, Select, Typography } from "antd";
import { RefreshCw } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { useSearchParams } from "react-router-dom";
import type { ManualIssueSeverity } from "../../entities/manual-issue";
import {
  type AutoQualityProblem,
  useAutoQualityProblems,
  useManualIssue,
  useManualIssues,
  useManualIssuesPage,
  useResolveManualIssue,
  useTriageManualIssue,
} from "../../features/cleaning/api";
import {
  manualIssuesQueryCodec,
  routes as cleaningRoutes,
} from "../../features/cleaning/routing";
import { useIngestScope } from "../../features/ingest/use-ingest-scope";
import { useCapabilities } from "../../shared/auth/use-capabilities";
import { ResourceLabel } from "../../shared/lib/resource-labels";
import { useShellStore } from "../../shared/scope/shell-store";
import {
  CursorPager,
  DataTable,
  EntityDrawer,
  PageState,
  StandardPageScaffold,
  type PageStateKind,
} from "../../shared/ui";
import { IssueActionModals } from "./IssueActionModals";
import { buildIssueColumns } from "./IssueColumns";
import { IssueDetailPanel } from "./IssueDetail";
import { IssueFiltersBar, IssueSummaryNav } from "./IssueFilters";
import { RawProblemInspectors } from "./RawProblemInspectors";
import {
  type DialogState,
  EMPTY_VIEW_TITLES,
  type WorkView,
  activeWorkView,
  autoProblemRow,
  filteredAutoProblems,
  labelForProblemType,
  manualProblemRow,
  packageKey,
  requestId,
  sortProblemRows,
  stateFromError,
} from "./issue-helpers";
import styles from "./styles.module.css";

export function ManualIssuesPage() {
  const scope = useIngestScope();
  const screens = Grid.useBreakpoint();
  const desktopInspector = Boolean(screens.xxl);
  const capabilities = useCapabilities();
  const unscopedAccount = useShellStore(
    (state) =>
      state.bootstrapLoaded &&
      !state.authorizationFailed &&
      state.scope === null,
  );
  const canRead =
    !unscopedAccount &&
    !capabilities.loading &&
    !capabilities.failed &&
    capabilities.has("manual_issue.read");
  const [params, setParams] = useSearchParams();
  const search = useMemo(() => manualIssuesQueryCodec.parse(params), [params]);
  const effectiveSearch = useMemo(
    () =>
      search.view !== "all" &&
      !search.discarded &&
      !search.status?.length &&
      !search.assigneeId
        ? { ...search, status: ["OPEN"] as const }
        : search,
    [search],
  );
  const summarySearch = useMemo(
    () =>
      manualIssuesQueryCodec.parse(
        manualIssuesQueryCodec.build({
          ...search,
          view: "all",
          discarded: false,
          status: undefined,
          assigneeId: undefined,
          after: undefined,
          before: undefined,
        }),
      ),
    [search],
  );
  const manualSourceAllowed =
    !effectiveSearch.discoverySource?.length ||
    effectiveSearch.discoverySource.some((source) => source !== "AUTO_QC");
  const manualSummarySourceAllowed =
    !summarySearch.discoverySource?.length ||
    summarySearch.discoverySource.some((source) => source !== "AUTO_QC");
  const autoSourceAllowed =
    !effectiveSearch.discoverySource?.length ||
    effectiveSearch.discoverySource.includes("AUTO_QC");
  const manualType = effectiveSearch.problemType?.startsWith("manual:")
    ? effectiveSearch.problemType.slice(7)
    : undefined;
  const manualLeaf = Boolean(manualType && manualSourceAllowed);

  const groupStats = useManualIssuesPage(
    effectiveSearch,
    canRead && manualSourceAllowed,
  );
  const summary = useManualIssuesPage(
    summarySearch,
    canRead && manualSummarySourceAllowed,
  );
  const autoProblems = useAutoQualityProblems(canRead && autoSourceAllowed);
  const detail = useManualIssue(search.issueId, canRead);
  const triage = useTriageManualIssue();
  const resolve = useResolveManualIssue();
  const [dialog, setDialog] = useState<DialogState>(null);
  const rawScopeKey = scope
    ? `${scope.organizationId}:${scope.projectId}:${scope.regionCode}`
    : null;
  const [rawSelection, setRawSelection] = useState<{
    readonly scopeKey: string | null;
    readonly problem: AutoQualityProblem;
  } | null>(null);
  const rawProblem =
    rawSelection && rawSelection.scopeKey === rawScopeKey
      ? (autoProblems.data?.items.find(
          (item) => item.id === rawSelection.problem.id,
        ) ?? rawSelection.problem)
      : null;
  const [reason, setReason] = useState("");
  const [assigneeId, setAssigneeId] = useState("");
  const [severity, setSeverity] = useState<ManualIssueSeverity>("MEDIUM");
  const [resolutionVersionId, setResolutionVersionId] = useState("");
  const [resolutionNote, setResolutionNote] = useState("");

  const filtered = Boolean(
    search.timeRange ||
      search.q ||
      search.datasetId ||
      search.versionId ||
      search.episodeId ||
      search.status?.length ||
      search.issueType?.length ||
      search.severity?.length ||
      search.discoverySource?.length ||
      search.assigneeId,
  );
  const currentReturn = cleaningRoutes.manualIssues.build(effectiveSearch);
  const changing = triage.isPending || resolve.isPending;
  const visibleAutoProblems = useMemo(
    () => filteredAutoProblems(autoProblems.data?.items ?? [], effectiveSearch),
    [autoProblems.data?.items, effectiveSearch],
  );
  const summaryAutoProblems = useMemo(
    () => filteredAutoProblems(autoProblems.data?.items ?? [], summarySearch),
    [autoProblems.data?.items, summarySearch],
  );
  const groups = useMemo(() => {
    const tasks = new Map<
      string,
      { count: number; types: Map<string, number> }
    >();
    const getGroup = (id: string | null | undefined) => {
      const key = id ?? "";
      let group = tasks.get(key);
      if (!group) {
        group = { count: 0, types: new Map() };
        tasks.set(key, group);
      }
      return group;
    };
    const packages = new Map<
      string,
      { taskId: AutoQualityProblem["collectionTaskId"]; codes: Set<string> }
    >();
    for (const problem of visibleAutoProblems) {
      const key = packageKey(problem);
      const member = packages.get(key) ?? {
        taskId: problem.collectionTaskId,
        codes: new Set<string>(),
      };
      for (const code of problem.findingCodes) member.codes.add(code);
      packages.set(key, member);
    }
    for (const member of packages.values()) {
      const group = getGroup(member.taskId);
      group.count++;
      for (const code of member.codes) {
        group.types.set(code, (group.types.get(code) ?? 0) + 1);
      }
    }
    if (manualSourceAllowed) {
      for (const item of groupStats.data?.taskGroups ?? []) {
        const group = getGroup(item.collection_task_id);
        group.count += item.count;
        group.types.set("manual:" + item.issue_type, item.count);
      }
    }
    return tasks;
  }, [visibleAutoProblems, groupStats.data, manualSourceAllowed]);

  const atRoot = search.taskGroup === undefined;
  const atLeaf = !atRoot && Boolean(search.problemType);
  const totalGroupRecords = useMemo(
    () => [...groups.values()].reduce((sum, group) => sum + group.count, 0),
    [groups],
  );
  const smallQueuePreview =
    atRoot && !manualLeaf && totalGroupRecords > 0 && totalGroupRecords < 20;
  const list = useManualIssues(
    manualType ? { ...effectiveSearch, issueType: [manualType] } : effectiveSearch,
    canRead && (manualLeaf || (smallQueuePreview && manualSourceAllowed)),
  );
  const currentTask = groups.get(search.taskGroup ?? "");
  const taskLabel = (id: string) =>
    id ? (
      <>
        任务 <ResourceLabel kind="collection_task" id={id} fallback={id} />
      </>
    ) : (
      "未关联采集任务"
    );

  const groupedItems = useMemo(() => {
    const items = atRoot
      ? [...groups].map(([key, group]) => ({
          key,
          count: group.count,
          types: group.types.size,
        }))
      : [...(currentTask?.types ?? [])].map(([key, count]) => ({
          key,
          count,
          types: 0,
        }));
    return items.sort(
      (a, b) =>
        b.count - a.count ||
        a.key.localeCompare(b.key, "zh-CN", { numeric: true }),
    );
  }, [atRoot, currentTask, groups]);

  const leafRows = useMemo(() => {
    if (!atLeaf) return [];
    if (manualLeaf) return (list.data?.items ?? []).map(manualProblemRow);
    return sortProblemRows(
      visibleAutoProblems
        .filter(
          (p) =>
            (p.collectionTaskId ?? "") === search.taskGroup &&
            p.findingCodes.includes(search.problemType!),
        )
        .map(autoProblemRow),
      search.sort,
    );
  }, [
    atLeaf,
    manualLeaf,
    list.data,
    visibleAutoProblems,
    search.taskGroup,
    search.problemType,
    search.sort,
  ]);

  const totalItems = atLeaf ? leafRows.length : groupedItems.length;
  const pageNumber = Math.min(
    search.groupPage ?? 1,
    Math.max(1, Math.ceil(totalItems / search.limit)),
  );
  const offset = (pageNumber - 1) * search.limit;
  const rows = manualLeaf
    ? leafRows
    : leafRows.slice(offset, offset + search.limit);
  const currentView = activeWorkView(effectiveSearch);
  const inlinePreviewRows = useMemo(() => {
    if (!smallQueuePreview) return [];
    const combined = [
      ...(manualSourceAllowed ? (list.data?.items ?? []).map(manualProblemRow) : []),
      ...(autoSourceAllowed ? visibleAutoProblems.map(autoProblemRow) : []),
    ];
    return sortProblemRows(combined, effectiveSearch.sort);
  }, [
    smallQueuePreview,
    manualSourceAllowed,
    autoSourceAllowed,
    list.data?.items,
    visibleAutoProblems,
    effectiveSearch.sort,
  ]);

  const countWithAutomatic = (
    value: string | undefined,
    automaticCount: number,
  ): string | number | undefined => {
    if (
      !unscopedAccount &&
      ((manualSummarySourceAllowed && summary.isPending) ||
        (autoSourceAllowed && autoProblems.isPending))
    )
      return undefined;
    try {
      return (BigInt(value ?? 0) + BigInt(automaticCount)).toString();
    } catch {
      return automaticCount;
    }
  };

  const update = (
    changes: Parameters<typeof manualIssuesQueryCodec.withChanges>[1],
  ) => {
    setParams(
      manualIssuesQueryCodec.build(
        manualIssuesQueryCodec.withChanges(search, changes),
      ),
    );
  };

  const resetFilters = () => {
    setParams(manualIssuesQueryCodec.build({ returnTo: search.returnTo }));
  };

  const selectWorkView = (view: WorkView) => {
    const statusMap: Record<WorkView, ("OPEN" | "IN_PROGRESS" | "RESOLVED")[] | undefined> = {
      discarded: undefined,
      untriaged: ["OPEN"],
      working: ["IN_PROGRESS"],
      resolved: ["RESOLVED"],
      all: undefined,
    };
    update({
      view: view === "all" ? "all" : undefined,
      taskGroup: undefined,
      problemType: undefined,
      issueId: undefined,
      discarded: view === "discarded",
      groupPage: 1,
      status: statusMap[view],
      assigneeId: undefined,
    });
  };

  useEffect(() => {
    if (!desktopInspector || !search.issueId) return undefined;
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      setParams((currentParams) =>
        manualIssuesQueryCodec.build(
          manualIssuesQueryCodec.withChanges(
            manualIssuesQueryCodec.parse(currentParams),
            { issueId: undefined },
          ),
        ),
      );
    };
    window.addEventListener("keydown", closeOnEscape);
    return () => window.removeEventListener("keydown", closeOnEscape);
  }, [desktopInspector, search.issueId, setParams]);

  const columns = buildIssueColumns({
    manualLeaf,
    currentReturn,
    canPreviewOriginal: (problem) =>
      Boolean(
        scope &&
          (problem.recordingId ||
            (problem.sourceImportId && problem.sourceEpisodeIndex != null)),
      ),
    openRawProblem: (problem) => {
      if (problem) setRawSelection({ scopeKey: rawScopeKey, problem });
    },
    canTriageCapability: capabilities.has("manual_issue.triage"),
    canResolveCapability: capabilities.has("manual_issue.resolve"),
    listFetching: list.isFetching,
    changing,
    onSelectIssue: (issueId) => update({ issueId }),
    onOpenTriage: (issue) => {
      setDialog({ kind: "triage", issue });
      setSeverity(issue.severity);
      setAssigneeId(issue.assignee?.id ?? "");
      setReason("");
    },
    onOpenResolve: (issue) => {
      setDialog({ kind: "resolve", issue });
      setResolutionVersionId("");
      setResolutionNote("");
    },
  });

  const tableColumns =
    search.issueId && desktopInspector
      ? columns.filter(
          (column) => column.id !== "assignee" && column.id !== "updatedAt",
        )
      : columns;

  const dataPending =
    (manualSourceAllowed && groupStats.isPending) ||
    (manualLeaf && list.isPending) ||
    (!manualLeaf &&
      totalItems === 0 &&
      autoSourceAllowed &&
      autoProblems.isPending);
  const dataError =
    (manualLeaf ? list.error : null) ??
    (manualSourceAllowed ? groupStats.error : null) ??
    (!manualLeaf && !totalItems && autoSourceAllowed ? autoProblems.error : null);
  const summaryError =
    (manualSummarySourceAllowed ? summary.error : null) ??
    (autoSourceAllowed ? autoProblems.error : null);
  const dataFetching =
    (manualLeaf && list.isFetching) ||
    (!manualLeaf && autoSourceAllowed && autoProblems.isFetching);

  const listState: PageStateKind | "ready" = unscopedAccount
    ? "ready"
    : capabilities.loading
      ? "loading"
      : !canRead
        ? "forbidden"
        : dataPending
          ? "loading"
          : dataError
            ? stateFromError(dataError)
            : totalItems === 0
              ? filtered
                ? "filtered-empty"
                : "empty"
              : dataFetching
                ? "refreshing"
                : "ready";

  const table = atLeaf ? (
    <DataTable
      columnLayout="stable"
      data={rows}
      columns={tableColumns}
      getRowId={(issue) => issue.id}
      caption="Episode 问题明细"
    />
  ) : (
    <>
      <div className={styles.groupList}>
        {groupedItems.slice(offset, offset + search.limit).map((item) => (
          <button
            key={item.key}
            type="button"
            onClick={() =>
              update(
                atRoot
                  ? { taskGroup: item.key, problemType: undefined }
                  : { problemType: item.key },
              )
            }
          >
            <strong>
              {atRoot ? taskLabel(item.key) : labelForProblemType(item.key)}
            </strong>
            <span>
              {atRoot && `${item.types} 类问题 · `}
              {item.count} 条记录　›
            </span>
          </button>
        ))}
      </div>
      {inlinePreviewRows.length > 0 && (
        <section aria-label="待处理问题明细">
          <DataTable
            columnLayout="stable"
            data={inlinePreviewRows}
            columns={tableColumns}
            getRowId={(issue) => issue.id}
            caption="待处理问题直览"
          />
        </section>
      )}
    </>
  );

  const emptyTitle = currentView
    ? EMPTY_VIEW_TITLES[currentView]
    : "当前筛选没有匹配的问题";

  return (
    <div className={styles.page} data-page-id="P09">
      <StandardPageScaffold
        header={{
          title: "问题数据",
          breadcrumbs: [
            { key: "production", label: "数据生产" },
            { key: "issues", label: "问题数据" },
          ],
          actions: (
            <Button
              icon={<RefreshCw aria-hidden="true" size={16} />}
              loading={dataFetching || summary.isFetching}
              disabled={!canRead || unscopedAccount}
              onClick={() => {
                if (manualSourceAllowed) void list.refetch();
                if (manualSummarySourceAllowed) {
                  void summary.refetch();
                  void groupStats.refetch();
                }
                if (autoSourceAllowed) void autoProblems.refetch();
              }}
            >
              刷新
            </Button>
          ),
        }}
        summary={
          <IssueSummaryNav
            summaryError={summaryError}
            onRetrySummary={() => {
              if (manualSummarySourceAllowed) void summary.refetch();
              if (autoSourceAllowed) void autoProblems.refetch();
            }}
            currentView={currentView}
            summaryCounts={summary.data?.counts}
            summaryAutoProblems={summaryAutoProblems}
            countWithAutomatic={countWithAutomatic}
            onSelectView={selectWorkView}
          />
        }
        filters={
          canRead || unscopedAccount ? (
            <IssueFiltersBar
              search={effectiveSearch}
              filtered={filtered}
              assignees={summary.data?.facets.assignees ?? []}
              onReset={resetFilters}
              onUpdate={update}
              onCommitSearch={(value) =>
                setParams(
                  (current) =>
                    manualIssuesQueryCodec.build(
                      manualIssuesQueryCodec.withChanges(
                        manualIssuesQueryCodec.parse(current),
                        {
                          q: value || undefined,
                          taskGroup: undefined,
                          problemType: undefined,
                        },
                      ),
                    ),
                  { replace: true },
                )
              }
            />
          ) : undefined
        }
        pagination={
          <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
            {manualLeaf && list.data ? (
              <CursorPager
                pageInfo={{
                  startCursor: list.data.pageInfo.before,
                  endCursor: list.data.pageInfo.after,
                  hasPreviousPage: list.data.pageInfo.hasPrevious,
                  hasNextPage: list.data.pageInfo.hasNext,
                }}
                busy={dataFetching}
                windowLabel={`本页 ${rows.length} 个问题`}
                onChange={(request) =>
                  update(
                    "before" in request
                      ? { before: request.before, after: undefined }
                      : { after: request.after, before: undefined },
                  )
                }
              />
            ) : totalItems > 0 ? (
              <Pagination
                size="small"
                current={pageNumber}
                pageSize={search.limit}
                total={totalItems}
                showSizeChanger={false}
                showTotal={(total) =>
                  `共 ${total} ${atRoot ? "个任务分组" : atLeaf ? "条记录" : "类问题"}`
                }
                onChange={(groupPage) => update({ groupPage })}
              />
            ) : null}
            <Select
              aria-label="每页数量"
              size="small"
              style={{ width: 96 }}
              value={search.limit}
              onChange={(value) => update({ limit: value })}
              options={([20, 50, 100] as const).map((value) => ({
                value,
                label: `${value} 条/页`,
              }))}
            />
          </div>
        }
      >
        <div
          className={
            search.issueId && desktopInspector
              ? styles.tableInspectorLayout
              : undefined
          }
        >
          <div className={styles.tableRegion}>
            {!atRoot && (
              <nav aria-label="问题分类" className={styles.groupPath}>
                <button
                  onClick={() =>
                    update({
                      taskGroup: undefined,
                      problemType: undefined,
                      issueId: undefined,
                    })
                  }
                >
                  采集任务
                </button>
                {" "}
                /{" "}
                <button
                  disabled={!atLeaf}
                  onClick={() =>
                    update({ problemType: undefined, issueId: undefined })
                  }
                >
                  {taskLabel(search.taskGroup!)}
                </button>
                {atLeaf && (
                  <>
                    {" "}
                    / <strong>{labelForProblemType(search.problemType!)}</strong>
                  </>
                )}
              </nav>
            )}
            {listState === "ready" || listState === "refreshing" ? (
              <>
                {!manualLeaf && autoSourceAllowed && autoProblems.isError && (
                  <Button onClick={() => void autoProblems.refetch()}>
                    重试加载自动质检记录
                  </Button>
                )}
                {table}
              </>
            ) : (
              <PageState
                state={listState}
                label="问题数据列表"
                title={
                  listState === "empty" || listState === "filtered-empty"
                    ? emptyTitle
                    : undefined
                }
                description={
                  listState === "empty"
                    ? "自动质检发现与标注、审核、数据查看中的人工上报都会进入这里，等待确认、清洗和闭环。"
                    : listState === "filtered-empty"
                      ? "可以切换工作视图，或清除筛选条件后查看其他问题。"
                      : undefined
                }
                requestId={requestId(dataError)}
                onRetry={
                  dataError
                    ? () => {
                        if (manualLeaf) void list.refetch();
                        if (manualSourceAllowed) void groupStats.refetch();
                        if (autoSourceAllowed) void autoProblems.refetch();
                      }
                    : undefined
                }
                action={
                  listState === "filtered-empty" ? (
                    <Button onClick={resetFilters}>清除筛选</Button>
                  ) : undefined
                }
              />
            )}
          </div>
          {search.issueId && desktopInspector ? (
            <aside className={styles.desktopInspector} aria-label="问题详情">
              <header>
                <Typography.Title level={2}>问题详情</Typography.Title>
                <Button
                  type="text"
                  onClick={() => update({ issueId: undefined })}
                >
                  关闭
                </Button>
              </header>
              <IssueDetailPanel
                isPending={detail.isPending}
                error={detail.error}
                data={detail.data}
                returnTo={currentReturn}
                onRetry={() => void detail.refetch()}
              />
            </aside>
          ) : null}
        </div>
      </StandardPageScaffold>

      <RawProblemInspectors
        scope={scope}
        rawScopeKey={rawScopeKey}
        rawProblem={rawProblem}
        problemType={search.problemType}
        canManage={capabilities.has("upload.manage")}
        canReadDataset={capabilities.has("dataset.read")}
        onClose={() => setRawSelection(null)}
      />

      <EntityDrawer
        open={Boolean(search.issueId) && !desktopInspector}
        title="问题详情"
        loading={detail.isPending}
        onClose={() => update({ issueId: undefined })}
      >
        <IssueDetailPanel
          isPending={detail.isPending}
          error={detail.error}
          data={detail.data}
          returnTo={currentReturn}
          onRetry={() => void detail.refetch()}
        />
      </EntityDrawer>

      <IssueActionModals
        dialog={dialog}
        setDialog={setDialog}
        severity={severity}
        setSeverity={setSeverity}
        assigneeId={assigneeId}
        setAssigneeId={setAssigneeId}
        reason={reason}
        setReason={setReason}
        resolutionVersionId={resolutionVersionId}
        setResolutionVersionId={setResolutionVersionId}
        resolutionNote={resolutionNote}
        setResolutionNote={setResolutionNote}
        assignees={summary.data?.facets.assignees ?? []}
        triage={triage}
        resolve={resolve}
      />
    </div>
  );
}

export const Component = ManualIssuesPage;
export default ManualIssuesPage;
