import { Button, Card, Typography } from "antd";
import { Link } from "react-router-dom";
import type { DatasetId } from "../../../entities/dataset";
import type { DatasetVersion, DatasetVersionId } from "../../../entities/dataset-version";
import type {
  DatasetBootstrapVm,
  EpisodeListItemVm,
  useDatasetVersionCapacityQuery,
  useDatasetVersionSourceProvenanceQuery,
  useDatasetVersionsQuery,
  useVersionEpisodesQuery,
} from "../../../features/datasets/api";
import { routes } from "../../../features/datasets/model/routing";
import {
  DatasetCursorPager,
  EpisodeTable,
  SourceTable,
  VersionTable,
} from "../../../features/datasets/components/DatasetTables";
import type { useCapabilities } from "../../../shared/auth/use-capabilities";
import {
  formatEffectiveDuration,
  formatStorageSize,
} from "../../../shared/lib/metric-presentation";
import {
  MetricCard,
  PageState,
  StatusTag,
  domainErrorRequestId,
  pageStateForDomainError,
} from "../../../shared/ui";
import type { DatasetDetailSearch } from "../model/query-codec";
import {
  EpisodeFilters,
  SourceFilters,
  VersionFilters,
} from "./DatasetFilterBars";
import styles from "../styles.module.css";

export interface DatasetDetailTabContentProps {
  search: DatasetDetailSearch;
  datasetId: DatasetId;
  chosenVersionId: DatasetVersionId;
  hasChosenVersion: boolean;
  canPublishCollection: boolean;
  baseLanceVersion: string | null;
  publicationContext: string;
  data: DatasetBootstrapVm;
  displayedCapacity: {
    readonly sourceBytes: string | null;
    readonly requiredPhysicalBytes: string | null;
    readonly actualOssBytes: string | null;
  };
  capacityLoading: boolean;
  canReadEpisodes: boolean;
  selectedEpisode?: EpisodeListItemVm;
  locationSearch: string;
  locationPathname: string;
  capabilities: ReturnType<typeof useCapabilities>;
  versions: ReturnType<typeof useDatasetVersionsQuery>;
  episodes: ReturnType<typeof useVersionEpisodesQuery>;
  sources: ReturnType<typeof useDatasetVersionSourceProvenanceQuery>;
  capacity: ReturnType<typeof useDatasetVersionCapacityQuery>;
  applySearch: (changes: Partial<DatasetDetailSearch>, replace?: boolean) => void;
  navigate: (to: string) => void;
  setPublishContext: (context: string | null) => void;
  openViewer: (episode: EpisodeListItemVm) => void;
}

export function DatasetDetailTabContent({
  search,
  datasetId,
  chosenVersionId,
  hasChosenVersion,
  canPublishCollection,
  baseLanceVersion,
  publicationContext,
  data,
  displayedCapacity,
  capacityLoading,
  canReadEpisodes,
  selectedEpisode,
  locationPathname,
  locationSearch,
  capabilities,
  versions,
  episodes,
  sources,
  capacity,
  applySearch,
  navigate,
  setPublishContext,
  openViewer,
}: DatasetDetailTabContentProps) {
  const location = { pathname: locationPathname, search: locationSearch };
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
              state={pageStateForDomainError(versions.error)}
              requestId={domainErrorRequestId(versions.error)}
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
                    state={pageStateForDomainError(episodes.error)}
                    requestId={domainErrorRequestId(episodes.error)}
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
          state={pageStateForDomainError(sources.error)}
          requestId={domainErrorRequestId(sources.error)}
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
        state={pageStateForDomainError(capacity.error)}
        requestId={domainErrorRequestId(capacity.error)}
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

}
