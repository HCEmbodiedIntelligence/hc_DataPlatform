import { useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Button, Tabs } from "antd";
import { RefreshCw } from "lucide-react";
import {
  useLocation,
  useNavigate,
  useParams,
  useSearchParams,
} from "react-router-dom";
import { isDatasetId, type DatasetId } from "../../entities/dataset";
import {
  isDatasetVersionId,
  type DatasetVersionId,
} from "../../entities/dataset-version";
import type { EpisodeId } from "../../entities/episode";
import {
  useCreateVersionDiffJobMutation,
  useEpisodeRevisionHistoryQuery,
  useEpisodeRevisionQuery,
  useOperationalInventoryQuery,
  useRequiredStorageQuery,
  useVersionBootstrapQuery,
  useVersionEpisodesQuery,
  useVersionManifestQuery,
  useVersionSchemaQuery,
} from "../../features/datasets/api";
import { RegionState } from "../../features/datasets/components/RegionState";
import { datasetRegionStateForError } from "../../features/datasets/components/error-state";
import { getReviewStatePolicy } from "../../features/datasets/model/review-state-machine";
import { routes, type VersionDetailTab } from "../../features/datasets/model/routing";
import { isDomainError } from "../../shared/api/domain-error";
import { useCapabilities } from "../../shared/auth/use-capabilities";
import { useShellStore } from "../../shared/scope/shell-store";
import {
  DetailPageScaffold,
  MetricCard,
  PageState,
  StatusTag,
} from "../../shared/ui";
import {
  EpisodeHistoryModal,
  RevisionInspectorDrawer,
  VersionDiffModal,
} from "./components/VersionOverlays";
import {
  formText,
  idempotencyKey,
  JobStatus,
  MutationError,
  VersionFactsInspector,
  VersionSummaryBand,
} from "./components/VersionDetailShared";
import {
  EpisodeRevisionTable,
  InventoryTable,
  ManifestCursorPager,
  ManifestTable,
  RequiredStorageTable,
  SchemaChannelTable,
  VersionCursorPager,
} from "./components/VersionDetailTables";
import { VersionExportsTab } from "./components/VersionExportsTab";
import { VersionReviewSection } from "./components/VersionReviewSection";
import versionDetailQueryCodec, {
  type VersionDetailSearch,
} from "./query-codec";
import styles from "./styles.module.css";

const invalidDataset = "dataset_invalid" as DatasetId;
const invalidVersion = "version_invalid" as DatasetVersionId;
const tabs: readonly { id: VersionDetailTab; label: string }[] = [
  { id: "revisions", label: "Episodes" },
  { id: "changes", label: "变更" },
  { id: "review", label: "Review" },
  { id: "manifest", label: "数据清单" },
  { id: "schema", label: "数据结构" },
  { id: "capacity", label: "容量" },
  { id: "exports", label: "导出" },
];

