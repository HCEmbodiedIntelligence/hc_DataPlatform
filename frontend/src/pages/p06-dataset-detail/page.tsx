import {
  DatasetDescription,
  ResourceLabel,
  useResourceLabel,
} from "../../shared/lib/resource-labels";
import { useIngestScope } from "../../features/ingest/use-ingest-scope";
import { LeRobotProcessingRecords } from "../../features/ingest/processing/components/LeRobotProcessingRecords";
import { CaptureProgressPanel } from "../../features/collection-tasks/CaptureProgressPanel";
import { Alert, Button, Tabs, Typography } from "antd";
import { RefreshCw } from "lucide-react";
import { useEffect, useState } from "react";
import {
  useLocation,
  useNavigate,
  useParams,
  useSearchParams,
} from "react-router-dom";
import { isDatasetId, type DatasetId } from "../../entities/dataset";
import type { DatasetVersionId } from "../../entities/dataset-version";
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
import { useCapabilities } from "../../shared/auth/use-capabilities";
import { useShellStore } from "../../shared/scope/shell-store";
import {
  formatEffectiveDuration,
  formatStorageSize,
} from "../../shared/lib/metric-presentation";
import {
  DetailPageScaffold,
  CopyableId,
  domainErrorRequestId,
  EntityDrawer,
  PageState,
  pageStateForDomainError,
  StatusTag,
} from "../../shared/ui";
import datasetDetailQueryCodec, {
  type DatasetDetailSearch,
} from "./model/query-codec";
import {
  episodeReviewPresentation,
  episodeSuccessPresentation,
} from "../../features/datasets/episodes/episode-presentation";
import styles from "./styles.module.css";
import { CollectionReleaseDialog } from "./components/CollectionReleaseDialog";
import { DatasetDetailTabContent } from "./components/DatasetDetailTabContent";
import { EpisodeInspector } from "./components/EpisodeInspector";
import { ManualPublishModal } from "./components/ManualPublishModal";
import { workingCollectionId } from "../../features/datasets/api/releases/collection-releases";

const invalidDataset = "dataset_invalid" as DatasetId;
const invalidVersion = "version_invalid" as DatasetVersionId;
const tabs: readonly { id: DatasetDetailTab; label: string }[] = [
  { id: "episodes", label: "Episodes" },
  { id: "overview", label: "概要" },
  { id: "versions", label: "数据版本" },
  { id: "sources", label: "来源" },
  { id: "capacity", label: "容量" },
];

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
          state={pageStateForDomainError(bootstrap.error)}
          requestId={domainErrorRequestId(bootstrap.error)}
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
  const tabContent = (
    <DatasetDetailTabContent
      search={search}
      datasetId={datasetId}
      chosenVersionId={chosenVersionId}
      hasChosenVersion={hasChosenVersion}
      canPublishCollection={canPublishCollection}
      baseLanceVersion={baseLanceVersion}
      publicationContext={publicationContext}
      data={data}
      displayedCapacity={displayedCapacity}
      capacityLoading={capacityLoading}
      canReadEpisodes={canReadEpisodes}
      selectedEpisode={selectedEpisode}
      locationPathname={location.pathname}
      locationSearch={location.search}
      capabilities={capabilities}
      versions={versions}
      episodes={episodes}
      sources={sources}
      capacity={capacity}
      applySearch={applySearch}
      navigate={(to) => void navigate(to)}
      setPublishContext={setPublishContext}
      openViewer={openViewer}
    />
  );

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
      <ManualPublishModal
        open={
          publishOpen &&
          !collectionId &&
          capabilities.has("dataset_version.publish")
        }
        workingVersionId={workingVersionId}
        publicationVersion={publicationVersion}
        baseLanceVersion={baseLanceVersion}
        isPending={publishVersion.isPending}
        isError={publishVersion.isError}
        error={publishVersion.error}
        onChangeVersion={setPublicationVersion}
        onResetError={() => publishVersion.reset()}
        onCancel={() => {
          if (publishVersion.isPending) return;
          setPublishContext(null);
          publishVersion.reset();
        }}
        onConfirm={() => {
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
      />
    </div>
  );
}

export default DatasetDetailPage;
