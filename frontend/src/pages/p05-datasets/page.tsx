import { useQuery } from "@tanstack/react-query";
import { Alert, Button } from "antd";
import { Plus, RefreshCw } from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import type { DatasetId } from "../../entities/dataset";
import type { DatasetVersionId } from "../../entities/dataset-version";
import type { EpisodeId } from "../../entities/episode";
import {
  useCreateDatasetMutation,
  useDatasetFacetsQuery,
  useDatasetsPageCapabilitiesQuery,
  useDatasetSummaryQuery,
  useDatasetsQuery,
  type DatasetListItemVm,
  type EpisodeListItemVm,
} from "../../features/datasets/api";
import { routes } from "../../features/datasets/model/routing";
import { useCapabilities } from "../../shared/auth/use-capabilities";
import { useShellStore } from "../../shared/scope/shell-store";
import {
  CursorPager,
  PageState,
  StandardPageScaffold,
  type MetricState,
  type PageStateKind,
} from "../../shared/ui";
import {
  CreateDatasetDialog,
  type CreateDatasetDraft,
} from "./components/CreateDatasetDialog";
import { DatasetInlineToolbar } from "./components/DatasetInlineToolbar";
import { DatasetTable } from "./components/DatasetTable";
import { SelectedDatasetSummary } from "./components/SelectedDatasetSummary";
import { TaskDatasetWorkspace } from "./components/TaskDatasetPanel";
import {
  collectionTaskGateway,
  type CollectionTaskPackage,
  type CollectionTaskScope,
} from "../../features/collection-tasks/api";
import datasetsQueryCodec, { type DatasetsSearch } from "./query-codec";
import {
  datasetCountLabel,
  hasFilters,
  listState,
  nextIdempotencyKey,
  requestId,
  safeMutationError,
} from "./datasets-helpers";
import styles from "./styles.module.css";

