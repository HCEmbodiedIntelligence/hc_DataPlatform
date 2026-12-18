import {
  DatasetDescription,
  ResourceLabel,
  useResourceLabel,
} from "../../shared/lib/resource-labels";
import { useIngestScope } from "../../features/ingest/use-ingest-scope";
import { LeRobotProcessingRecords } from "../../features/ingest/processing/components/LeRobotProcessingRecords";
import { CaptureProgressPanel } from "../../features/collection-tasks/CaptureProgressPanel";
import { Alert, Button, Card, Input, Modal, Tabs, Typography } from "antd";
import { Eye, RefreshCw, X } from "lucide-react";
import { useEffect, useState } from "react";
import {
  Link,
  useLocation,
  useNavigate,
  useParams,
  useSearchParams,
} from "react-router-dom";
import { isDatasetId, type DatasetId } from "../../entities/dataset";
import type {
  DatasetVersion,
  DatasetVersionId,
} from "../../entities/dataset-version";
import type { EpisodeListItemVm } from "../../features/datasets/api";
import {
  useDatasetBootstrapQuery,
  useDatasetVersionCapacityQuery,
  useDatasetVersionSourceProvenanceQuery,
  useDatasetVersionsQuery,
  usePublishDatasetVersionMutation,
  useVersionEpisodesQuery,
} from "../../features/datasets/api";
import { routes, type DatasetDetailTab } from "../../features/datasets/model/routing";
import { isDomainError } from "../../shared/api/domain-error";
import { useCapabilities } from "../../shared/auth/use-capabilities";
import { useShellStore } from "../../shared/scope/shell-store";
import {
  formatEffectiveDuration,
  formatStorageSize,
} from "../../shared/lib/metric-presentation";
import {
  DetailPageScaffold,
  CopyableId,
  EntityDrawer,
  FilterToolbar,
  PageState,
  StatusTag,
  MetricCard,
  type PageStateKind,
} from "../../shared/ui";
import {
  DatasetCursorPager,
  EpisodeTable,
  SourceTable,
  VersionTable,
} from "../../features/datasets/components/DatasetTables";
import datasetDetailQueryCodec, {
  type DatasetDetailSearch,
} from "./model/query-codec";
import {
  episodeInclusionLabel,
  episodeReviewPresentation,
  episodeSuccessPresentation,
} from "../../features/datasets/episodes/episode-presentation";
import styles from "./styles.module.css";
import { CollectionReleaseDialog } from "./components/CollectionReleaseDialog";
import { workingCollectionId } from "../../features/datasets/api/collection-releases";

const invalidDataset = "dataset_invalid" as DatasetId;
const invalidVersion = "version_invalid" as DatasetVersionId;
const tabs: readonly { id: DatasetDetailTab; label: string }[] = [
  { id: "episodes", label: "Episodes" },
  { id: "overview", label: "概要" },
  { id: "versions", label: "数据版本" },
  { id: "sources", label: "来源" },
  { id: "capacity", label: "容量" },
];