export function VersionDetailPage() {
  const raw = useParams();
  const location = useLocation();
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const search = versionDetailQueryCodec.parse(params);
  const capabilities = useCapabilities();
  const scope = useShellStore((state) => state.scope);
  const scopeKey = useShellStore((state) => state.scopeKey);
  const queryClient = useQueryClient();
  const handledExpiredSnapshot = useRef<string | null>(null);
  const valid = isDatasetId(raw.datasetId) && isDatasetVersionId(raw.versionId);
  const datasetId = valid ? (raw.datasetId as DatasetId) : invalidDataset;
  const versionId = valid
    ? (raw.versionId as DatasetVersionId)
    : invalidVersion;

  const bootstrap = useVersionBootstrapQuery(
    datasetId,
    versionId,
    valid && capabilities.has("dataset_version.read"),
  );
  const episodes = useVersionEpisodesQuery(
    datasetId,
    versionId,
    { ...search, snapshotToken: bootstrap.data?.snapshotToken },
    valid &&
      Boolean(bootstrap.data) &&
      capabilities.has("episode.read") &&
      search.tab === "revisions",
  );
  const revision = useEpisodeRevisionQuery(
    datasetId,
    versionId,
    search.revisionId,
    bootstrap.data?.snapshotToken,
    valid && search.tab === "revisions",
  );
  const manifest = useVersionManifestQuery(
    datasetId,
    versionId,
    { after: search.after, before: search.before, limit: search.limit },
    valid &&
      search.tab === "manifest" &&
      capabilities.has("dataset_version.read"),
  );
  const schema = useVersionSchemaQuery(
    datasetId,
    versionId,
    bootstrap.data?.snapshotToken,
    valid &&
      search.tab === "schema" &&
      capabilities.has("dataset_version.read"),
  );
  const requiredStorage = useRequiredStorageQuery(
    datasetId,
    versionId,
    bootstrap.data?.snapshotToken,
    { after: search.after, before: search.before, limit: search.limit },
    valid &&
      search.tab === "capacity" &&
      capabilities.has("dataset_version.read"),
  );
  const inventory = useOperationalInventoryQuery(
    datasetId,
    versionId,
    bootstrap.data?.operationalRevision,
    { after: search.after, before: search.before, limit: search.limit },
    valid &&
      search.tab === "capacity" &&
      capabilities.has("dataset_version.read"),
  );

  const diffJob = useCreateVersionDiffJobMutation();
  const [diffOpen, setDiffOpen] = useState(false);
  const [diffIntentKey, setDiffIntentKey] = useState<string | null>(null);
  const [jobId, setJobId] = useState<string | null>(null);
  const [compareTo, setCompareTo] = useState("");
  const [exportsFetching, setExportsFetching] = useState(false);
  const [exportsRefreshSignal, setExportsRefreshSignal] = useState(0);
  const [historyEpisodeId, setHistoryEpisodeId] = useState<EpisodeId | null>(
    null,
  );
  const [historyCursor, setHistoryCursor] = useState<{
    after?: string;
    before?: string;
  }>({});
  const history = useEpisodeRevisionHistoryQuery(
    datasetId,
    historyEpisodeId ?? undefined,
    { ...historyCursor, limit: 20 },
    valid && Boolean(historyEpisodeId) && capabilities.has("episode.read"),
  );

  const snapshotExpired = [
    episodes.error,
    revision.error,
    schema.error,
    requiredStorage.error,
  ].some(
    (error) =>
      isDomainError(error) && String(error.code) === "VERSION_SNAPSHOT_EXPIRED",
  );
  useEffect(() => {
    const expiredToken = bootstrap.data?.snapshotToken;
    if (
      !snapshotExpired ||
      !expiredToken ||
      handledExpiredSnapshot.current === expiredToken
    )
      return;
    handledExpiredSnapshot.current = expiredToken;
    void (async () => {
      const sameSnapshot = (query: { queryKey: readonly unknown[] }) =>
        query.queryKey[0] === "datasets" && query.queryKey[4] === expiredToken;
      await queryClient.cancelQueries({ predicate: sameSnapshot });
      queryClient.removeQueries({ predicate: sameSnapshot });
      await bootstrap.refetch();
    })();
  }, [bootstrap, queryClient, snapshotExpired]);

  const applySearch = (changes: Partial<VersionDetailSearch>) => {
    const next = versionDetailQueryCodec.withChanges(search, changes);
    const serialized = versionDetailQueryCodec.build(next).toString();
    const base = routes.versionDetail.build({ datasetId, versionId });
    void navigate(serialized ? `${base}?${serialized}` : base);
  };

  const canExport =
    capabilities.has("dataset_version.publish") && Boolean(scope?.projectId);

  if (!valid)
    return (
      <div className={styles.page} data-page-id="P07">
        <PageState
          state="not-found"
          description="必须提供稳定 Dataset ID 与 Version ID；latest/current 不被接受。"
        />
      </div>
    );
  if (capabilities.loading || bootstrap.isPending)
    return (
      <div className={styles.page} data-page-id="P07">
        <PageState state="loading" label="版本详情" />
      </div>
    );
  if (capabilities.failed || !capabilities.has("dataset_version.read"))
    return (
      <div className={styles.page} data-page-id="P07">
        <PageState state="forbidden" />
      </div>
    );
  if (bootstrap.isError)
    return (
      <div className={styles.page} data-page-id="P07">
        <RegionState
          state={datasetRegionStateForError(bootstrap.error)}
          message={
            bootstrap.error instanceof Error
              ? bootstrap.error.message
              : undefined
          }
          onRetry={() => void bootstrap.refetch()}
        />
      </div>
    );

  const data = bootstrap.data;
  const version = data.version;
  const policy = getReviewStatePolicy(version.status, version.deliveryStatus);
  const reviewAction = data.allowedActions.find(
    (action) => action.action === "REVIEW_VERSION",
  );
  const canReview =
    capabilities.has("dataset_version.review") &&
    reviewAction?.allowed === true;

  const openDiff = () => {
    if (!isDatasetVersionId(compareTo) || compareTo === versionId) return;
    setDiffIntentKey(idempotencyKey("version-diff"));
    setDiffOpen(true);
  };

  const confirmDiff = () => {
    if (
      !isDatasetVersionId(compareTo) ||
      compareTo === versionId ||
      !diffIntentKey
    )
      return;
    diffJob.mutate(
      {
        datasetId,
        versionId,
        compareTo,
        snapshotToken: data.snapshotToken,
        etag: version.etag,
        idempotencyKey: diffIntentKey,
      },
      {
        onSuccess: (result) => {
          setDiffOpen(false);
          setDiffIntentKey(null);
          setJobId(result);
        },
      },
    );
  };

  const refreshing =
    bootstrap.isFetching ||
    (search.tab === "revisions" &&
      (episodes.isFetching || revision.isFetching || history.isFetching)) ||
    (search.tab === "manifest" && manifest.isFetching) ||
    (search.tab === "schema" && schema.isFetching) ||
    (search.tab === "capacity" &&
      (requiredStorage.isFetching || inventory.isFetching)) ||
    (search.tab === "exports" && exportsFetching);

  const handleRefresh = () => {
    void bootstrap.refetch();
    if (search.tab === "revisions") {
      if (capabilities.has("episode.read")) void episodes.refetch();
      if (search.revisionId && bootstrap.data?.snapshotToken) {
        void revision.refetch();
      }
      if (historyEpisodeId && capabilities.has("episode.read")) {
        void history.refetch();
      }
    } else if (
      search.tab === "manifest" &&
      capabilities.has("dataset_version.read")
    ) {
      void manifest.refetch();
    } else if (
      search.tab === "schema" &&
      capabilities.has("dataset_version.read")
    ) {
      void schema.refetch();
    } else if (
      search.tab === "capacity" &&
      capabilities.has("dataset_version.read")
    ) {
      void requiredStorage.refetch();
      void inventory.refetch();
    } else if (search.tab === "exports" && canExport) {
      setExportsRefreshSignal((value) => value + 1);
    }
  };

  return (
    <div className={styles.page} data-page-id="P07">
      <DetailPageScaffold
        resourceId={versionId}
        header={{
          title: version.displayVersion,
          breadcrumbs: [
            { key: "assets", label: "数据资产", to: routes.datasets.build() },
            {
              key: datasetId,
              label: <code>{datasetId}</code>,
              to: routes.datasetDetail.build({ datasetId }),
            },
            { key: versionId, label: version.displayVersion },
          ],
          metadata: (
            <StatusTag
              status={version.status}
              tone={
                version.status === "READY"
                  ? "success"
                  : version.status === "RETURNED"
                    ? "danger"
                    : version.status === "REVIEWING"
                      ? "info"
                      : "warning"
              }
              known={version.status !== "UNKNOWN"}
            />
          ),
          actions: (
            <div style={{ display: "flex", gap: 8 }}>
              <Button
                icon={<RefreshCw aria-hidden="true" size={16} />}
                loading={refreshing}
                onClick={handleRefresh}
              >
                刷新
              </Button>
              {search.returnTo ? (
                <Button onClick={() => void navigate(search.returnTo!)}>
                  返回数据集
                </Button>
              ) : null}
            </div>
          ),
        }}
        tabs={
          <Tabs
            activeKey={search.tab}
            items={tabs.map((tab) => ({ key: tab.id, label: tab.label }))}
            more={{
              icon: (
                <>
                  <span aria-hidden="true">•••</span>
                  <span className={styles.srOnly}>更多版本详情标签页</span>
                </>
              ),
            }}
            onChange={(key) => applySearch({ tab: key as VersionDetailTab })}
          />
        }
        inspector={
          <VersionFactsInspector
            versionId={versionId}
            datasetId={datasetId}
            snapshotToken={data.snapshotToken}
            schemaSnapshotId={schema.data?.snapshot.id}
            operationalRevision={data.operationalRevision}
            status={version.status}
            onOpenManifest={() => applySearch({ tab: "manifest" })}
            onOpenSchema={() => applySearch({ tab: "schema" })}
          />
        }
        inspectorLabel="固定版本事实"
      >
        <div className={styles.stack}>
          <VersionSummaryBand
            kind={version.kind}
            status={version.status}
            deliveryStatus={version.deliveryStatus}
            snapshotToken={data.snapshotToken}
            operationalRevision={data.operationalRevision}
          />
          {policy.unknownEnum ? (
            <PageState state="unknown" description={policy.reason} />
          ) : null}

          {search.tab === "revisions" ? (
            <section className={styles.section}>
              <div className={styles.sectionHeader}>
                <div>
                  <h2>Episodes / Revisions</h2>
                </div>
              </div>
              <form
                className={styles.actions}
                onSubmit={(event) => {
                  event.preventDefault();
                  const form = new FormData(event.currentTarget);
                  applySearch({
                    q: formText(form, "q").trim() || undefined,
                    included:
                      form.get("included") === "all"
                        ? undefined
                        : form.get("included") === "true",
                    hasFinding:
                      form.get("hasFinding") === "all"
                        ? undefined
                        : form.get("hasFinding") === "true",
                    limit: Number(
                      form.get("limit"),
                    ) as VersionDetailSearch["limit"],
                  });
                }}
              >
                <label className={styles.filterField}>
                  搜索
                  <input name="q" defaultValue={search.q} />
                </label>
                <label className={styles.filterField}>
                  Included
                  <select
                    name="included"
                    defaultValue={
                      search.included === undefined
                        ? "all"
                        : String(search.included)
                    }
                  >
                    <option value="all">全部</option>
                    <option value="true">是</option>
                    <option value="false">否</option>
                  </select>
                </label>
                <label className={styles.filterField}>
                  Finding
                  <select
                    name="hasFinding"
                    defaultValue={
                      search.hasFinding === undefined
                        ? "all"
                        : String(search.hasFinding)
                    }
                  >
                    <option value="all">全部</option>
                    <option value="true">有</option>
                    <option value="false">无</option>
                  </select>
                </label>
                <label className={styles.filterField}>
                  每页
                  <select name="limit" defaultValue={search.limit}>
                    <option value="20">20</option>
                    <option value="50">50</option>
                    <option value="100">100</option>
                  </select>
                </label>
                <Button type="primary" htmlType="submit">
                  应用
                </Button>
              </form>
              {episodes.isPending ? (
                <RegionState state="first-loading" />
              ) : episodes.isError ? (
                <RegionState
                  state={datasetRegionStateForError(episodes.error)}
                  onRetry={() => void episodes.refetch()}
                />
              ) : episodes.data.items.length === 0 ? (
                <RegionState state="empty" />
              ) : (
                <>
                  <EpisodeRevisionTable
                    items={episodes.data.items}
                    onInspect={(episode) =>
                      applySearch({ revisionId: episode.selectedRevisionId })
                    }
                    onOpenHistory={(episode) => {
                      setHistoryCursor({});
                      setHistoryEpisodeId(episode.episodeId);
                    }}
                    onOpenViewer={(episode) =>
                      void navigate(
                        routes.episodeViewer.build({
                          datasetId,
                          versionId,
                          episodeId: episode.episodeId,
                          returnTo: `${location.pathname}${location.search}`,
                        }),
                      )
                    }
                  />
                  <VersionCursorPager
                    page={episodes.data}
                    busy={episodes.isFetching}
                    onChange={applySearch}
                  />
                </>
              )}
            </section>
          ) : null}

          <VersionReviewSection
            key={`${scopeKey}:${datasetId}:${versionId}`}
            active={search.tab === "review"}
            datasetId={datasetId}
            versionId={versionId}
            version={version}
            returnLineage={data.returnLineage}
            reviewAction={reviewAction}
            canReview={canReview}
            canPublish={capabilities.has("dataset_version.publish")}
            scopeKey={scopeKey}
            jobId={jobId}
            onJobStarted={setJobId}
            onNavigate={(to) => void navigate(to)}
          />

          {search.tab === "manifest" ? (
            <section className={styles.section}>
              <h2>数据清单摘要</h2>
              {manifest.isPending ? (
                <RegionState state="first-loading" />
              ) : manifest.isError ? (
                <RegionState
                  state={datasetRegionStateForError(manifest.error)}
                  onRetry={() => void manifest.refetch()}
                />
              ) : (
                <>
                  <p>
                    <code>{manifest.data.manifest.manifest_id}</code> · SHA-256{" "}
                    {manifest.data.manifest.sha256}
                  </p>
                  {manifest.data.items.length === 0 ? (
                    <RegionState state="empty" />
                  ) : (
                    <>
                      <ManifestTable items={manifest.data.items} />
                      <ManifestCursorPager
                        pageInfo={manifest.data.page_info}
                        count={manifest.data.items.length}
                        busy={manifest.isFetching}
                        onChange={applySearch}
                      />
                    </>
                  )}
                </>
              )}
            </section>
          ) : null}

          {search.tab === "changes" ? (
            <section className={styles.section}>
              <h2>Version Diff</h2>
              <label className={styles.filterField}>
                比较 Version ID
                <input
                  value={compareTo}
                  onChange={(event) => setCompareTo(event.target.value)}
                />
              </label>
              <Button
                type="primary"
                disabled={
                  !isDatasetVersionId(compareTo) ||
                  compareTo === versionId ||
                  diffJob.isPending
                }
                onClick={openDiff}
              >
                {diffJob.isPending ? "提交中…" : "创建 Diff Job"}
              </Button>
              {diffJob.isError ? <MutationError error={diffJob.error} /> : null}
              {jobId ? <JobStatus jobId={jobId} /> : null}
            </section>
          ) : null}

          {search.tab === "schema" ? (
            <section className={styles.section}>
              <h2>数据结构快照</h2>
              {schema.isPending ? (
                <RegionState state="first-loading" />
              ) : schema.isError ? (
                <RegionState
                  state={datasetRegionStateForError(schema.error)}
                  onRetry={() => void schema.refetch()}
                />
              ) : (
                <>
                  <div className={styles.metricGrid}>
                    <MetricCard
                      label="结构引用"
                      value={`${schema.data.snapshot.type} / ${schema.data.snapshot.id}`}
                    />
                    <MetricCard
                      label="结构版本"
                      value={schema.data.snapshot.version}
                    />
                    <MetricCard
                      label="通道数"
                      value={schema.data.channelCount}
                    />
                    <MetricCard
                      label="SHA-256"
                      value={`${schema.data.snapshot.sha256.slice(0, 16)}…`}
                    />
                  </div>
                  {schema.data.channels.length === 0 ? (
                    <RegionState state="empty" />
                  ) : (
                    <SchemaChannelTable items={schema.data.channels} />
                  )}
                </>
              )}
            </section>
          ) : null}

          {search.tab === "capacity" ? (
            <section className={styles.section}>
              <h2>容量与运营库存</h2>
              <h3>Required storage</h3>
              {requiredStorage.isPending ? (
                <RegionState state="first-loading" />
              ) : requiredStorage.isError ? (
                <RegionState
                  state={datasetRegionStateForError(requiredStorage.error)}
                  onRetry={() => void requiredStorage.refetch()}
                />
              ) : requiredStorage.data.items.length === 0 ? (
                <RegionState state="empty" />
              ) : (
                <>
                  <RequiredStorageTable items={requiredStorage.data.items} />
                  <VersionCursorPager
                    page={requiredStorage.data}
                    busy={requiredStorage.isFetching}
                    onChange={applySearch}
                  />
                </>
              )}
              <h3>Operational inventory</h3>
              {inventory.isPending ? (
                <RegionState state="first-loading" />
              ) : inventory.isError ? (
                <RegionState
                  state={datasetRegionStateForError(inventory.error)}
                  onRetry={() => void inventory.refetch()}
                />
              ) : inventory.data.items.length === 0 ? (
                <RegionState state="empty" />
              ) : (
                <>
                  <InventoryTable items={inventory.data.items} />
                  <VersionCursorPager
                    page={inventory.data}
                    busy={inventory.isFetching}
                    onChange={applySearch}
                  />
                </>
              )}
            </section>
          ) : null}

          <VersionExportsTab
            key={`${scopeKey}:${datasetId}:${versionId}`}
            active={search.tab === "exports"}
            valid={valid}
            canExport={canExport}
            scopeKey={scopeKey}
            projectId={scope?.projectId}
            datasetId={datasetId}
            versionId={versionId}
            exportJobId={search.exportJobId}
            refreshSignal={exportsRefreshSignal}
            onSelectExportJob={(createdJobId) =>
              applySearch({ tab: "exports", exportJobId: createdJobId })
            }
            onFetchingChange={setExportsFetching}
          />
        </div>
      </DetailPageScaffold>

      <RevisionInspectorDrawer
        revisionId={search.revisionId}
        revision={revision}
        onClose={() => applySearch({ revisionId: undefined })}
      />

      <EpisodeHistoryModal
        historyEpisodeId={historyEpisodeId}
        history={history}
        datasetId={datasetId}
        returnTo={`${location.pathname}${location.search}`}
        onChangeCursor={setHistoryCursor}
        onClose={() => setHistoryEpisodeId(null)}
        onNavigate={(to) => void navigate(to)}
      />

      <VersionDiffModal
        open={diffOpen}
        versionId={versionId}
        compareTo={compareTo}
        pending={diffJob.isPending}
        onConfirm={confirmDiff}
        onCancel={() => {
          setDiffOpen(false);
          setDiffIntentKey(null);
        }}
      />
    </div>
  );
}

export default VersionDetailPage;
