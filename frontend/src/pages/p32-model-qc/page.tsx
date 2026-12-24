import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Button,
  Checkbox,
  Collapse,
  Form,
  Input,
  Progress,
  Select,
  Tag,
  Tooltip,
} from "antd";
import {
  BookOpenText,
  FileBarChart2,
  Play,
  RefreshCw,
  ShieldCheck,
  SlidersHorizontal,
} from "lucide-react";
import { useCallback, useMemo, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { annotationRoutes } from "../../features/annotation/routing";
import {
  EpisodeSelectionPanel,
  type EpisodeFocusFilter,
  type EpisodeStatusTab,
} from "../../features/quality/EpisodeSelectionPanel";
import styles from "../../features/quality/EpisodeWorkspace.module.css";
import {
  cancelModelQcJob,
  enqueueModelQcJob,
  getModelQcStatus,
  listModelQcEpisodes,
  listModelQcJobs,
  listModelQcSchemes,
  syncModelQcToAnnotation,
  useQualityScope,
  type EpisodeQcTier,
  type ModelQcEpisodeItem,
  type ModelQcJobStatus,
  type ModelQcScope,
  type ModelQcSyncResponse,
  type QcEpisodeCandidate,
} from "../../features/quality/model-qc-api";
import {
  formatModelQcItemDetail,
  MODEL_QC_TIER_META,
  summarizeModelQcItemReason,
} from "../../features/quality/model-qc-labels";
import { useScopeQueryRevision } from "../../shared/api/use-scoped-query";
import { useCapabilities } from "../../shared/auth/use-capabilities";
import { StandardPageScaffold } from "../../shared/ui";
import { QcReportPanel } from "./QcReportPanel";

type PrimaryTab = "all" | "unchecked" | "checked" | "report";
type TierFilter = "all" | EpisodeQcTier;

const VALID_PRIMARY_TABS = new Set<PrimaryTab>(["all", "unchecked", "checked", "report"]);
const VALID_TIER_FILTERS = new Set<TierFilter>([
  "all",
  "A-Standard",
  "A-Recovery",
  "Review",
  "Reject",
]);

const batchTimeFmt = new Intl.DateTimeFormat("zh-CN", {
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  hour12: false,
});

const pageHeader = {
  title: "模型质检",
  breadcrumbs: [
    { key: "production", label: "数据生产" },
    { key: "model-qc", label: "模型质检" },
  ],
};

function formatJobPill(job: ModelQcJobStatus): string {
  const clock = batchTimeFmt.format(new Date(job.created_at * 1000));
  if (job.status === "running" || job.status === "queued") {
    return `运行中 ${job.processed_episodes}/${job.total_episodes} · ${clock}`;
  }
  if (job.status === "cancelled") {
    return `已取消 ${job.processed_episodes}/${job.total_episodes} · ${clock}`;
  }
  if (job.status === "failed") {
    return `失败 · ${clock}`;
  }
  return `已完成 ${job.processed_episodes}/${job.total_episodes} · ${clock}`;
}

export function Component() {
  const scope = useQualityScope();
  const session = useScopeQueryRevision();
  return scope ? (
    <ModelQcWorkspace
      key={JSON.stringify([scope, session])}
      scope={scope}
      session={session}
    />
  ) : (
    <StandardPageScaffold header={pageHeader}>
      <Alert type="info" title="请先选择项目和区域" />
    </StandardPageScaffold>
  );
}

function ModelQcWorkspace({
  scope,
  session,
}: Readonly<{ scope: ModelQcScope; session: string }>) {
  const client = useQueryClient();
  const rights = useCapabilities();
  const [searchParams, setSearchParams] = useSearchParams();
  const canSave = rights.has("annotation.save");
  const canSubmit = rights.has("annotation.submit");
  const canAutoApprove =
    rights.has("annotation.submit") && rights.has("annotation.review");

  const rawTab = searchParams.get("tab") as PrimaryTab | null;
  const activeTab: PrimaryTab = rawTab && VALID_PRIMARY_TABS.has(rawTab) ? rawTab : "all";
  const rawResult = searchParams.get("result") as TierFilter | null;
  const tierFilter: TierFilter =
    rawResult && VALID_TIER_FILTERS.has(rawResult) ? rawResult : "all";

  const updateNav = useCallback(
    (nextTab: PrimaryTab, nextResult?: TierFilter) => {
      const params = new URLSearchParams(searchParams);
      if (nextTab === "all") params.delete("tab");
      else params.set("tab", nextTab);
      const effectiveResult = nextTab === "checked" ? (nextResult ?? tierFilter) : "all";
      if (effectiveResult === "all") params.delete("result");
      else params.set("result", effectiveResult);
      setSearchParams(params, { replace: true });
    },
    [searchParams, setSearchParams, tierFilter],
  );

  const episodesKey = ["qc-episodes", session, scope];
  const jobsKey = ["model-qc-jobs", session, scope];
  const statusKey = ["model-qc-status", session, scope];
  const schemesKey = ["model-qc-schemes", session, scope];

  const episodesQuery = useQuery({
    queryKey: episodesKey,
    queryFn: ({ signal }) => listModelQcEpisodes(scope, signal),
  });
  const statusQuery = useQuery({
    queryKey: statusKey,
    queryFn: ({ signal }) => getModelQcStatus(scope, signal),
  });
  const schemesQuery = useQuery({
    queryKey: schemesKey,
    queryFn: ({ signal }) => listModelQcSchemes(scope, signal),
  });
  const jobsQuery = useQuery({
    queryKey: jobsKey,
    queryFn: ({ signal }) => listModelQcJobs(scope, signal, 100),
    refetchInterval: (query) =>
      query.state.data?.some(
        (job) => job.status === "running" || job.status === "queued",
      )
        ? 2500
        : false,
  });

  const episodes = episodesQuery.data ?? [];
  const schemes = schemesQuery.data ?? [];
  const allJobs = jobsQuery.data ?? [];
  const modelConfigured = Boolean(statusQuery.data?.model_configured);

  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [selectedSchemeName, setSelectedSchemeName] = useState<string | undefined>();
  const [taskPrompt, setTaskPrompt] = useState("");
  const [selectedJobId, setSelectedJobId] = useState<string | undefined>();
  const [focusFilter, setFocusFilter] = useState<EpisodeFocusFilter | null>(null);
  const [tagRecovery, setTagRecovery] = useState(true);
  const [tagSku, setTagSku] = useState(true);
  const [submitRejectDeletion, setSubmitRejectDeletion] = useState(false);
  const [reopenApproved, setReopenApproved] = useState(false);
  const [autoApprove, setAutoApprove] = useState(true);
  const [syncResult, setSyncResult] = useState<ModelQcSyncResponse | null>(null);
  const pickerRef = useRef<HTMLElement | null>(null);

  const selectedScheme = useMemo(
    () =>
      schemes.find((s) => s.name === selectedSchemeName) ??
      schemes.find((s) => s.is_default) ??
      schemes[0],
    [schemes, selectedSchemeName],
  );

  const activeJob =
    (selectedJobId
      ? allJobs.find((job) => job.job_id === selectedJobId)
      : undefined) ??
    allJobs.find((job) => job.status === "running" || job.status === "queued") ??
    allJobs[0];
  const isJobRunning =
    activeJob?.status === "running" || activeJob?.status === "queued";

  // Cross-batch latest QC verdict per data_version_id (newest job wins).
  const latestQcByVersion = useMemo(() => {
    const ordered = [...allJobs].sort((a, b) => b.created_at - a.created_at);
    const map = new Map<string, ModelQcEpisodeItem>();
    for (const job of ordered) {
      for (const item of job.items ?? []) {
        if (!map.has(item.data_version_id)) {
          map.set(item.data_version_id, item);
        }
      }
    }
    return map;
  }, [allJobs]);

  // Episodes belonging to currently running jobs (before verdict is written back).
  const runningVersionIds = useMemo(() => {
    const set = new Set<string>();
    for (const job of allJobs) {
      if (job.status === "running" || job.status === "queued") {
        for (const dvId of job.config.data_version_ids ?? []) {
          set.add(dvId);
        }
      }
    }
    return set;
  }, [allJobs]);

  const episodeByVersion = useMemo(
    () => new Map(episodes.map((item) => [item.data_version_id, item])),
    [episodes],
  );

  const overallCounts = useMemo(() => {
    let checked = 0;
    let unchecked = 0;
    const tiers: Record<EpisodeQcTier, number> = {
      "A-Standard": 0,
      "A-Recovery": 0,
      Review: 0,
      Reject: 0,
    };
    for (const ep of episodes) {
      const qc = latestQcByVersion.get(ep.data_version_id);
      if (qc) {
        checked += 1;
        tiers[qc.tier] = (tiers[qc.tier] ?? 0) + 1;
      } else {
        unchecked += 1;
      }
    }
    return { total: episodes.length, checked, unchecked, tiers };
  }, [episodes, latestQcByVersion]);

  const activeJobTierCounts = useMemo(() => {
    const counts: Record<EpisodeQcTier, number> = {
      "A-Standard": 0,
      "A-Recovery": 0,
      Review: 0,
      Reject: 0,
    };
    for (const item of activeJob?.items ?? []) {
      counts[item.tier] = (counts[item.tier] ?? 0) + 1;
    }
    return counts;
  }, [activeJob]);

  const selectedEpisodes = useMemo(() => {
    const idSet = new Set(selectedIds);
    return episodes.filter((item) => idSet.has(item.data_version_id));
  }, [episodes, selectedIds]);

  const selectedDatasetIds = useMemo(
    () => Array.from(new Set(selectedEpisodes.map((item) => item.dataset_id))),
    [selectedEpisodes],
  );

  const enqueueMutation = useMutation({
    mutationFn: () =>
      enqueueModelQcJob(scope, {
        dataset_ids: selectedDatasetIds,
        data_version_ids: selectedEpisodes.map((item) => item.data_version_id),
        scheme_name: selectedScheme?.name ?? null,
        model_name: selectedScheme?.model_name ?? null,
        instructions: selectedScheme?.instructions ?? "",
        enable_l1: false,
        enable_l2: false,
        enable_l3: true,
        task_prompt: taskPrompt.trim() || selectedScheme?.prompt || "",
        ...(selectedScheme?.thresholds ?? {}),
      }),
    onSuccess: (created) => {
      setSelectedJobId(created.job_id);
      setSyncResult(null);
      void client.invalidateQueries({ queryKey: jobsKey });
    },
  });

  const cancelMutation = useMutation({
    mutationFn: (jobId: string) => cancelModelQcJob(scope, jobId),
    onSuccess: () => void client.invalidateQueries({ queryKey: jobsKey }),
  });

  const syncMutation = useMutation({
    mutationFn: ({
      jobId,
      rejectOnly = false,
    }: {
      jobId: string;
      rejectOnly?: boolean;
    }) =>
      syncModelQcToAnnotation(scope, jobId, {
        apply_l2_trim: false,
        tag_recovery: rejectOnly ? false : tagRecovery,
        tag_sku: rejectOnly ? false : tagSku,
        submit_reject_deletion: rejectOnly
          ? canSubmit
          : canSubmit && submitRejectDeletion,
        reopen_approved: rejectOnly ? false : reopenApproved,
        auto_approve: rejectOnly ? false : canAutoApprove && autoApprove,
        auto_approve_l2_trim: false,
      }),
    onSuccess: (resp) => {
      setSyncResult(resp);
      void client.invalidateQueries({ queryKey: episodesKey });
    },
  });

  const dummyTabs = useMemo<EpisodeStatusTab[]>(
    () => [
      { key: "all", label: "全部" },
      { key: "unchecked", label: "待质检" },
      { key: "checked", label: "已质检" },
    ],
    [],
  );

  const matchTab = useCallback(
    (item: QcEpisodeCandidate, tabKey: string) => {
      const qcItem = latestQcByVersion.get(item.data_version_id);
      if (tabKey === "unchecked") return !qcItem;
      if (tabKey === "checked") {
        if (!qcItem) return false;
        if (tierFilter !== "all") return qcItem.tier === tierFilter;
        return true;
      }
      return true;
    },
    [latestQcByVersion, tierFilter],
  );

  const checkedSubFilterBar =
    activeTab === "checked" ? (
      <div
        role="group"
        aria-label="质检结果筛选"
        className={styles.subFilterBar}
      >
        <button
          type="button"
          aria-pressed={tierFilter === "all"}
          onClick={() => updateNav("checked", "all")}
        >
          全部结果 ({overallCounts.checked})
        </button>
        <button
          type="button"
          aria-pressed={tierFilter === "A-Standard"}
          onClick={() => updateNav("checked", "A-Standard")}
        >
          {MODEL_QC_TIER_META["A-Standard"].label} ({overallCounts.tiers["A-Standard"]})
        </button>
        <button
          type="button"
          aria-pressed={tierFilter === "A-Recovery"}
          onClick={() => updateNav("checked", "A-Recovery")}
        >
          {MODEL_QC_TIER_META["A-Recovery"].label} ({overallCounts.tiers["A-Recovery"]})
        </button>
        <button
          type="button"
          aria-pressed={tierFilter === "Review"}
          onClick={() => updateNav("checked", "Review")}
        >
          {MODEL_QC_TIER_META.Review.label} ({overallCounts.tiers.Review})
        </button>
        <button
          type="button"
          className={overallCounts.tiers.Reject > 0 ? styles.tabDanger : undefined}
          aria-pressed={tierFilter === "Reject"}
          onClick={() => updateNav("checked", "Reject")}
        >
          {MODEL_QC_TIER_META.Reject.label} ({overallCounts.tiers.Reject})
        </button>
      </div>
    ) : undefined;

  const canStart =
    selectedIds.length > 0 && modelConfigured && !enqueueMutation.isPending;

  return (
    <StandardPageScaffold
      header={{
        ...pageHeader,
        actions: (
          <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
            <Link to="/settings/quality-rules?tab=model-qc">
              <Button icon={<SlidersHorizontal size={15} aria-hidden="true" />}>
                配置质检方案
              </Button>
            </Link>
            <Button
              icon={<RefreshCw size={15} aria-hidden="true" />}
              onClick={() => {
                void episodesQuery.refetch();
                void jobsQuery.refetch();
              }}
              loading={episodesQuery.isFetching || jobsQuery.isFetching}
            >
              刷新
            </Button>
          </div>
        ),
      }}
    >
      {episodesQuery.isError && (
        <Alert
          type="error"
          showIcon
          style={{ marginBottom: 14 }}
          title="获取 Episode 列表失败"
          description={
            episodesQuery.error instanceof Error
              ? episodesQuery.error.message
              : "请稍后重试"
          }
        />
      )}

      <nav className={styles.primaryTabBar} aria-label="模型质检视图切换">
        <button
          type="button"
          aria-pressed={activeTab === "all"}
          onClick={() => {
            setFocusFilter(null);
            updateNav("all", "all");
          }}
        >
          全部 <span className={styles.tabCount}>{overallCounts.total}</span>
        </button>
        <button
          type="button"
          aria-pressed={activeTab === "unchecked"}
          onClick={() => {
            setFocusFilter(null);
            updateNav("unchecked", "all");
          }}
        >
          待质检 <span className={styles.tabCount}>{overallCounts.unchecked}</span>
        </button>
        <button
          type="button"
          aria-pressed={activeTab === "checked"}
          onClick={() => {
            setFocusFilter(null);
            updateNav("checked", tierFilter);
          }}
        >
          已质检 <span className={styles.tabCount}>{overallCounts.checked}</span>
          {overallCounts.tiers.Reject > 0 && (
            <span className={styles.tabDangerBadge}>
              {overallCounts.tiers.Reject} 不合格
            </span>
          )}
        </button>
        <button
          type="button"
          aria-pressed={activeTab === "report"}
          onClick={() => updateNav("report", "all")}
        >
          <FileBarChart2 size={14} aria-hidden="true" />
          质检报告
          {isJobRunning && <span className={styles.tabRunningDot} aria-hidden="true" />}
        </button>
      </nav>

      {activeTab === "report" ? (
        <QcReportPanel
          jobs={allJobs}
          activeJob={activeJob}
          episodeByVersion={episodeByVersion}
          canSubmitDeletion={canSubmit}
          syncPending={syncMutation.isPending}
          syncResult={syncResult}
          syncError={
            syncMutation.isError
              ? syncMutation.error instanceof Error
                ? syncMutation.error.message
                : "提交剔除审核失败"
              : null
          }
          cancelPending={cancelMutation.isPending}
          onSelectJob={(jobId) => {
            setSelectedJobId(jobId);
            setSyncResult(null);
          }}
          onCancelJob={(jobId) => cancelMutation.mutate(jobId)}
          onLocateEpisode={(dataVersionId, tier) => {
            const candidate = episodeByVersion.get(dataVersionId);
            setFocusFilter({
              kind: "single",
              label: `已定位：${candidate?.label ?? dataVersionId}`,
              versionIds: [dataVersionId],
            });
            updateNav("checked", tier ?? "all");
            setTimeout(() => {
              pickerRef.current?.scrollIntoView({
                behavior: "smooth",
                block: "nearest",
              });
            }, 50);
          }}
          onSubmitRejectDeletion={(jobId) =>
            syncMutation.mutate({ jobId, rejectOnly: true })
          }
        />
      ) : (
        <div className={styles.workspace}>
          <div className={styles.main}>
            <EpisodeSelectionPanel
              idPrefix="qc"
              sectionRef={pickerRef}
              items={episodes}
              selectedIds={selectedIds}
              onSelectedIdsChange={setSelectedIds}
              tabs={dummyTabs}
              hideTabs
              controlledTab={activeTab}
              matchTab={matchTab}
              subFilterBar={checkedSubFilterBar}
              focusFilter={focusFilter}
              onClearFocusFilter={() => setFocusFilter(null)}
              statusColumnTitle="质检结果"
              busy={enqueueMutation.isPending}
              loading={episodesQuery.isLoading}
              renderSubtitle={(item) => (
                <small>
                  {item.collection_task_name?.trim()
                    ? `${item.collection_task_name.trim()}${item.collection_task_code ? ` · ${item.collection_task_code}` : ""}`
                    : `数据集 ${item.dataset_id}`}
                </small>
              )}
              renderStatus={(item) => {
                const qcItem = latestQcByVersion.get(item.data_version_id);
                const isRunningThis =
                  !qcItem && runningVersionIds.has(item.data_version_id);
                if (isRunningThis) {
                  return (
                    <div className={styles.state}>
                      <Tag color="processing">质检中</Tag>
                      <Link
                        to={annotationRoutes.task.build({ taskId: item.task_id })}
                        style={{ fontSize: 12, whiteSpace: "nowrap" }}
                      >
                        查看回放
                      </Link>
                    </div>
                  );
                }
                if (qcItem) {
                  const meta = MODEL_QC_TIER_META[qcItem.tier];
                  const showInlineReason =
                    qcItem.tier === "Reject" || qcItem.tier === "Review";
                  const summary = summarizeModelQcItemReason(qcItem);
                  return (
                    <div className={styles.stateStack}>
                      <div className={styles.state}>
                        <Tooltip title={formatModelQcItemDetail(qcItem)}>
                          <Tag color={meta.color}>{meta.shortLabel}</Tag>
                        </Tooltip>
                        <Link
                          to={annotationRoutes.task.build({ taskId: item.task_id })}
                          style={{ fontSize: 12, whiteSpace: "nowrap" }}
                        >
                          查看回放
                        </Link>
                      </div>
                      {showInlineReason && summary && (
                        <small className={qcItem.tier === "Reject" ? styles.error : styles.muted}>
                          {summary}
                        </small>
                      )}
                    </div>
                  );
                }
                return (
                  <div className={styles.state}>
                    <Tag>待质检</Tag>
                    <Link
                      to={annotationRoutes.task.build({ taskId: item.task_id })}
                      style={{ fontSize: 12, whiteSpace: "nowrap" }}
                    >
                      查看回放
                    </Link>
                  </div>
                );
              }}
            />
          </div>

          <aside className={styles.sidebar} aria-label="模型质检设置">
            <section className={styles.stepCard} aria-label="选择质检方案">
              <div className={styles.stepHeaderRow}>
                <div className={styles.stepHeader}>
                  <span className={styles.stepBadge}>1</span>
                  <h2>
                    <BookOpenText size={16} aria-hidden="true" />
                    选择质检方案
                  </h2>
                </div>
                <Tag color={modelConfigured ? "green" : "gold"}>
                  {modelConfigured
                    ? `模型: ${statusQuery.data?.model_name ?? "已配置"}`
                    : "未配置模型"}
                </Tag>
              </div>
              {!modelConfigured && (
                <Alert
                  type="warning"
                  showIcon
                  style={{ marginBottom: 10 }}
                  title={
                    <span>
                      当前项目尚未配置多模态模型服务，请先配置后再运行模型质检。{" "}
                      <Link to="/settings/platform-operations">前往配置</Link>
                    </span>
                  }
                />
              )}
              <Form layout="vertical">
                <Form.Item label="模型质检方案" htmlFor="qc-scheme">
                  <Select
                    id="qc-scheme"
                    placeholder="选择质检方案"
                    value={selectedScheme?.name}
                    options={schemes.map((s) => ({
                      value: s.name,
                      label: s.name,
                    }))}
                    onChange={(name) => setSelectedSchemeName(name)}
                  />
                </Form.Item>
                {selectedScheme && (
                  <div className={styles.guide}>
                    <h3>方案说明</h3>
                    <p>
                      {selectedScheme.instructions ||
                        "留空自动继承采集任务指令与质检判据。"}
                    </p>
                    {selectedScheme.model_name && (
                      <p style={{ marginTop: 6 }}>
                        指定模型：{selectedScheme.model_name}
                      </p>
                    )}
                  </div>
                )}

                <Form.Item label="补充质检要求（选填）" htmlFor="qc-prompt">
                  <Input.TextArea
                    id="qc-prompt"
                    rows={2}
                    value={taskPrompt}
                    placeholder="可补充本次批次的判定重点或容忍条件"
                    onChange={(e) => setTaskPrompt(e.target.value)}
                  />
                </Form.Item>
              </Form>
            </section>

            <section className={styles.stepCard} aria-label="开始模型质检">
              <div className={styles.stepHeader}>
                <span className={styles.stepBadge}>2</span>
                <h2>
                  <ShieldCheck size={16} aria-hidden="true" />
                  开始模型质检
                </h2>
              </div>
              <div className={styles.quantity}>
                <span>
                  已选 <strong>{selectedIds.length}</strong> 条 Episode
                </span>
                {selectedIds.length > 0 && (
                  <Button
                    type="link"
                    size="small"
                    onClick={() => setSelectedIds([])}
                  >
                    清空选择
                  </Button>
                )}
              </div>
              <p className={styles.hint}>
                {selectedDatasetIds.length > 0
                  ? `覆盖 ${selectedDatasetIds.length} 个数据集 · 使用多模态大模型判断任务成败与画面质量`
                  : "请在左侧勾选需要质检的 Episode"}
              </p>

              {isJobRunning && activeJob && (
                <div className={styles.runningBox}>
                  <div className={styles.runningHead}>
                    <span aria-live="polite">
                      后台质检中 {activeJob.processed_episodes} / {activeJob.total_episodes}
                    </span>
                    <Button
                      size="small"
                      danger
                      loading={cancelMutation.isPending}
                      onClick={() => cancelMutation.mutate(activeJob.job_id)}
                    >
                      停止质检
                    </Button>
                  </div>
                  <Progress
                    percent={Math.round(
                      (100 * activeJob.processed_episodes) /
                        Math.max(1, activeJob.total_episodes),
                    )}
                    status="active"
                    showInfo={false}
                  />
                </div>
              )}

              {enqueueMutation.isError && (
                <Alert
                  type="error"
                  showIcon
                  style={{ marginTop: 8 }}
                  title={
                    enqueueMutation.error instanceof Error
                      ? enqueueMutation.error.message
                      : "启动质检失败"
                  }
                />
              )}
              <div className={styles.actionStack}>
                <Button
                  type="primary"
                  className={styles.runCta}
                  icon={<Play size={15} aria-hidden="true" />}
                  disabled={!canStart}
                  loading={enqueueMutation.isPending}
                  onClick={() => enqueueMutation.mutate()}
                >
                  开始模型质检
                </Button>
              </div>
            </section>

            {activeJob && (
              <section className={styles.results} aria-label="最近质检与后续处置">
                <div className={styles.stepHeader}>
                  <span className={styles.stepBadge}>3</span>
                  <h2>最近质检与后续处置</h2>
                </div>

                {allJobs.length > 1 && (
                  <div
                    role="group"
                    aria-label="切换质检批次"
                    className={styles.jobSwitcher}
                  >
                    {allJobs.slice(0, 5).map((job) => (
                      <button
                        key={job.job_id}
                        type="button"
                        className={
                          job.status === "running" || job.status === "queued"
                            ? styles.jobPillRunning
                            : job.status === "failed"
                              ? styles.tabDanger
                              : undefined
                        }
                        aria-pressed={job.job_id === activeJob.job_id}
                        onClick={() => {
                          setSelectedJobId(job.job_id);
                          setSyncResult(null);
                        }}
                      >
                        {formatJobPill(job)}
                      </button>
                    ))}
                  </div>
                )}

                <p className={styles.batchMeta}>
                  本批共 {activeJob.total_episodes} 条：合格{" "}
                  {activeJobTierCounts["A-Standard"]} · 含纠错{" "}
                  {activeJobTierCounts["A-Recovery"]} · 待复核{" "}
                  {activeJobTierCounts.Review} · 不合格{" "}
                  {activeJobTierCounts.Reject}
                </p>

                {activeJob.error && (
                  <Alert
                    type="error"
                    showIcon
                    style={{ marginTop: 8 }}
                    title={activeJob.error}
                  />
                )}

                {activeJob.report?.recovery_warning && (
                  <Alert
                    type="warning"
                    showIcon
                    style={{ marginTop: 8 }}
                    title={activeJob.report.recovery_warning}
                  />
                )}

                <div className={styles.batchActions}>
                  <Button
                    size="small"
                    icon={<FileBarChart2 size={13} aria-hidden="true" />}
                    onClick={() => updateNav("report", "all")}
                  >
                    查看质检报告
                  </Button>
                  {activeJobTierCounts.Reject > 0 && (
                    <Button
                      size="small"
                      danger
                      onClick={() => {
                        setFocusFilter(null);
                        updateNav("checked", "Reject");
                      }}
                    >
                      查看不合格 ({activeJobTierCounts.Reject})
                    </Button>
                  )}
                </div>

                {activeJob.status === "done" && canSave && (
                  <div className={styles.syncBox}>
                    <h3>应用质检结果</h3>
                    <Checkbox
                      checked={tagRecovery}
                      onChange={(e) => setTagRecovery(e.target.checked)}
                    >
                      标记纠错恢复样本（防止误删）
                    </Checkbox>
                    <Checkbox
                      checked={tagSku}
                      onChange={(e) => setTagSku(e.target.checked)}
                    >
                      写入目标物（SKU）分类标签
                    </Checkbox>
                    {canSubmit && (
                      <div>
                        <Checkbox
                          checked={submitRejectDeletion}
                          onChange={(e) => setSubmitRejectDeletion(e.target.checked)}
                        >
                          对不合格数据提交剔除审核（{activeJobTierCounts.Reject} 条）
                        </Checkbox>
                        <small
                          className={styles.muted}
                          style={{ display: "block", marginLeft: 24, marginTop: 2 }}
                        >
                          仅提交审核申请，需人工确认后才会移除，不会自动删除原始数据。
                        </small>
                      </div>
                    )}
                    <Collapse
                      ghost
                      size="small"
                      items={[
                        {
                          key: "advanced",
                          label: "高级选项",
                          children: (
                            <div className={styles.checkboxStack} style={{ marginTop: 0 }}>
                              <Checkbox
                                checked={reopenApproved}
                                onChange={(e) => setReopenApproved(e.target.checked)}
                              >
                                覆盖已审核任务的标签
                              </Checkbox>
                              {canAutoApprove && (
                                <Checkbox
                                  checked={autoApprove}
                                  onChange={(e) => setAutoApprove(e.target.checked)}
                                >
                                  写入标签后自动生效于导出
                                </Checkbox>
                              )}
                            </div>
                          ),
                        },
                      ]}
                    />
                    <Button
                      size="small"
                      type="primary"
                      loading={syncMutation.isPending}
                      onClick={() => syncMutation.mutate({ jobId: activeJob.job_id })}
                    >
                      应用质检结果
                    </Button>
                    {syncMutation.isError && (
                      <Alert
                        type="error"
                        showIcon
                        title={
                          syncMutation.error instanceof Error
                            ? syncMutation.error.message
                            : "应用质检结果失败"
                        }
                      />
                    )}
                    {syncResult && (
                      <Alert
                        type="success"
                        showIcon
                        title={`已标记含纠错 ${syncResult.recovery_tagged_count} 条、目标物标签 ${syncResult.sku_tagged_count ?? 0} 条，提交剔除审核 ${syncResult.deletion_submitted_count} 条，跳过 ${syncResult.skipped_count} 条`}
                        action={
                          <Link to="/annotations">
                            <Button size="small" type="link">
                              前往数据标注审核
                            </Button>
                          </Link>
                        }
                      />
                    )}
                  </div>
                )}
              </section>
            )}
          </aside>
        </div>
      )}
    </StandardPageScaffold>
  );
}