export function DatasetsPage() {
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const search = useMemo(() => datasetsQueryCodec.parse(params), [params]);
  const canonicalSearch = useMemo(
    () => datasetsQueryCodec.canonicalize(params),
    [params],
  );
  const shouldCanonicalize =
    params.has("channels") ||
    params.has("channelMatch") ||
    (params.has("workflowState") && search.workflowState === undefined) ||
    (params.has("task") && params.get("task") !== (search.task ?? "")) ||
    (params.has("after") && params.has("before"));
  const rawCollectionTaskId = params.get("collectionTaskId");
  const collectionTaskParamInvalid =
    rawCollectionTaskId !== null && search.collectionTaskId === undefined;
  const collectionTaskId = search.collectionTaskId;
  const capabilities = useCapabilities();
  const shellScope = useShellStore((state) => state.scope);
  const unscopedAccount = useShellStore(
    (state) =>
      state.bootstrapLoaded &&
      !state.authorizationFailed &&
      state.scope === null,
  );
  const canRead = capabilities.has("dataset.read");
  const canReadEpisodes = capabilities.has("episode.read");
  const listEnabled =
    Boolean(shellScope?.projectId) && canRead &&
    (!collectionTaskId || canReadEpisodes) &&
    !collectionTaskParamInvalid;
  const ancillaryQueriesEnabled = listEnabled && !collectionTaskId;
  const query = useDatasetsQuery(search, listEnabled);
  const collectionTaskScope = useMemo<CollectionTaskScope | null>(
    () =>
      collectionTaskId && shellScope?.projectId && shellScope.regionCode
        ? {
            organizationId: shellScope.organizationId,
            projectId: shellScope.projectId,
            regionCode: shellScope.regionCode,
          }
        : null,
    [collectionTaskId, shellScope],
  );
  const packageQuery = useQuery({
    queryKey: [
      "collection-task-packages",
      collectionTaskId,
      collectionTaskScope,
    ],
    enabled:
      listEnabled && collectionTaskScope !== null && Boolean(collectionTaskId),
    queryFn: ({ signal }) =>
      collectionTaskGateway.packages(
        collectionTaskScope as CollectionTaskScope,
        collectionTaskId as string,
        signal,
      ),
    staleTime: 5_000,
    refetchInterval: (current) =>
      current.state.data?.items.some(
        (item) =>
          item.state === "PENDING_QC" ||
          item.state === "PROCESSING" ||
          item.state === "RETRY_PENDING",
      )
        ? 5_000
        : false,
  });
  const summary = useDatasetSummaryQuery(search, ancillaryQueriesEnabled);
  const facets = useDatasetFacetsQuery(search, ancillaryQueriesEnabled);
  const pageCapabilities = useDatasetsPageCapabilitiesQuery(
    ancillaryQueriesEnabled,
  );
  const createMutation = useCreateDatasetMutation();
  const [createOpen, setCreateOpen] = useState(false);
  const [createIntentKey, setCreateIntentKey] = useState<string | null>(null);
  const [createdDatasetId, setCreatedDatasetId] = useState<DatasetId | null>(
    null,
  );
  const [selectedDatasetId, setSelectedDatasetId] = useState<DatasetId | null>(
    null,
  );
  const summaryPaneRef = useRef<HTMLElement>(null);

  const selectDataset = useCallback((datasetId: DatasetId) => {
    setSelectedDatasetId(datasetId);
    if (!window.matchMedia("(max-width: 1220px)").matches) return;
    const behavior = window.matchMedia("(prefers-reduced-motion: reduce)")
      .matches
      ? "auto"
      : "smooth";
    window.requestAnimationFrame(() => {
      summaryPaneRef.current?.scrollIntoView({ behavior, block: "start" });
    });
  }, []);

  useEffect(() => {
    if (!shouldCanonicalize || params.toString() === canonicalSearch) return;
    void navigate(
      canonicalSearch ? `/datasets?${canonicalSearch}` : "/datasets",
      {
        replace: true,
      },
    );
  }, [canonicalSearch, navigate, params, shouldCanonicalize]);

  const change = useCallback(
    (changes: Partial<DatasetsSearch>) => {
      const next = datasetsQueryCodec.withChanges(search, changes);
      void navigate(routes.datasets.build(next), { replace: true });
    },
    [navigate, search],
  );

  const openCreate = () => {
    createMutation.reset();
    setCreateIntentKey(nextIdempotencyKey());
    setCreateOpen(true);
  };

  const closeCreate = () => {
    if (createMutation.isPending) return;
    setCreateOpen(false);
    setCreateIntentKey(null);
  };

  const submitCreate = (draft: CreateDatasetDraft) => {
    if (!createIntentKey) return;
    createMutation.mutate(
      {
        idempotencyKey: createIntentKey,
        command: {
          name: draft.name,
          folder_path: [...draft.folderPath],
          description: draft.description,
          labels: [...draft.labels],
        },
      },
      {
        onSuccess: (created) => {
          setCreateOpen(false);
          setCreateIntentKey(null);
          setCreatedDatasetId(created.dataset_id as DatasetId);
          void navigate(
            routes.datasets.build({
              ...search,
              after: undefined,
              before: undefined,
            }),
            {
              replace: true,
            },
          );
        },
      },
    );
  };

  const canCreate =
    !capabilities.loading &&
    !capabilities.failed &&
    capabilities.has("dataset.create") &&
    !pageCapabilities.isFetching &&
    pageCapabilities.data?.allowedActions.includes("CREATE_DATASET") === true;

  const openDataset = useCallback(
    (datasetId: DatasetId) => {
      void navigate(
        routes.datasetDetail.build({
          datasetId,
          ...(collectionTaskId
            ? {
                tab: "episodes" as const,
                collectionTaskId,
                returnTo: "/collection-tasks",
              }
            : {}),
        }),
      );
    },
    [collectionTaskId, navigate],
  );
  const openEpisodes = useCallback(
    (item: DatasetListItemVm) => {
      void navigate(
        routes.datasetDetail.build({
          datasetId: item.datasetId,
          tab: "episodes",
          collectionTaskId,
          ...(collectionTaskId
            ? { returnTo: routes.datasets.build({ collectionTaskId }) }
            : {}),
        }),
      );
    },
    [collectionTaskId, navigate],
  );
  const inspectTaskEpisode = useCallback(
    (item: DatasetListItemVm, episode: EpisodeListItemVm) => {
      if (!collectionTaskId) return;
      void navigate(
        routes.datasetDetail.build({
          datasetId: item.datasetId,
          tab: "episodes",
          versionId: episode.versionId,
          collectionTaskId,
          episodeId: episode.episodeId,
          returnTo: routes.datasets.build({ collectionTaskId }),
        }),
      );
    },
    [collectionTaskId, navigate],
  );
  const openTaskEpisodeViewer = useCallback(
    (item: DatasetListItemVm, episode: EpisodeListItemVm) => {
      if (!collectionTaskId) return;
      const detailUrl = routes.datasetDetail.build({
        datasetId: item.datasetId,
        tab: "episodes",
        versionId: episode.versionId,
        collectionTaskId,
        episodeId: episode.episodeId,
        returnTo: routes.datasets.build({ collectionTaskId }),
      });
      void navigate(
        routes.episodeViewer.build({
          datasetId: item.datasetId,
          versionId: episode.versionId,
          episodeId: episode.episodeId,
          returnTo: detailUrl,
        }),
      );
    },
    [collectionTaskId, navigate],
  );
  const openTaskPackageViewer = useCallback(
    (item: CollectionTaskPackage) => {
      if (
        !collectionTaskId ||
        !item.visualizable ||
        !item.dataset_id ||
        !item.version_id ||
        !item.episode_id
      )
        return;
      void navigate(
        routes.episodeViewer.build({
          datasetId: item.dataset_id as DatasetId,
          versionId: item.version_id as DatasetVersionId,
          episodeId: item.episode_id as EpisodeId,
          returnTo: routes.datasets.build({ collectionTaskId }),
        }),
      );
    },
    [collectionTaskId, navigate],
  );

  const summaryState: MetricState = unscopedAccount
    ? "ready"
    : capabilities.loading
      ? "loading"
      : capabilities.failed || !canRead
        ? "forbidden"
        : summary.isPending
          ? "loading"
          : summary.isError
            ? "error"
            : summary.data
              ? "ready"
              : "unknown";
  const resolvedListState: PageStateKind | "ready" = collectionTaskParamInvalid
    ? "not-found"
    : unscopedAccount
      ? "ready"
      : capabilities.loading
        ? "loading"
        : capabilities.failed ||
            !canRead ||
            Boolean(collectionTaskId && !canReadEpisodes)
          ? "forbidden"
          : listState(query, hasFilters(search));
  const selectedDataset =
    query.data?.items.find((item) => item.datasetId === selectedDatasetId) ??
    query.data?.items[0] ??
    null;
  const selectedDatasetPosition = selectedDataset
    ? (query.data?.items.findIndex(
        (item) => item.datasetId === selectedDataset.datasetId,
      ) ?? 0) + 1
    : 0;
  const table = (
    <div className={styles.datasetWorkspace}>
      <div className={styles.datasetListPanel}>
        <DatasetTable
          items={query.data?.items ?? []}
          selectedDatasetId={selectedDataset?.datasetId ?? null}
          canReadEpisodes={capabilities.has("episode.read")}
          onSelect={selectDataset}
          onOpen={openDataset}
          onOpenEpisodes={openEpisodes}
        />
      </div>
      {selectedDataset ? (
        <aside
          ref={summaryPaneRef}
          className={styles.datasetSummaryPane}
          aria-label="数据集摘要面板"
        >
          <SelectedDatasetSummary
            item={selectedDataset}
            position={selectedDatasetPosition}
            total={query.data?.items.length ?? 0}
            canReadEpisodes={capabilities.has("episode.read")}
            onOpen={openDataset}
            onOpenEpisodes={openEpisodes}
          />
        </aside>
      ) : null}
    </div>
  );
  const taskDatasets = query.data?.items ?? [];
  const taskPackages = packageQuery.data?.items ?? [];
  const visualizablePackageCount = taskPackages.filter(
    (item) => item.visualizable,
  ).length;
  const taskTable = collectionTaskId ? (
    <TaskDatasetWorkspace
      collectionTaskId={collectionTaskId}
      collectionTaskScope={collectionTaskScope}
      canReadUpload={capabilities.has("upload.read")}
      taskDatasets={taskDatasets}
      taskPackages={taskPackages}
      visualizablePackageCount={visualizablePackageCount}
      querySuccess={query.isSuccess}
      packageQueryPending={packageQuery.isPending}
      packageQueryError={packageQuery.isError}
      onRetryPackages={() => void packageQuery.refetch()}
      onOpenTaskPackageViewer={openTaskPackageViewer}
      onOpenDataset={openEpisodes}
      onInspectEpisode={inspectTaskEpisode}
      onOpenEpisodeViewer={openTaskEpisodeViewer}
    />
  ) : null;
  const listContent = collectionTaskParamInvalid ? (
    <PageState
      state="not-found"
      title="采集任务参数无效"
      description="collectionTaskId 必须是稳定、不可变的采集任务 ID。"
      action={
        <Button onClick={() => void navigate("/collection-tasks")}>
          返回采集任务
        </Button>
      }
    />
  ) : collectionTaskId && query.isSuccess ? (
    taskTable
  ) : resolvedListState === "ready" ? (
    collectionTaskId ? (
      taskTable
    ) : (
      table
    )
  ) : resolvedListState === "refreshing" ? (
    <PageState state="refreshing" label="数据集列表">
      {collectionTaskId ? taskTable : table}
    </PageState>
  ) : (
    <PageState
      state={resolvedListState}
      label="数据集列表"
      requestId={requestId(query.error)}
      onRetry={query.isError ? () => void query.refetch() : undefined}
      action={
        resolvedListState === "filtered-empty" ? (
          <Button
            onClick={() =>
              void navigate(routes.datasets.build({}), { replace: true })
            }
          >
            清除筛选
          </Button>
        ) : undefined
      }
    />
  );

  return (
    <div className={styles.page} data-page-id="P05">
      <StandardPageScaffold
        header={{
          title: collectionTaskId ? "采集任务数据" : "数据集",
          compact: true,
          breadcrumbs: [
            { key: "assets", label: "数据资产", to: routes.datasets.build() },
            { key: "datasets", label: "数据集" },
          ],
          actions: (
            <div style={{ display: "flex", gap: 8 }}>
              <Button
                icon={<RefreshCw aria-hidden="true" size={16} />}
                loading={
                  query.isFetching ||
                  (collectionTaskId ? packageQuery.isFetching : summary.isFetching)
                }
                disabled={unscopedAccount || !canRead}
                onClick={() => {
                  void query.refetch();
                  if (collectionTaskId) {
                    void packageQuery.refetch();
                  } else {
                    void summary.refetch();
                    void facets.refetch();
                  }
                }}
              >
                刷新
              </Button>
              {!collectionTaskId ? (
                <Button
                  type="primary"
                  icon={<Plus aria-hidden="true" size={16} />}
                  disabled={!canCreate}
                  onClick={openCreate}
                >
                  创建数据集
                </Button>
              ) : null}
            </div>
          ),
        }}
        summary={undefined}
        filters={undefined}
        state={
          <div className={styles.contentStack}>
            {!collectionTaskId ? (
              <DatasetInlineToolbar
                search={search}
                facets={facets.data}
                countLabel={
                  unscopedAccount
                    ? "共 0 个数据集"
                    : datasetCountLabel(
                        summary.data?.datasetCount,
                        summaryState,
                      )
                }
                disabled={
                  capabilities.loading ||
                  capabilities.failed ||
                  (!canRead && !unscopedAccount)
                }
                busy={query.isPending || summary.isPending}
                onApply={change}
                onReset={() =>
                  void navigate(
                    routes.datasets.build({
                      sort: search.sort,
                      limit: search.limit,
                    }),
                    { replace: true },
                  )
                }
              />
            ) : null}
            {!collectionTaskId && pageCapabilities.isError ? (
              <Alert
                type="warning"
                showIcon
                title="页面操作不可用"
                description="列表仍保持只读；创建和批量动作已关闭。"
                action={
                  <Button onClick={() => void pageCapabilities.refetch()}>
                    重试
                  </Button>
                }
              />
            ) : null}
            {!collectionTaskId && facets.isError ? (
              <Alert
                type="warning"
                showIcon
                title="筛选项加载失败"
                description="可以继续使用 URL 中已有筛选或重试此区域。"
                action={
                  <Button onClick={() => void facets.refetch()}>重试</Button>
                }
              />
            ) : null}
            {!collectionTaskId && summary.isError ? (
              <Alert
                type="warning"
                showIcon
                title="数据集总数加载失败"
                description="列表仍可独立使用；总数未使用猜测值。"
                action={
                  <Button onClick={() => void summary.refetch()}>重试</Button>
                }
              />
            ) : null}
            {createdDatasetId ? (
              <Alert
                type="success"
                showIcon
                title="数据集已创建"
                description={
                  <span>
                    <code>{createdDatasetId}</code> 是空 Dataset；没有隐式创建
                    Version。
                  </span>
                }
                action={
                  <Button onClick={() => openDataset(createdDatasetId)}>
                    查看数据集
                  </Button>
                }
              />
            ) : null}
            {listContent}
          </div>
        }
        pagination={
          query.data && query.data.items.length > 0 ? (
            <CursorPager
              pageInfo={{
                startCursor: query.data.pageInfo.before,
                endCursor: query.data.pageInfo.after,
                hasPreviousPage: query.data.pageInfo.hasPreviousPage,
                hasNextPage: query.data.pageInfo.hasNextPage,
              }}
              busy={query.isFetching}
              windowLabel={`当前窗口 ${query.data.items.length} 条`}
              onChange={(cursor) => change(cursor)}
            />
          ) : undefined
        }
      />

      <CreateDatasetDialog
        open={createOpen}
        pending={createMutation.isPending}
        errorMessage={safeMutationError(createMutation.error)}
        onSubmit={submitCreate}
        onCancel={closeCreate}
      />
    </div>
  );
}

export default DatasetsPage;
