import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Button,
  Checkbox,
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
import { Link } from "react-router-dom";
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
import { useScopeQueryRevision } from "../../shared/api/use-scoped-query";
import { useCapabilities } from "../../shared/auth/use-capabilities";
import { StandardPageScaffold } from "../../shared/ui";
import { QcReportModal } from "./QcReportModal";

const batchTimeFmt = new Intl.DateTimeFormat("zh-CN", {
  hour: "2-digit",
  minute: "2-digit",
  hour12: false,
});

const TIER_TAG: Record<EpisodeQcTier, { label: string; color: string }> = {
  "A-Standard": { label: "A-Standard", color: "green" },
  "A-Recovery": { label: "A-Recovery", color: "cyan" },
  Review: { label: "Review", color: "gold" },
  Reject: { label: "Reject", color: "error" },
};

const ANNOTATION_STATUS_TAG: Record<string, { text: string; color?: string }> = {
  DRAFT: { text: "草稿" },
  NEEDS_REVISION: { text: "待修改", color: "orange" },
  SUBMITTED: { text: "待审核", color: "gold" },
  APPROVED: { text: "已审核", color: "green" },
};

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

function summarizeItemReason(item: ModelQcEpisodeItem): string {
  if (item.error) return item.error;
  if (item.tier_reasons.length > 0) return item.tier_reasons.join("；");
  if (item.l3?.reasoning) return item.l3.reasoning;
  if (item.l1.hard_reject_reasons.length > 0) {
    return item.l1.hard_reject_reasons.join("；");
  }
  if (item.l1.flags.length > 0) return item.l1.flags.join("；");
  return "检查通过";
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
  const canSave = rights.has("annotation.save");
  const canSubmit = rights.has("annotation.submit");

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
    queryFn: ({ signal }) => listModelQcJobs(scope, signal),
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
  const [enableL1, setEnableL1] = useState(true);
  const [enableL3, setEnableL3] = useState(true);
  const [taskPrompt, setTaskPrompt] = useState("");
  const [selectedJobId, setSelectedJobId] = useState<string | undefined>();
  const [tierFilter, setTierFilter] = useState<"all" | EpisodeQcTier>("all");
  const [focusFilter, setFocusFilter] = useState<EpisodeFocusFilter | null>(null);
  const [reportOpen, setReportOpen] = useState(false);
  const [tagRecovery, setTagRecovery] = useState(true);
  const [submitRejectDeletion, setSubmitRejectDeletion] = useState(false);
  const [reopenApproved, setReopenApproved] = useState(false);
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

  const jobItemByVersion = useMemo(() => {
    const map = new Map<string, ModelQcEpisodeItem>();
    for (const item of activeJob?.items ?? []) {
      map.set(item.data_version_id, item);
    }
    return map;
  }, [activeJob]);

  const episodeByVersion = useMemo(
    () => new Map(episodes.map((item) => [item.data_version_id, item])),
    [episodes],
  );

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
        enable_l1: enableL1,
        enable_l2: false,
        enable_l3: enableL3 && modelConfigured,
        task_prompt: taskPrompt.trim() || selectedScheme?.prompt || "",
        ...(selectedScheme?.thresholds ?? {}),
      }),
    onSuccess: (created) => {
      setSelectedJobId(created.job_id);
      setTierFilter("all");
      setSyncResult(null);
      void client.invalidateQueries({ queryKey: jobsKey });
    },
  });

  const cancelMutation = useMutation({
    mutationFn: (jobId: string) => cancelModelQcJob(scope, jobId),
    onSuccess: () => void client.invalidateQueries({ queryKey: jobsKey }),
  });

  const syncMutation = useMutation({
    mutationFn: (jobId: string) =>
      syncModelQcToAnnotation(scope, jobId, {
        apply_l2_trim: false,
        tag_recovery: tagRecovery,
        submit_reject_deletion: canSubmit && submitRejectDeletion,
        reopen_approved: reopenApproved,
        auto_approve_l2_trim: false,
      }),
    onSuccess: (resp) => {
      setSyncResult(resp);
      void client.invalidateQueries({ queryKey: episodesKey });
    },
  });

  const tierCounts = useMemo(() => {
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

  const tabs = useMemo<EpisodeStatusTab[]>(() => {
    const list: EpisodeStatusTab[] = [
      { key: "all", label: "全部" },
      { key: "unchecked", label: "待质检" },
      { key: "draft", label: "草稿" },
      { key: "needs_revision", label: "待修改" },
      { key: "approved", label: "已审核" },
    ];
    if (tierCounts.Reject > 0) {
      list.push({
        key: "tier_Reject",
        label: `Reject (${tierCounts.Reject})`,
        danger: true,
      });
    }
    if (tierCounts.Review > 0) {
      list.push({ key: "tier_Review", label: `Review (${tierCounts.Review})` });
    }
    if (tierCounts["A-Recovery"] > 0) {
      list.push({
        key: "tier_A-Recovery",
        label: `A-Recovery (${tierCounts["A-Recovery"]})`,
      });
    }
    return list;
  }, [tierCounts]);

  const matchTab = useCallback(
    (item: QcEpisodeCandidate, tabKey: string) => {
      if (tabKey === "unchecked") return !jobItemByVersion.has(item.data_version_id);
      if (tabKey === "draft") return item.annotation_status === "DRAFT";
      if (tabKey === "needs_revision") {
        return item.annotation_status === "NEEDS_REVISION";
      }
      if (tabKey === "approved") return item.annotation_status === "APPROVED";
      if (tabKey.startsWith("tier_")) {
        const tier = tabKey.slice(5);
        return jobItemByVersion.get(item.data_version_id)?.tier === tier;
      }
      return true;
    },
    [jobItemByVersion],
  );

  const visibleJobItems = useMemo(() => {
    const items = activeJob?.items ?? [];
    return tierFilter === "all"
      ? items
      : items.filter((item) => item.tier === tierFilter);
  }, [activeJob, tierFilter]);

  const effectiveEnableL3 = enableL3 && modelConfigured;
  const canStart =
    selectedIds.length > 0 &&
    (enableL1 || effectiveEnableL3) &&
    !enqueueMutation.isPending;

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
      <div className={styles.workspace}>
        <div className={styles.main}>
          <EpisodeSelectionPanel
            idPrefix="qc"
            sectionRef={pickerRef}
            items={episodes}
            selectedIds={selectedIds}
            onSelectedIdsChange={setSelectedIds}
            tabs={tabs}
            matchTab={matchTab}
            focusFilter={focusFilter}
            onClearFocusFilter={() => setFocusFilter(null)}
            statusColumnTitle="质检状态"
            busy={enqueueMutation.isPending}
            loading={episodesQuery.isLoading}
            renderSubtitle={(item) => (
              <small>数据集 {item.dataset_id}</small>
            )}
            renderStatus={(item) => {
              const qcItem = jobItemByVersion.get(item.data_version_id);
              const ann = ANNOTATION_STATUS_TAG[item.annotation_status];
              return (
                <div className={styles.state}>
                  {qcItem ? (
                    <Tooltip title={summarizeItemReason(qcItem)}>
                      <Tag
                        color={TIER_TAG[qcItem.tier].color}
                        className={styles.errorTag}
                      >
                        {TIER_TAG[qcItem.tier].label}
                      </Tag>
                    </Tooltip>
                  ) : (
                    <>
                      {ann && <Tag color={ann.color}>{ann.text}</Tag>}
                      <Tag>未质检</Tag>
                    </>
                  )}
                  <Link
                    to={annotationRoutes.task.build({ taskId: item.task_id })}
                    style={{ fontSize: 12, whiteSpace: "nowrap" }}
                  >
                    查看
                  </Link>
                </div>
              );
            }}
          />
        </div>

        <aside className={styles.sidebar} aria-label="模型质检设置">
          {activeJob ? (
            <section
              className={`${styles.results} ${isJobRunning ? styles.resultsRunning : ""}`}
              aria-label="后台质检进度与结果"
            >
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
                        setTierFilter("all");
                        setSyncResult(null);
                      }}
                    >
                      {formatJobPill(job)}
                    </button>
                  ))}
                </div>
              )}

              <div
                style={{
                  display: "flex",
                  justifyContent: "space-between",
                  alignItems: "center",
                  gap: 8,
                }}
              >
                <h3 aria-live="polite" style={{ margin: 0 }}>
                  {isJobRunning
                    ? `后台质检 ${activeJob.processed_episodes} / ${activeJob.total_episodes}`
                    : activeJob.status === "failed"
                      ? "质检任务失败"
                      : activeJob.status === "cancelled"
                        ? `已取消 · ${activeJob.processed_episodes} / ${activeJob.total_episodes}`
                        : `最近批次 · 共 ${activeJob.total_episodes} 条`}
                </h3>
                {isJobRunning && (
                  <Button
                    size="small"
                    danger
                    loading={cancelMutation.isPending}
                    onClick={() => cancelMutation.mutate(activeJob.job_id)}
                  >
                    停止质检
                  </Button>
                )}
              </div>

              <p className={styles.batchMeta}>
                {activeJob.config.scheme_name
                  ? `方案「${activeJob.config.scheme_name}」`
                  : "自定义质检"}
                {" · "}
                {[
                  activeJob.config.enable_l1 ? "L1 信号" : null,
                  activeJob.config.enable_l3 ? "L3 语义" : null,
                ]
                  .filter(Boolean)
                  .join(" + ")}
              </p>

              <Progress
                percent={Math.round(
                  (100 * activeJob.processed_episodes) /
                    Math.max(1, activeJob.total_episodes),
                )}
                status={
                  isJobRunning
                    ? "active"
                    : activeJob.status === "failed"
                      ? "exception"
                      : "success"
                }
                showInfo={false}
                style={{ marginTop: 8 }}
              />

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

              <div role="group" aria-label="分层筛选" className={styles.resultFilters}>
                <button
                  type="button"
                  aria-pressed={tierFilter === "all"}
                  onClick={() => setTierFilter("all")}
                >
                  全部 ({activeJob.items.length})
                </button>
                {tierCounts.Reject > 0 && (
                  <button
                    type="button"
                    className={styles.tabDanger}
                    aria-pressed={tierFilter === "Reject"}
                    onClick={() => setTierFilter("Reject")}
                  >
                    Reject ({tierCounts.Reject})
                  </button>
                )}
                {tierCounts.Review > 0 && (
                  <button
                    type="button"
                    aria-pressed={tierFilter === "Review"}
                    onClick={() => setTierFilter("Review")}
                  >
                    Review ({tierCounts.Review})
                  </button>
                )}
                {tierCounts["A-Recovery"] > 0 && (
                  <button
                    type="button"
                    aria-pressed={tierFilter === "A-Recovery"}
                    onClick={() => setTierFilter("A-Recovery")}
                  >
                    A-Recovery ({tierCounts["A-Recovery"]})
                  </button>
                )}
                {tierCounts["A-Standard"] > 0 && (
                  <button
                    type="button"
                    aria-pressed={tierFilter === "A-Standard"}
                    onClick={() => setTierFilter("A-Standard")}
                  >
                    A-Standard ({tierCounts["A-Standard"]})
                  </button>
                )}
              </div>

              {visibleJobItems.length > 0 && (
                <div className={styles.batchActions}>
                  <Button
                    size="small"
                    onClick={() =>
                      setFocusFilter({
                        kind: "tier",
                        label:
                          tierFilter === "all"
                            ? `已筛选当前批次全部结果（${visibleJobItems.length} 条）`
                            : `已筛选 ${tierFilter}（${visibleJobItems.length} 条）`,
                        versionIds: visibleJobItems.map((i) => i.data_version_id),
                      })
                    }
                  >
                    在左侧筛选 ({visibleJobItems.length})
                  </Button>
                  {activeJob.report && (
                    <Button
                      size="small"
                      icon={<FileBarChart2 size={13} aria-hidden="true" />}
                      onClick={() => setReportOpen(true)}
                    >
                      查看批次体检报告
                    </Button>
                  )}
                </div>
              )}

              <ul>
                {visibleJobItems.slice(0, 100).map((item) => {
                  const candidate = episodeByVersion.get(item.data_version_id);
                  return (
                    <li
                      key={item.data_version_id}
                      className={
                        item.tier === "Reject" ? styles.resultItemFailed : undefined
                      }
                    >
                      <button
                        type="button"
                        className={styles.resultTitleBtn}
                        onClick={() => {
                          setFocusFilter({
                            kind: "single",
                            label: `已定位：${candidate?.label ?? item.episode_id}`,
                            versionIds: [item.data_version_id],
                          });
                          pickerRef.current?.scrollIntoView({
                            behavior: "smooth",
                            block: "nearest",
                          });
                        }}
                      >
                        {candidate?.label ?? item.source_file_name ?? item.episode_id}
                      </button>
                      <div className={styles.state}>
                        <Tag color={TIER_TAG[item.tier].color}>
                          {TIER_TAG[item.tier].label}
                        </Tag>
                        <small>{summarizeItemReason(item)}</small>
                      </div>
                      <div className={styles.resultActions}>
                        <button
                          type="button"
                          className={styles.inlineLinkBtn}
                          onClick={() =>
                            setFocusFilter({
                              kind: "single",
                              label: `已定位：${candidate?.label ?? item.episode_id}`,
                              versionIds: [item.data_version_id],
                            })
                          }
                        >
                          定位
                        </button>
                        {(item.task_id ?? candidate?.task_id) && (
                          <Link
                            to={annotationRoutes.task.build({
                              taskId: (item.task_id ?? candidate?.task_id)!,
                            })}
                          >
                            查看
                          </Link>
                        )}
                      </div>
                    </li>
                  );
                })}
              </ul>

              {activeJob.status === "done" && canSave && (
                <div className={styles.syncBox}>
                  <h3>同步质检结果到标注</h3>
                  <Checkbox
                    checked={tagRecovery}
                    onChange={(e) => setTagRecovery(e.target.checked)}
                  >
                    标记 A-Recovery 失败恢复标签
                  </Checkbox>
                  {canSubmit && (
                    <Checkbox
                      checked={submitRejectDeletion}
                      onChange={(e) => setSubmitRejectDeletion(e.target.checked)}
                    >
                      提交 Reject 删除审核申请（需人工审核）
                    </Checkbox>
                  )}
                  <Checkbox
                    checked={reopenApproved}
                    onChange={(e) => setReopenApproved(e.target.checked)}
                  >
                    重开已审核任务
                  </Checkbox>
                  <Button
                    size="small"
                    type="primary"
                    loading={syncMutation.isPending}
                    onClick={() => syncMutation.mutate(activeJob.job_id)}
                  >
                    同步质检结果到标注
                  </Button>
                  {syncMutation.isError && (
                    <Alert
                      type="error"
                      showIcon
                      title={
                        syncMutation.error instanceof Error
                          ? syncMutation.error.message
                          : "同步失败"
                      }
                    />
                  )}
                  {syncResult && (
                    <Alert
                      type="success"
                      showIcon
                      title={`已标记 A-Recovery ${syncResult.recovery_tagged_count} 条，提交删除审核 ${syncResult.deletion_submitted_count} 条，跳过 ${syncResult.skipped_count} 条`}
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
          ) : (
            <section className={styles.resultsEmpty} aria-label="后台质检进度">
              后台模型质检 · 当前暂无任务记录。选择 Episode 和质检方案启动后，结果与批次体检报告会持久化保存，刷新页面后仍可查看。
            </section>
          )}

          <section className={styles.stepCard} aria-label="选择质检方案与层级">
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
                  : "未配置 VLM"}
              </Tag>
            </div>
            {!modelConfigured && (
              <Alert
                type="warning"
                showIcon
                style={{ marginBottom: 10 }}
                title={
                  <span>
                    未配置模型服务，当前仅可运行 L1 信号质检。{" "}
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
                  onChange={(name) => {
                    setSelectedSchemeName(name);
                    const found = schemes.find((s) => s.name === name);
                    if (found) {
                      setEnableL1(found.enable_l1);
                      setEnableL3(found.enable_l3);
                    }
                  }}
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
              <div className={styles.checkboxStack}>
                <Checkbox
                  checked={enableL1}
                  onChange={(e) => setEnableL1(e.target.checked)}
                >
                  L1 确定性信号硬过滤
                </Checkbox>
                <Tooltip
                  title={
                    modelConfigured
                      ? undefined
                      : "请先在平台设置中配置 VLM 模型服务"
                  }
                >
                  <Checkbox
                    checked={effectiveEnableL3}
                    disabled={!modelConfigured}
                    onChange={(e) => setEnableL3(e.target.checked)}
                  >
                    L3 模型语义质检
                  </Checkbox>
                </Tooltip>
              </div>
              <Form.Item label="补充质检提示词（选填）" htmlFor="qc-prompt">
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

          <section className={styles.stepCard} aria-label="运行模型质检">
            <div className={styles.stepHeader}>
              <span className={styles.stepBadge}>2</span>
              <h2>
                <ShieldCheck size={16} aria-hidden="true" />
                运行模型质检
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
                ? `覆盖 ${selectedDatasetIds.length} 个数据集 · 不含帧级裁剪（请在「数据裁剪」页独立操作）`
                : "请在左侧勾选需要质检的 Episode"}
            </p>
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
        </aside>
      </div>

      <QcReportModal
        open={reportOpen}
        report={activeJob?.report ?? null}
        onClose={() => setReportOpen(false)}
      />
    </StandardPageScaffold>
  );
}