function pageStateForError(error: unknown): PageStateKind {
  if (!isDomainError(error)) return "error";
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

function VersionFilters({
  search,
  onApply,
}: Readonly<{
  search: DatasetDetailSearch;
  onApply: (changes: Partial<DatasetDetailSearch>) => void;
}>) {
  const [draft, setDraft] = useState(() => ({
    q: search.q ?? "",
    kind: search.versionKind ?? "",
    status: search.versionStatus ?? "",
    sort: search.sort ?? "created-desc",
    limit: search.limit,
  }));
  useEffect(() => {
    setDraft({
      q: search.q ?? "",
      kind: search.versionKind ?? "",
      status: search.versionStatus ?? "",
      sort: search.sort ?? "created-desc",
      limit: search.limit,
    });
  }, [
    search.limit,
    search.q,
    search.sort,
    search.versionKind,
    search.versionStatus,
  ]);
  return (
    <FilterToolbar
      label="版本筛选"
      onApply={() =>
        onApply({
          q: draft.q.trim() || undefined,
          versionKind: (draft.kind ||
            undefined) as DatasetDetailSearch["versionKind"],
          versionStatus: (draft.status ||
            undefined) as DatasetDetailSearch["versionStatus"],
          sort: draft.sort,
          limit: draft.limit,
        })
      }
      onReset={() =>
        onApply({
          q: undefined,
          versionKind: undefined,
          versionStatus: undefined,
          sort: "created-desc",
          limit: 20,
        })
      }
    >
      <label className={styles.filterField}>
        搜索
        <input
          placeholder="搜索 Episode 或文件名"
          value={draft.q}
          onChange={(event) =>
            setDraft((value) => ({ ...value, q: event.target.value }))
          }
        />
      </label>
      <label className={styles.filterField}>
        类型
        <select
          value={draft.kind}
          onChange={(event) =>
            setDraft((value) => ({ ...value, kind: event.target.value }))
          }
        >
          <option value="">全部</option>
          <option value="raw">原始数据</option>
          <option value="cleaned">已清洗</option>
        </select>
      </label>
      <label className={styles.filterField}>
        状态
        <select
          value={draft.status}
          onChange={(event) =>
            setDraft((value) => ({ ...value, status: event.target.value }))
          }
        >
          <option value="">全部</option>
          <option value="reviewing">待复核</option>
          <option value="returned">已退回</option>
          <option value="ready">可导出/已就绪</option>
        </select>
      </label>
      <label className={styles.filterField}>
        排序
        <select
          value={draft.sort}
          onChange={(event) =>
            setDraft((value) => ({ ...value, sort: event.target.value }))
          }
        >
          <option value="created-desc">最近创建</option>
          <option value="created-asc">最早创建</option>
          <option value="version-desc">版本降序</option>
          <option value="version-asc">版本升序</option>
        </select>
      </label>
      <label className={styles.filterField}>
        每页
        <select
          value={draft.limit}
          onChange={(event) =>
            setDraft((value) => ({
              ...value,
              limit: Number(event.target.value) as 10 | 20 | 50,
            }))
          }
        >
          <option value="10">10</option>
          <option value="20">20</option>
          <option value="50">50</option>
        </select>
      </label>
    </FilterToolbar>
  );
}

function EpisodeFilters({
  search,
  onApply,
}: Readonly<{
  search: DatasetDetailSearch;
  onApply: (changes: Partial<DatasetDetailSearch>) => void;
}>) {
  const taskLabel = useResourceLabel({
    kind: "collection_task",
    id: search.collectionTaskId ?? "",
  });
  const [draft, setDraft] = useState(() => ({
    q: search.q ?? "",
    task: search.collectionTaskId ?? search.task ?? "",
    success: search.successState ?? "",
    sort: search.sort ?? "ordinal-asc",
    limit: search.limit,
  }));
  useEffect(
    () =>
      setDraft({
        q: search.q ?? "",
        task: search.collectionTaskId ?? search.task ?? "",
        success: search.successState ?? "",
        sort: search.sort ?? "ordinal-asc",
        limit: search.limit,
      }),
    [
      search.collectionTaskId,
      search.limit,
      search.q,
      search.sort,
      search.successState,
      search.task,
    ],
  );
  return (
    <FilterToolbar
      label="Episode 筛选"
      onApply={() =>
        onApply({
          q: draft.q.trim() || undefined,
          task: search.collectionTaskId
            ? undefined
            : draft.task.trim() || undefined,
          successState: (draft.success ||
            undefined) as DatasetDetailSearch["successState"],
          sort: draft.sort,
          limit: draft.limit,
        })
      }
      onReset={() =>
        onApply({
          q: undefined,
          task: undefined,
          successState: undefined,
          sort: "ordinal-asc",
          limit: 20,
        })
      }
    >
      <label className={styles.filterField}>
        搜索
        <input
          placeholder="搜索来源文件名"
          value={draft.q}
          onChange={(event) =>
            setDraft((value) => ({ ...value, q: event.target.value }))
          }
        />
      </label>
      <label className={styles.filterField}>
        任务
        <input
          placeholder="输入任务编号或 ID"
          readOnly={Boolean(search.collectionTaskId)}
          title={
            search.collectionTaskId ? "此任务范围由入口 URL 锁定" : undefined
          }
          value={
            search.collectionTaskId
              ? (taskLabel.data?.label ?? "—")
              : draft.task
          }
          onChange={(event) =>
            search.collectionTaskId
              ? undefined
              : setDraft((value) => ({ ...value, task: event.target.value }))
          }
        />
      </label>
      <label className={styles.filterField}>
        成功状态
        <select
          value={draft.success}
          onChange={(event) =>
            setDraft((value) => ({ ...value, success: event.target.value }))
          }
        >
          <option value="">全部</option>
          <option value="succeeded">成功</option>
          <option value="failed">失败</option>
          <option value="unknown">未知</option>
        </select>
      </label>
      <label className={styles.filterField}>
        排序
        <select
          value={draft.sort}
          onChange={(event) =>
            setDraft((value) => ({ ...value, sort: event.target.value }))
          }
        >
          <option value="ordinal-asc">采集序号</option>
          <option value="started-desc">最近开始</option>
          <option value="started-asc">最早开始</option>
        </select>
      </label>
      <label className={styles.filterField}>
        每页
        <select
          value={draft.limit}
          onChange={(event) =>
            setDraft((value) => ({
              ...value,
              limit: Number(event.target.value) as 10 | 20 | 50,
            }))
          }
        >
          <option value="10">10</option>
          <option value="20">20</option>
          <option value="50">50</option>
        </select>
      </label>
    </FilterToolbar>
  );
}

function SourceFilters({
  search,
  onApply,
}: Readonly<{
  search: DatasetDetailSearch;
  onApply: (changes: Partial<DatasetDetailSearch>) => void;
}>) {
  const [draft, setDraft] = useState(() => ({
    q: search.q ?? "",
    sort: search.sort ?? "registered-desc",
    limit: search.limit,
  }));
  useEffect(
    () =>
      setDraft({
        q: search.q ?? "",
        sort: search.sort ?? "registered-desc",
        limit: search.limit,
      }),
    [search.limit, search.q, search.sort],
  );
  return (
    <FilterToolbar
      label="来源筛选"
      onApply={() =>
        onApply({
          q: draft.q.trim() || undefined,
          sort: draft.sort,
          limit: draft.limit,
        })
      }
      onReset={() =>
        onApply({ q: undefined, sort: "registered-desc", limit: 20 })
      }
    >
      <label className={styles.filterField}>
        搜索
        <input
          value={draft.q}
          onChange={(event) =>
            setDraft((value) => ({ ...value, q: event.target.value }))
          }
        />
      </label>
      <label className={styles.filterField}>
        排序
        <select
          value={draft.sort}
          onChange={(event) =>
            setDraft((value) => ({ ...value, sort: event.target.value }))
          }
        >
          <option value="registered-desc">最近注册</option>
          <option value="registered-asc">最早注册</option>
          <option value="source-name-asc">来源名称</option>
        </select>
      </label>
      <label className={styles.filterField}>
        每页
        <select
          value={draft.limit}
          onChange={(event) =>
            setDraft((value) => ({
              ...value,
              limit: Number(event.target.value) as 10 | 20 | 50,
            }))
          }
        >
          <option value="10">10</option>
          <option value="20">20</option>
          <option value="50">50</option>
        </select>
      </label>
    </FilterToolbar>
  );
}

export function DatasetDetailPage() {
  const rawScope = useIngestScope();
  const { datasetId: rawDatasetId } = useParams();
  const location = useLocation();
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const [compactInspector, setCompactInspector] = useState(
    () => globalThis.innerWidth <= 1440,
  );
  const [publishContext, setPublishContext] = useState<string | null>(null);
  const sessionRevision = useShellStore((state) => state.sessionRevision);
  const authorizationRevision = useShellStore(
    (state) => state.authorization?.roleVersion,
  );
  const [publicationVersion, setPublicationVersion] = useState("");
  const search = datasetDetailQueryCodec.parse(params);
  const rawCollectionTaskId = params.get("collectionTaskId");
  const collectionTaskParamInvalid =
    rawCollectionTaskId !== null && search.collectionTaskId === undefined;
  const capabilities = useCapabilities();
  const valid = isDatasetId(rawDatasetId);
  const validRequest = valid && !collectionTaskParamInvalid;
  const datasetId = valid ? rawDatasetId : invalidDataset;
  const bootstrap = useDatasetBootstrapQuery(
    datasetId,
    validRequest && capabilities.has("dataset.read"),
  );
  const publishVersion = usePublishDatasetVersionMutation();
  const chosenVersionId =
    search.versionId ??
    bootstrap.data?.workingVersionId ??
    bootstrap.data?.suggestedVersionId ??
    bootstrap.data?.currentReadyVersion?.versionId ??
    invalidVersion;
  const hasChosenVersion = chosenVersionId !== invalidVersion;
  const workingVersionId = bootstrap.data?.workingVersionId ?? null;
  const collectionId = workingCollectionId(workingVersionId);
  const publicationContext = JSON.stringify([
    rawScope,
    datasetId,
    workingVersionId,
    sessionRevision,
    authorizationRevision,
  ]);
  const publishOpen = publishContext === publicationContext;
  const canPublishCollection = Boolean(
    collectionId &&
      rawScope &&
      capabilities.has("dataset_version.publish") &&
      capabilities.has("annotation_task.read"),
  );
  const baseLanceVersion =
    workingVersionId?.match(/^version_lance_([1-9][0-9]*)$/u)?.[1] ?? null;
  const versions = useDatasetVersionsQuery(
    datasetId,
    search,
    validRequest &&
      search.tab === "versions" &&
      capabilities.has("dataset_version.read"),
  );
  const canReadEpisodes = capabilities.has("episode.read");
  const episodes = useVersionEpisodesQuery(
    datasetId,
    chosenVersionId,
    search,
    validRequest &&
      search.tab === "episodes" &&
      hasChosenVersion &&
      canReadEpisodes,
  );
  const sources = useDatasetVersionSourceProvenanceQuery(
    datasetId,
    chosenVersionId,
    search,
    validRequest &&
      search.tab === "sources" &&
      hasChosenVersion &&
      capabilities.has("dataset_version.read"),
  );
  const capacity = useDatasetVersionCapacityQuery(
    datasetId,
    chosenVersionId,
    validRequest &&
      hasChosenVersion &&
      capabilities.has("storage.overview.read"),
  );
  useEffect(() => {
    const media = globalThis.matchMedia("(max-width: 1440px)");
    const update = () => setCompactInspector(media.matches);
    update();
    media.addEventListener("change", update);
    return () => media.removeEventListener("change", update);
  }, []);

  const applySearch = (
    changes: Partial<DatasetDetailSearch>,
    replace = false,
  ) => {
    const next = datasetDetailQueryCodec.withChanges(search, changes);
    const serialized = datasetDetailQueryCodec.build(next).toString();
    const base = routes.datasetDetail.build({ datasetId });
    void navigate(serialized ? `${base}?${serialized}` : base, { replace });
  };

  useEffect(() => {
    if (
      !episodes.isSuccess ||
      !search.episodeId ||
      episodes.data.items.some((item) => item.episodeId === search.episodeId)
    )
      return;
    const next = datasetDetailQueryCodec.withChanges(search, {
      episodeId: undefined,
    });
    const serialized = datasetDetailQueryCodec.build(next).toString();
    const base = routes.datasetDetail.build({ datasetId });
    void navigate(serialized ? `${base}?${serialized}` : base, {
      replace: true,
    });
  }, [
    datasetId,
    episodes.data,
    episodes.isSuccess,
    navigate,
    search,
    search.episodeId,
  ]);

  if (!valid)
    return (
      <div className={styles.page} data-page-id="P06">
        <PageState
          state="not-found"
          title="Dataset ID 格式无效"
          description="必须使用稳定、不可变的 Dataset ID。"
        />
      </div>
    );
  if (collectionTaskParamInvalid)
    return (
      <div className={styles.page} data-page-id="P06">
        <PageState
          state="not-found"
          title="采集任务参数无效"
          description="collectionTaskId 必须是稳定、不可变的采集任务 ID。"
        />
      </div>
    );
  if (!capabilities.loading && (capabilities.failed || !capabilities.has("dataset.read")))
    return (
      <div className={styles.page} data-page-id="P06">
        <PageState state="forbidden" />
      </div>
    );
  if (capabilities.loading || bootstrap.isPending)
    return (
      <div className={styles.page} data-page-id="P06">
        <PageState state="loading" label="数据集详情" />
      </div>
    );
  if (bootstrap.isError)
    return (
      <div className={styles.page} data-page-id="P06">
        <PageState
          state={pageStateForError(bootstrap.error)}
          requestId={requestId(bootstrap.error)}
          onRetry={() => void bootstrap.refetch()}
        />
      </div>
    );

  const data = bootstrap.data;
  const selectedEpisode = canReadEpisodes
    ? episodes.data?.items.find(item => item.episodeId === search.episodeId)
    : undefined;
  const openViewer = (episode: EpisodeListItemVm) =>
    void navigate(
      routes.episodeViewer.build({
        datasetId,
        versionId: episode.versionId,
        episodeId: episode.episodeId,
        returnTo: `${location.pathname}${location.search}`,
      }),
    );
  // The version capacity query also supplies the overview and persistent summary.
  // An incomplete import projection must not turn unknown storage into 0 B.
  const displayedCapacity = capacity.data ?? {
    sourceBytes: data.summary.sourceBytes,
    requiredPhysicalBytes:
      data.summary.calculationState === "SETTLED"
        ? data.summary.requiredPhysicalBytes
        : null,
    actualOssBytes: data.summary.actualOssBytes,
  };
  const capacityLoading = capacity.isFetching && !capacity.data;
  const tabContent = (() => {
    if (search.tab === "overview")
      return (
        <div className={styles.stack}>
          <section className={styles.section}>
            <div className={styles.sectionHeader}>
              <div>
                <Typography.Title level={2}>概要</Typography.Title>
              </div>
              <StatusTag
                status={data.dataset.availability}
                label={
                  (
                    {
                      ACTIVE: "启用中",
                      FROZEN: "已冻结",
                      ARCHIVED: "已归档",
                      DELETING: "删除中",
                      FAILED: "异常",
                      UNKNOWN: "未知",
                    } as Record<string, string>
                  )[data.dataset.availability] ?? data.dataset.availability
                }
                tone={
                  data.dataset.availability === "ACTIVE" ? "success" : "warning"
                }
                known={data.dataset.availability !== "UNKNOWN"}
              />
            </div>
            <div
              className={`${styles.metricGrid} ${styles.overviewMetricGrid}`}
            >
              <MetricCard
                label="Episodes"
                value={data.summary.episodeCount}
                basis="授权聚合"
              />
              <MetricCard
                label="有效时长"
                value={formatEffectiveDuration(
                  data.summary.effectiveDurationNs,
                )}
                basis="授权聚合"
              />
              <MetricCard
                label="源数据量"
                value={formatStorageSize(displayedCapacity.sourceBytes)}
                basis="授权聚合"
              />
              <MetricCard
                label="必需物理容量"
                value={
                  displayedCapacity.requiredPhysicalBytes === null
                    ? "--"
                    : formatStorageSize(displayedCapacity.requiredPhysicalBytes)
                }
                state={
                  displayedCapacity.requiredPhysicalBytes === null && capacityLoading
                    ? "loading"
                    : "ready"
                }
                basis={
                  displayedCapacity.requiredPhysicalBytes === null
                    ? "后台统计中"
                    : "当前版本引用文件"
                }
              />
              <MetricCard
                label="实际存储"
                value={
                  displayedCapacity.actualOssBytes === null
                    ? "--"
                    : formatStorageSize(displayedCapacity.actualOssBytes)
                }
                state={
                  displayedCapacity.actualOssBytes === null && capacityLoading
                    ? "loading"
                    : "ready"
                }
                basis={
                  displayedCapacity.actualOssBytes === null
                    ? "后台统计中"
                    : "当前版本引用文件去重统计"
                }
              />
              <MetricCard
                label="待复核"
                value={data.summary.pendingReviewVersionCount}
              />
              <MetricCard
                label="已退回"
                value={data.summary.returnedVersionCount}
              />
              <MetricCard
                label="可处理草稿"
                value={data.summary.actionableDraftCount}
                asOf={new Date(data.summary.calculatedAt).toLocaleString()}
              />
            </div>
          </section>
          <Card
            title="当前已发布版本"
            extra={
              data.currentReadyVersion ? (
                <Button
                  type="primary"
                  onClick={() =>
                    void navigate(
                      routes.versionDetail.build({
                        datasetId,
                        versionId: data.currentReadyVersion!.versionId,
                        returnTo: `${location.pathname}${location.search}`,
                      }),
                    )
                  }
                >
                  打开 {data.currentReadyVersion.displayVersion}
                </Button>
              ) : null
            }
          >
            {data.currentReadyVersion ? (
              <Typography.Paragraph>
                <code title={data.currentReadyVersion.versionId}>
                  {data.currentReadyVersion.displayVersion || `${data.currentReadyVersion.versionId.slice(0, 12)}…`}
                </code>{" "}
                · 数据清单{" "}
                <code title={data.currentReadyVersion.manifestSha256}>
                  {data.currentReadyVersion.manifestSha256.slice(0, 12)}…
                </code>
              </Typography.Paragraph>
            ) : (
              <PageState
                state="empty"
                description="该数据集尚无手动发布的数据集版本。"
              />
            )}
          </Card>
        </div>
      );
    if (search.tab === "versions")
      return (
        <section className={styles.section}>
          <div className={styles.sectionHeader}>
            <div>
              <Typography.Title level={2}>数据集版本</Typography.Title>
            </div>
            {capabilities.has("dataset_version.publish") ? (
              <Button
                type="primary"
                disabled={!baseLanceVersion && !canPublishCollection}
                onClick={() => setPublishContext(publicationContext)}
              >
                手动发布版本
              </Button>
            ) : null}
          </div>
          <VersionFilters search={search} onApply={applySearch} />
          {!capabilities.has("dataset_version.read") ? (
            <PageState state="empty" title="需要数据版本查看权限" />
          ) : versions.isPending ? (
            <PageState state="loading" label="版本列表" />
          ) : versions.isError ? (
            <PageState
              state={pageStateForError(versions.error)}
              requestId={requestId(versions.error)}
              onRetry={() => void versions.refetch()}
            />
          ) : versions.data.items.length === 0 ? (
            <PageState
              state="empty"
              title="尚未发布数据集版本"
              description="Episode 与 Schema 可继续使用内部工作快照；只有点击“手动发布版本”才会生成数据集版本。"
            />
          ) : (
            <>
              <VersionTable
                items={versions.data.items}
                onOpen={(version: DatasetVersion) =>
                  void navigate(
                    routes.versionDetail.build({
                      datasetId,
                      versionId: version.id,
                      tab:
                        version.status === "REVIEWING" ? "review" : "revisions",
                      returnTo: `${location.pathname}${location.search}`,
                    }),
                  )
                }
              />
              <DatasetCursorPager
                page={versions.data}
                busy={versions.isFetching}
                onChange={applySearch}
              />
            </>
          )}
        </section>
      );
    if (search.tab === "episodes")
      return (
        <section className={styles.section}>
          
          {!hasChosenVersion ? (
            <PageState
              state="empty"
              description="尚无处理完成的 Episode，完成后会自动显示，无需手动发布数据集版本。"
            />
          ) : (
            <div className={styles.episodeWorkspace}>
              <fieldset
                className={styles.filterPanel}
                style={{ margin: 0, padding: 0 }}
                disabled={!canReadEpisodes}
                aria-label="Episode 筛选面板"
              >
                <EpisodeFilters search={search} onApply={applySearch} />
              </fieldset>
              <div className={styles.tablePanel}>
                {!canReadEpisodes ? (
                  <PageState state="empty" label="Episode 列表" title="需要 Episode 预览权限"
                    description="获得项目授权后，可在这里浏览 Episode 并打开预览。"
                    action={<Link to="/account/settings?tab=capabilities">申请预览权限</Link>} />
                ) : episodes.isPending ? (
                  <PageState state="loading" label="Episode 列表" />
                ) : episodes.isError ? (
                  <PageState
                    state={pageStateForError(episodes.error)}
                    requestId={requestId(episodes.error)}
                    onRetry={() => void episodes.refetch()}
                  />
                ) : episodes.data.items.length === 0 ? (
                  search.collectionTaskId ? (
                    <PageState
                      state="empty"
                      title="该采集任务暂无数据"
                      description="任务尚未产生可在当前数据集版本中浏览的 Episode。"
                    />
                  ) : (
                    <PageState state="filtered-empty" />
                  )
                ) : (
                  <>
                    <EpisodeTable
                      items={episodes.data.items}
                      onInspect={(episode) =>
                        applySearch({ episodeId: episode.episodeId })
                      }
                      onOpenViewer={openViewer}
                      selectedEpisodeId={selectedEpisode?.episodeId}
                    />
                    <DatasetCursorPager
                      page={episodes.data}
                      busy={episodes.isFetching}
                      onChange={(cursor) =>
                        applySearch({ ...cursor, episodeId: undefined })
                      }
                    />
                    <section
                      className={styles.episodeWindowSummary}
                      aria-label="当前 Episode 数据窗口"
                    >
                      <div>
                        <span>当前窗口</span>
                        <strong>{episodes.data.items.length} 条</strong>
                      </div>
                      <div>
                        <span>当前数据版本</span>
                        <code title={chosenVersionId}>{chosenVersionId}</code>
                      </div>
                    </section>
                  </>
                )}
              </div>
            </div>
          )}
        </section>
      );
    if (search.tab === "sources")
      return !capabilities.has("dataset_version.read") ? (
        <PageState state="empty" title="需要数据版本查看权限" />
      ) : !hasChosenVersion ? (
        <PageState state="empty" />
      ) : sources.isPending ? (
        <PageState state="loading" label="来源证据" />
      ) : sources.isError ? (
        <PageState
          state={pageStateForError(sources.error)}
          requestId={requestId(sources.error)}
          onRetry={() => void sources.refetch()}
        />
      ) : (
        <section className={styles.section}>
          <Typography.Title level={2}>安全来源证据</Typography.Title>
          <SourceFilters search={search} onApply={applySearch} />
          {sources.data.items.length === 0 ? (
            <PageState state="filtered-empty" />
          ) : (
            <>
              <SourceTable items={sources.data.items} />
              <DatasetCursorPager
                page={sources.data}
                busy={sources.isFetching}
                onChange={applySearch}
              />
            </>
          )}
        </section>
      );
    return !capabilities.has("storage.overview.read") ? (
      <PageState
        state="forbidden"
        description="容量事实需要 storage.overview.read。"
      />
    ) : !hasChosenVersion ? (
      <PageState state="empty" />
    ) : capacity.isPending ? (
      <PageState state="loading" label="容量事实" />
    ) : capacity.isError ? (
      <PageState
        state={pageStateForError(capacity.error)}
        requestId={requestId(capacity.error)}
        onRetry={() => void capacity.refetch()}
      />
    ) : (
      <section className={styles.section}>
        <div className={styles.sectionHeader}>
          <Typography.Title level={2}>容量事实</Typography.Title>
          <StatusTag
            status={capacity.data.state}
            label={
              (
                {
                  SETTLED: "已核定",
                  PARTIAL: "部分指标暂缺",
                  CALCULATING: "计算中",
                  FAILED: "统计失败",
                  UNKNOWN: "未知",
                } as Record<string, string>
              )[capacity.data.state] ?? capacity.data.state
            }
            tone={capacity.data.state === "SETTLED" ? "success" : "warning"}
            known
          />
        </div>
        {capacity.data.state === "PARTIAL" ||
        capacity.data.state === "FAILED" ? (
          <PageState
            state="error"
            title="容量事实不完整"
            description="未知值保持为未知，不显示 0。"
            onRetry={() => void capacity.refetch()}
          />
        ) : null}
        <div className={styles.metricGrid}>
          <MetricCard
            label="源数据量"
            value={formatStorageSize(capacity.data.sourceBytes)}
            state={capacity.data.sourceBytes === null ? "unknown" : "ready"}
          />
          <MetricCard
            label="必需物理容量"
            value={formatStorageSize(capacity.data.requiredPhysicalBytes)}
            state={
              capacity.data.requiredPhysicalBytes === null ? "unknown" : "ready"
            }
          />
          <MetricCard
            label="数据集存储容量"
            value={formatStorageSize(capacity.data.actualOssBytes)}
            state={capacity.data.actualOssBytes === null ? "unknown" : "ready"}
          />
        </div>
        <Typography.Paragraph>
          容量按当前版本引用的 Lance
          数据与视频文件去重统计；共享视频只计一次，源数据量单独列示。
          <br />
          统计依据 <code>{capacity.data.basisRevision}</code> ·{" "}
          {new Date(capacity.data.calculatedAt).toLocaleString()}
        </Typography.Paragraph>
      </section>
    );
  })();

  const refreshing =
    bootstrap.isFetching ||
    (search.tab === "versions" && versions.isFetching) ||
    (search.tab === "episodes" && episodes.isFetching) ||
    (search.tab === "sources" && sources.isFetching) ||
    ((search.tab === "capacity" || search.tab === "overview") &&
      capacity.isFetching);

  return (
    <div className={styles.page} data-page-id="P06">
      <DetailPageScaffold
        resourceId={datasetId}
        header={{
          title: data.dataset.name,
          description: data.dataset.description ? (
            <DatasetDescription
              datasetId={datasetId}
              description={data.dataset.description}
            />
          ) : undefined,
          compact: true,
          breadcrumbs: [
            { key: "production", label: "数据生产", to: routes.datasets.build() },
            { key: "datasets", label: "数据集", to: routes.datasets.build() },
            { key: datasetId, label: data.dataset.name },
          ],
          actions: (
            <div style={{ display: "flex", gap: 8 }}>
              <Button
                icon={<RefreshCw aria-hidden="true" size={16} />}
                loading={refreshing}
                onClick={() => {
                  void bootstrap.refetch();
                  if (
                    search.tab === "versions" &&
                    capabilities.has("dataset_version.read")
                  ) {
                    void versions.refetch();
                  } else if (
                    search.tab === "episodes" &&
                    hasChosenVersion &&
                    canReadEpisodes
                  ) {
                    void episodes.refetch();
                  } else if (
                    search.tab === "sources" &&
                    hasChosenVersion &&
                    capabilities.has("dataset_version.read")
                  ) {
                    void sources.refetch();
                  } else if (
                    (search.tab === "capacity" || search.tab === "overview") &&
                    hasChosenVersion &&
                    capabilities.has("storage.overview.read")
                  ) {
                    void capacity.refetch();
                  }
                }}
              >
                刷新
              </Button>
              {search.returnTo ? (
                <Button onClick={() => void navigate(search.returnTo!)}>
                  返回列表
                </Button>
              ) : null}
            </div>
          ),
        }}
        tabs={
          <div className={styles.tabBand}>
            <div className={styles.summaryBar}>
              <div>
                <span>当前已发布版本</span>
                <strong>
                  {data.currentReadyVersion?.displayVersion ?? "—"}
                </strong>
              </div>
              <div>
                <span>Episodes</span>
                <strong>{data.summary.episodeCount}</strong>
              </div>
              <div>
                <span>有效时长</span>
                <strong>
                  {formatEffectiveDuration(data.summary.effectiveDurationNs)}
                </strong>
              </div>
              <div>
                <span>源数据量</span>
                <strong>
                  {formatStorageSize(displayedCapacity.sourceBytes)}
                </strong>
              </div>
              <div>
                <span>实际存储</span>
                <strong>
                  {capacityLoading && displayedCapacity.actualOssBytes === null
                    ? "统计中…"
                    : formatStorageSize(displayedCapacity.actualOssBytes)}
                </strong>
              </div>
            </div>
            <Tabs
              activeKey={search.tab}
              items={tabs.map((tab) => ({ key: tab.id, label: tab.label }))}
              more={{
                icon: (
                  <>
                    <span aria-hidden="true">•••</span>
                    <span className={styles.srOnly}>更多数据集详情标签页</span>
                  </>
                ),
              }}
              onChange={(key) =>
                applySearch({
                  tab: key as DatasetDetailTab,
                  versionId: ["episodes", "sources", "capacity"].includes(key)
                    ? search.versionId
                    : undefined,
                })
              }
            />
          </div>
        }
        inspector={
          !compactInspector && search.tab === "episodes" && selectedEpisode ? (
            <EpisodeInspector
              episode={selectedEpisode}
              onClose={() => applySearch({ episodeId: undefined })}
              onOpenViewer={openViewer}
            />
          ) : undefined
        }
        inspectorLabel="选中 Episode"
      >
        {tabContent}
        {rawScope &&
        capabilities.has("upload.read") &&
        ["overview", "episodes"].includes(search.tab) ? (
          <CaptureProgressPanel
            key={`captures-${datasetId}`}
            compact
            scope={rawScope}
            datasetId={datasetId}
            taskId={search.collectionTaskId}
          />
        ) : null}
        {rawScope &&
        capabilities.has("upload.read") &&
        ["episodes", "overview", "sources"].includes(search.tab) ? (
          <LeRobotProcessingRecords
            key={datasetId}
            compact
            scope={rawScope}
            canManage={capabilities.has("upload.manage")}
            datasetId={datasetId}
          />
        ) : null}
      </DetailPageScaffold>
      <EntityDrawer
        open={Boolean(selectedEpisode) && compactInspector}
        title={<Typography.Title level={2}>Episode 详情</Typography.Title>}
        width="min(360px, 100vw)"
        onClose={() => applySearch({ episodeId: undefined })}
      >
        {selectedEpisode ? (
          <EpisodeInspector
            episode={selectedEpisode}
            onClose={() => applySearch({ episodeId: undefined })}
            onOpenViewer={openViewer}
          />
        ) : null}
      </EntityDrawer>
      {publishOpen && canPublishCollection && collectionId && rawScope ? (
        <CollectionReleaseDialog
          key={publicationContext}
          scope={rawScope}
          datasetId={datasetId}
          collectionId={collectionId}
          onClose={() => setPublishContext(null)}
          onPublished={(release) => {
            setPublishContext(null);
            applySearch({
              tab: "versions",
              versionId: release.version_id as DatasetVersionId,
              after: undefined,
              before: undefined,
            });
          }}
        />
      ) : null}
      <Modal
        title="手动发布数据集版本"
        open={
          publishOpen &&
          !collectionId &&
          capabilities.has("dataset_version.publish")
        }
        okText="发布并定版"
        cancelText="取消"
        confirmLoading={publishVersion.isPending}
        okButtonProps={{
          disabled: !publicationVersion.trim() || !baseLanceVersion,
        }}
        onCancel={() => {
          if (publishVersion.isPending) return;
          setPublishContext(null);
          publishVersion.reset();
        }}
        onOk={() => {
          if (!baseLanceVersion || !publicationVersion.trim()) return;
          void publishVersion
            .mutateAsync({
              datasetId,
              datasetVersion: publicationVersion.trim(),
              baseLanceVersion,
            })
            .then(() => {
              setPublishContext(null);
              setPublicationVersion("");
              publishVersion.reset();
            })
            .catch(() => undefined);
        }}
      >
        <Typography.Paragraph>
          发布会冻结当前工作快照 <code>{workingVersionId ?? "—"}</code>{" "}
          及其已审核 Episode 版本；不会复制底层 Lance
          数据，也不以质检结果生成版本号。
        </Typography.Paragraph>
        <label className={styles.filterField}>
          版本名称
          <Input
            autoFocus
            maxLength={64}
            placeholder="例如 v1.0.0"
            value={publicationVersion}
            onChange={(event) => {
              setPublicationVersion(event.target.value);
              if (publishVersion.isError) publishVersion.reset();
            }}
          />
        </label>
        {publishVersion.isError ? (
          <Alert
            type="error"
            showIcon
            message="发布失败"
            description={
              publishVersion.error instanceof Error
                ? publishVersion.error.message
                : "请检查发布条件后重试。"
            }
          />
        ) : null}
      </Modal>
    </div>
  );
}

function EpisodeInspector({
  episode,
  onClose,
  onOpenViewer,
}: Readonly<{
  episode: EpisodeListItemVm;
  onClose: () => void;
  onOpenViewer: (episode: EpisodeListItemVm) => void;
}>) {
  const success = episodeSuccessPresentation(episode.successState);
  const review = episodeReviewPresentation(
    episode.reviewStatus,
    episode.reviewFindingCount,
  );
  return (
    <div className={styles.drawerBody}>
      <header className={styles.inspectorHero}>
        <span className={styles.episodeOrdinal}>#{episode.ordinal + 1}</span>
        <div>
          <span>选中 Episode</span>
          <Typography.Title level={3}>
            Episode #{episode.ordinal + 1}
          </Typography.Title>
        </div>
        <Button
          className={styles.inspectorCloseButton}
          type="text"
          icon={<X aria-hidden="true" size={18} />}
          aria-label="关闭 Episode 详情"
          onClick={onClose}
        />
      </header>
      <section
        className={styles.inspectorStatusGrid}
        aria-label="Episode 有效性状态"
      >
        <div>
          <span>处理结果</span>
          <StatusTag
            status={episode.successState}
            label={success.label}
            tone={success.tone}
            known={success.known}
          />
        </div>
        <div>
          <span>复核结果</span>
          <StatusTag
            status={episode.reviewStatus}
            label={review.label}
            tone={review.tone}
            known={review.known}
          />
        </div>
      </section>
      <dl>
        <dt>任务</dt>
        <dd>
          <ResourceLabel kind="collection_task" id={episode.task} />
        </dd>
        <dt>机器人</dt>
        <dd>
          {episode.robotId ? (
            <ResourceLabel kind="robot" id={episode.robotId} />
          ) : (
            "未绑定"
          )}
        </dd>
        <dt>存储区域</dt>
        <dd>{episode.storageRegionCode ?? "未知"}</dd>
        <dt>版本纳入</dt>
        <dd>{episodeInclusionLabel(episode.included)}</dd>
      </dl>
      <details>
        <summary>技术信息</summary>
        <CopyableId value={episode.episodeId} label="Episode ID" />
        <CopyableId value={episode.selectedRevisionId} label="Revision ID" />
        <CopyableId value={episode.versionId} label="Version ID" />
      </details>
      <div className={styles.drawerActions}>
        <Button
          type="primary"
          icon={<Eye size={16} />}
          block
          onClick={() => onOpenViewer(episode)}
        >
          打开只读 Viewer
        </Button>
      </div>
    </div>
  );
}

export default DatasetDetailPage;
