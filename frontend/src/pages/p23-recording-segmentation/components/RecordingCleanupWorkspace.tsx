import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, Button, Checkbox, Select } from "antd";
import {
  Activity,
  ChevronDown,
  ChevronUp,
  ClipboardCheck,
  FileBarChart2,
  Play,
  Scissors,
  StopCircle,
} from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import {
  fetchDatasets,
  type DatasetListItemVm,
} from "../../../features/datasets/api";
import {
  cancelModelQcJob,
  enqueueModelQcJob,
  getModelQcJob,
  getModelQcStatus,
  listModelQcJobs,
  listModelQcSchemes,
  syncModelQcToAnnotation,
  type ModelQcJobStatus,
  type ModelQcScope,
  type ModelQcSyncResponse,
} from "../../../features/quality/model-qc-api";
import { useCapabilities } from "../../../shared/auth/use-capabilities";
import { useShellStore } from "../../../shared/scope/shell-store";
import type { RecordingScope } from "../model/api";
import {
  CleanupJobResultPanel,
  JOB_STATUS_META,
} from "./CleanupJobResultPanel";
import styles from "./RecordingCleanupWorkspace.module.css";

const THRESHOLD_LABELS: readonly (readonly [string, string])[] = [
  ["threshold_rad", "运动阈值 (rad)"],
  ["head_buffer_frames", "开头缓冲 (帧)"],
  ["tail_buffer_frames", "结尾缓冲 (帧)"],
  ["mid_stall_seconds", "中段卡死 (s)"],
  ["joint_jump_rad", "关节跳变 (rad)"],
  ["tracking_error_rad", "跟踪误差 (rad)"],
  ["start_pose_outlier_rad", "起始离群 (rad)"],
  ["sample_fps", "L3 抽帧 (fps)"],
  ["recovery_ratio_warn_threshold", "恢复占比预警"],
];

const jobTimeFormatter = new Intl.DateTimeFormat("zh-CN", {
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  hour12: false,
});

function formatJobTime(createdAtSec: number): string {
  const value = createdAtSec > 1e12 ? createdAtSec : createdAtSec * 1000;
  try {
    return jobTimeFormatter.format(new Date(value));
  } catch {
    return "";
  }
}

export interface QuickTrimContext {
  readonly datasetIds: readonly string[];
  readonly thresholds?: Readonly<Record<string, number>>;
}

export function RecordingCleanupWorkspace({
  scope,
  onOpenQuickTrim,
}: {
  readonly scope: RecordingScope | null;
  readonly onOpenQuickTrim: (ctx: QuickTrimContext) => void;
}) {
  const queryClient = useQueryClient();
  const capabilities = useCapabilities();
  const canAutoApprove =
    capabilities.has("annotation.review") &&
    capabilities.has("annotation.submit");
  const scopeKey = useShellStore((s) => s.scopeKey);
  const qcScope: ModelQcScope | null = scope
    ? {
        organizationId: scope.organizationId,
        projectId: scope.projectId,
        regionCode: scope.regionCode,
      }
    : null;

  const [selectedSchemeName, setSelectedSchemeName] = useState<string>("");
  const [selectedDatasetIds, setSelectedDatasetIds] = useState<string[]>([]);
  const [datasetQuery, setDatasetQuery] = useState("");
  const [datasetCache, setDatasetCache] = useState<
    Readonly<Record<string, DatasetListItemVm>>
  >({});
  const [schemeExpanded, setSchemeExpanded] = useState(false);
  const [enableL1, setEnableL1] = useState(true);
  const [enableL2, setEnableL2] = useState(true);
  const [enableL3, setEnableL3] = useState(false);
  const [activeJobId, setActiveJobId] = useState<string | null>(null);
  const [syncTrim, setSyncTrim] = useState(true);
  const [syncRecoveryTag, setSyncRecoveryTag] = useState(true);
  const [syncRejectDelete, setSyncRejectDelete] = useState(false);
  const [reopenApproved, setReopenApproved] = useState(true);
  const [autoApproveL2Trim, setAutoApproveL2Trim] = useState(false);
  const [syncResult, setSyncResult] = useState<ModelQcSyncResponse | null>(null);

  const statusQuery = useQuery({
    queryKey: ["model-qc-status", scopeKey],
    queryFn: ({ signal }) => getModelQcStatus(qcScope!, signal),
    enabled: qcScope !== null,
    staleTime: 30_000,
  });

  const schemesQuery = useQuery({
    queryKey: ["model-qc-schemes", scopeKey],
    queryFn: ({ signal }) => listModelQcSchemes(qcScope!, signal),
    enabled: qcScope !== null,
    staleTime: 15_000,
  });

  const modelConfigured = Boolean(statusQuery.data?.model_configured);
  const schemes = schemesQuery.data ?? [];
  const activeScheme = useMemo(
    () =>
      schemes.find((s) => s.name === selectedSchemeName) ?? schemes[0] ?? null,
    [schemes, selectedSchemeName],
  );

  useEffect(() => {
    const firstScheme = schemes[0];
    if (!selectedSchemeName && firstScheme) {
      setSelectedSchemeName(firstScheme.name);
    }
  }, [schemes, selectedSchemeName]);

  useEffect(() => {
    if (activeScheme) {
      setEnableL1(activeScheme.enable_l1);
      setEnableL2(activeScheme.enable_l2);
      setEnableL3(activeScheme.enable_l3 && modelConfigured);
    }
  }, [activeScheme?.name, modelConfigured]);

  const datasetsQuery = useQuery({
    queryKey: ["cleanup-datasets", scopeKey, datasetQuery || null],
    queryFn: ({ signal }) =>
      fetchDatasets(
        {
          sort: "activityDesc",
          limit: 100,
          ...(datasetQuery ? { q: datasetQuery } : {}),
        },
        signal,
      ),
    enabled: qcScope !== null,
    staleTime: 15_000,
  });

  useEffect(() => {
    const items = datasetsQuery.data?.items;
    if (!items || items.length === 0) return;
    setDatasetCache((prev) => {
      let changed = false;
      const next: Record<string, DatasetListItemVm> = { ...prev };
      for (const item of items) {
        const existing = prev[item.datasetId];
        if (
          !existing ||
          existing.name !== item.name ||
          existing.episodeCount !== item.episodeCount
        ) {
          next[item.datasetId] = item;
          changed = true;
        }
      }
      return changed ? next : prev;
    });
  }, [datasetsQuery.data?.items]);

  const jobsListQuery = useQuery({
    queryKey: ["model-qc-jobs", scopeKey],
    queryFn: ({ signal }) => listModelQcJobs(qcScope!, signal),
    enabled: qcScope !== null,
    staleTime: 5_000,
  });

  const jobs = jobsListQuery.data ?? [];

  useEffect(() => {
    const firstJob = jobs[0];
    if (!activeJobId && firstJob) {
      setActiveJobId(firstJob.job_id);
    }
  }, [activeJobId, jobs]);

  const activeJobQuery = useQuery({
    queryKey: ["model-qc-job", scopeKey, activeJobId],
    queryFn: ({ signal }) => getModelQcJob(qcScope!, activeJobId!, signal),
    enabled: qcScope !== null && activeJobId !== null,
    refetchInterval: (q) => {
      const status = q.state.data?.status;
      return status === "queued" || status === "running" ? 2_000 : false;
    },
  });

  const enqueueMutation = useMutation({
    mutationFn: () => {
      const th = activeScheme?.thresholds ?? {};
      return enqueueModelQcJob(qcScope!, {
        dataset_ids: selectedDatasetIds,
        scheme_name: activeScheme?.name ?? null,
        model_name: activeScheme?.model_name ?? null,
        instructions: activeScheme?.instructions ?? "",
        enable_l1: enableL1,
        enable_l2: enableL2,
        enable_l3: enableL3,
        task_prompt: activeScheme?.prompt?.trim() || "",
        ...(typeof th.threshold_rad === "number"
          ? { threshold_rad: th.threshold_rad }
          : {}),
        ...(typeof th.velocity_threshold_rad_s === "number"
          ? { velocity_threshold_rad_s: th.velocity_threshold_rad_s }
          : {}),
        ...(typeof th.tracking_max_err_rad === "number"
          ? { tracking_max_err_rad: th.tracking_max_err_rad }
          : {}),
        ...(typeof th.head_buffer_frames === "number"
          ? { head_buffer_frames: Math.trunc(th.head_buffer_frames) }
          : {}),
        ...(typeof th.tail_buffer_frames === "number"
          ? { tail_buffer_frames: Math.trunc(th.tail_buffer_frames) }
          : {}),
        ...(typeof th.mid_stall_seconds === "number"
          ? { mid_stall_seconds: th.mid_stall_seconds }
          : {}),
        ...(typeof th.joint_jump_rad === "number"
          ? { joint_jump_rad: th.joint_jump_rad }
          : {}),
        ...(typeof th.tracking_error_rad === "number"
          ? { tracking_error_rad: th.tracking_error_rad }
          : {}),
        ...(typeof th.tracking_error_seconds === "number"
          ? { tracking_error_seconds: th.tracking_error_seconds }
          : {}),
        ...(typeof th.start_pose_outlier_rad === "number"
          ? { start_pose_outlier_rad: th.start_pose_outlier_rad }
          : {}),
        ...(typeof th.sample_fps === "number"
          ? { sample_fps: th.sample_fps }
          : {}),
        ...(typeof th.recovery_ratio_warn_threshold === "number"
          ? { recovery_ratio_warn_threshold: th.recovery_ratio_warn_threshold }
          : {}),
      });
    },
    onSuccess: (job) => {
      setActiveJobId(job.job_id);
      setSyncResult(null);
      void queryClient.invalidateQueries({ queryKey: ["model-qc-jobs", scopeKey] });
    },
  });

  const cancelMutation = useMutation({
    mutationFn: (jobId: string) => cancelModelQcJob(qcScope!, jobId),
    onSuccess: () => {
      void activeJobQuery.refetch();
      void queryClient.invalidateQueries({ queryKey: ["model-qc-jobs", scopeKey] });
    },
  });

  const syncMutation = useMutation({
    mutationFn: (jobId: string) =>
      syncModelQcToAnnotation(qcScope!, jobId, {
        apply_l2_trim: syncTrim,
        tag_recovery: syncRecoveryTag,
        submit_reject_deletion: syncRejectDelete,
        reopen_approved: reopenApproved,
        auto_approve_l2_trim: canAutoApprove && syncTrim && autoApproveL2Trim,
      }),
    onSuccess: (res) => setSyncResult(res),
  });

  const datasetOptions = useMemo(() => {
    const items = datasetsQuery.data?.items ?? [];
    const seen = new Set<string>();
    const options: { value: string; label: string; count: string }[] = [];
    for (const item of items) {
      seen.add(item.datasetId);
      options.push({
        value: item.datasetId,
        label: `${item.name}（${item.episodeCount} 回合）`,
        count: item.episodeCount,
      });
    }
    for (const id of selectedDatasetIds) {
      if (seen.has(id)) continue;
      const cached = datasetCache[id];
      if (cached) {
        options.push({
          value: id,
          label: `${cached.name}（${cached.episodeCount} 回合）`,
          count: cached.episodeCount,
        });
      }
    }
    return options;
  }, [datasetCache, datasetsQuery.data?.items, selectedDatasetIds]);

  const selectedEpisodeTotal = useMemo(() => {
    let total = 0;
    for (const id of selectedDatasetIds) {
      const count = Number(datasetCache[id]?.episodeCount ?? 0);
      if (Number.isFinite(count)) total += count;
    }
    return total;
  }, [datasetCache, selectedDatasetIds]);

  if (!qcScope) {
    return <Alert type="info" showIcon title="请先选择项目和 Region" />;
  }

  const activeJob: ModelQcJobStatus | undefined = activeJobQuery.data;
  const isRunning =
    activeJob?.status === "queued" || activeJob?.status === "running";
  const hasDataset = selectedDatasetIds.length > 0;
  const hasLayer = enableL1 || enableL2 || enableL3;
  const canStart = hasDataset && hasLayer && !isRunning;

  const enabledLayerNames: string[] = [];
  if (enableL1) enabledLayerNames.push("L1");
  if (enableL2) enabledLayerNames.push("L2");
  if (enableL3) enabledLayerNames.push("L3");

  const statusText = !hasDataset
    ? "请先选择至少 1 个需要清理的数据集"
    : !hasLayer
      ? "请至少启用 L1 / L2 / L3 中的一项"
      : isRunning
        ? "当前任务运行中，完成后可发起新任务"
        : `已选 ${selectedDatasetIds.length} 个数据集（共约 ${selectedEpisodeTotal} 条回合）· 启用 ${enabledLayerNames.join(" / ")}，运行不改动入库原件`;

  const th = activeScheme?.thresholds ?? {};
  const l2Threshold = typeof th.threshold_rad === "number" ? th.threshold_rad : 0.02;
  const l2Head =
    typeof th.head_buffer_frames === "number" ? Math.trunc(th.head_buffer_frames) : 5;
  const l2Tail =
    typeof th.tail_buffer_frames === "number" ? Math.trunc(th.tail_buffer_frames) : 10;
  const effectiveModelName =
    activeScheme?.model_name || statusQuery.data?.model_name || null;
  const errorObj =
    enqueueMutation.error ?? cancelMutation.error ?? syncMutation.error;

  const handleCardToggle = (
    event: React.MouseEvent<HTMLDivElement>,
    toggle: () => void,
    disabled?: boolean,
  ) => {
    if (disabled) return;
    if ((event.target as HTMLElement).closest("input,button,label,a")) return;
    toggle();
  };

  return (
    <div className={styles.workspace}>
      <div className={styles.workflowStrip}>
        <ol className={styles.flowSteps} aria-label="清理任务流程">
          <li className={styles.flowStep}>
            <span className={styles.flowStepNum}>1</span>
            <span>选择数据集与清洗层</span>
          </li>
          <li className={styles.flowArrow} aria-hidden="true">→</li>
          <li className={styles.flowStep}>
            <span className={styles.flowStepNum}>2</span>
            <span>生成批次体检报告</span>
          </li>
          <li className={styles.flowArrow} aria-hidden="true">→</li>
          <li className={styles.flowStep}>
            <span className={styles.flowStepNum}>3</span>
            <span>同步标注审核（导出无损生效）</span>
          </li>
        </ol>
        <div
          className={`${styles.modelPill}${modelConfigured ? ` ${styles.modelPillReady}` : ""}`}
        >
          <span
            aria-hidden="true"
            className={modelConfigured ? styles.statusDotReady : styles.statusDotIdle}
          />
          {modelConfigured
            ? `模型服务：${statusQuery.data?.model_name ?? "已配置"}`
            : "未配置项目 VLM（仅可运行 L1/L2）"}
        </div>
      </div>

      <section className={styles.panel} aria-label="配置清理任务">
        <header className={styles.panelHeader}>
          <div className={styles.panelTitleGroup}>
            <h2 className={styles.panelTitle}>步骤 1 · 配置清理任务</h2>
            <span className={styles.panelMeta}>
              支持同时批量处理最多 20 个数据集
            </span>
          </div>
        </header>

        <div className={styles.panelBody}>
          <div className={styles.selectorGrid}>
            <div className={styles.fieldBlock}>
              <div className={styles.fieldHeader}>
                <label htmlFor="cleanup-datasets" className={styles.fieldLabel}>
                  目标数据集
                </label>
                <span className={styles.fieldMeta}>
                  {hasDataset
                    ? `已选 ${selectedDatasetIds.length}/20 · 约 ${selectedEpisodeTotal} 回合`
                    : "最多 20 个"}
                </span>
              </div>
              <Select
                id="cleanup-datasets"
                mode="multiple"
                allowClear
                showSearch={{ filterOption: false, onSearch: setDatasetQuery }}
                placeholder="搜索并选择一个或多个数据集"
                loading={datasetsQuery.isFetching}
                options={datasetOptions}
                optionRender={(option) => {
                  const data = option.data as { label: string; count: string };
                  const cleanName = data.label.replace(/（\d+ 回合）$/, "");
                  return (
                    <div className={styles.datasetOption}>
                      <span className={styles.datasetOptionName}>{cleanName}</span>
                      <span className={styles.datasetOptionCount}>
                        {data.count} 回合
                      </span>
                    </div>
                  );
                }}
                value={selectedDatasetIds}
                onChange={setSelectedDatasetIds}
                style={{ width: "100%" }}
                maxCount={20}
              />
            </div>

            <div className={styles.fieldBlock}>
              <div className={styles.fieldHeader}>
                <label htmlFor="cleanup-scheme" className={styles.fieldLabel}>
                  质检方案
                </label>
                {activeScheme ? (
                  <span className={styles.fieldMeta}>
                    版本 r{activeScheme.revision}
                  </span>
                ) : null}
              </div>
              <Select
                id="cleanup-scheme"
                value={activeScheme?.name}
                style={{ width: "100%" }}
                placeholder="请选择模型质检方案"
                options={schemes.map((s) => ({
                  value: s.name,
                  label: s.model_name ? `${s.name} · ${s.model_name}` : s.name,
                }))}
                onChange={setSelectedSchemeName}
              />
            </div>
          </div>

          {activeScheme ? (
            <div className={styles.fieldBlock}>
              <div
                className={`${styles.schemeSummaryRow}${!enableL3 ? ` ${styles.schemeSummaryMuted}` : ""}`}
              >
                <span
                  className={styles.schemeSummaryText}
                  title={activeScheme.prompt || "自动读取所属采集任务的模型指令（ZH/EN）与质检判据"}
                >
                  提示词：{activeScheme.prompt || "自动继承采集任务指令"}
                </span>
                {!enableL3 ? (
                  <span className={styles.schemeScopeNote}>仅在启用 L3 时生效</span>
                ) : null}
                <button
                  type="button"
                  className={styles.linkToggle}
                  aria-expanded={schemeExpanded}
                  onClick={() => setSchemeExpanded((prev) => !prev)}
                >
                  {schemeExpanded ? (
                    <>
                      收起详情 <ChevronUp aria-hidden="true" size={12} />
                    </>
                  ) : (
                    <>
                      查看提示词与阈值 <ChevronDown aria-hidden="true" size={12} />
                    </>
                  )}
                </button>
              </div>
              {schemeExpanded ? (
                <div className={styles.schemeDetails}>
                  <div>
                    <strong>任务提示词：</strong>
                    {activeScheme.prompt || "自动读取所属采集任务的模型指令（ZH/EN）与采集/质检判据"}
                  </div>
                  {activeScheme.instructions ? (
                    <div>
                      <strong>方案说明：</strong>
                      {activeScheme.instructions}
                    </div>
                  ) : null}
                  <div className={styles.thresholdList}>
                    {THRESHOLD_LABELS.map(([key, label]) => {
                      const val = activeScheme.thresholds[key];
                      if (typeof val !== "number") return null;
                      return (
                        <span key={key} className={styles.thresholdChip}>
                          {label}: <strong>{val}</strong>
                        </span>
                      );
                    })}
                  </div>
                </div>
              ) : null}
            </div>
          ) : null}

          <div className={styles.layerGrid} role="group" aria-label="选择清洗层级">
            <div
              className={`${styles.layerCard}${enableL1 ? ` ${styles.layerCardActive}` : ""}`}
              onClick={(e) => handleCardToggle(e, () => setEnableL1((v) => !v))}
            >
              <div className={styles.layerHeader}>
                <Checkbox
                  checked={enableL1}
                  onChange={(e) => setEnableL1(e.target.checked)}
                >
                  <span className={styles.layerTitle}>L1 确定性信号硬过滤</span>
                </Checkbox>
                <span className={styles.layerBadge}>本地计算</span>
              </div>
              <p className={styles.layerDesc}>
                坏帧、黑屏、时间戳跳变、关节跳变与零方差死轴检测。
              </p>
              <div className={styles.layerFooter}>
                <span>零模型成本，自动拦截硬伤回合</span>
              </div>
            </div>

            <div
              className={`${styles.layerCard}${enableL2 ? ` ${styles.layerCardActive}` : ""}`}
              onClick={(e) => handleCardToggle(e, () => setEnableL2((v) => !v))}
            >
              <div className={styles.layerHeader}>
                <Checkbox
                  checked={enableL2}
                  onChange={(e) => setEnableL2(e.target.checked)}
                >
                  <span className={styles.layerTitle}>L2 通用帧级自动裁剪</span>
                </Checkbox>
                <span className={styles.layerBadge}>可预览</span>
              </div>
              <p className={styles.layerDesc}>
                自动裁除首尾静止帧，写入草稿不改动原件，救活有效动作。
              </p>
              <div className={styles.layerFooter}>
                <span>
                  阈值 {l2Threshold} · 头 {l2Head} / 尾 {l2Tail} 帧
                </span>
                <Button
                  size="small"
                  type="link"
                  style={{ paddingInline: 0, height: "auto", fontSize: 12 }}
                  icon={<Scissors aria-hidden="true" size={12} />}
                  onClick={(e) => {
                    e.stopPropagation();
                    onOpenQuickTrim({
                      datasetIds: selectedDatasetIds,
                      thresholds: activeScheme?.thresholds,
                    });
                  }}
                >
                  参数预览
                </Button>
              </div>
            </div>

            <div
              className={`${styles.layerCard}${
                !modelConfigured
                  ? ` ${styles.layerCardDisabled}`
                  : enableL3
                    ? ` ${styles.layerCardActive}`
                    : ""
              }`}
              onClick={(e) =>
                handleCardToggle(
                  e,
                  () => setEnableL3((v) => !v),
                  !modelConfigured,
                )
              }
            >
              <div className={styles.layerHeader}>
                <Checkbox
                  checked={enableL3}
                  disabled={!modelConfigured}
                  onChange={(e) => setEnableL3(e.target.checked)}
                >
                  <span className={styles.layerTitle}>L3 模型语义质检</span>
                </Checkbox>
                <span className={`${styles.layerBadge} ${styles.layerBadgeModel}`}>
                  模型
                </span>
              </div>
              <p className={styles.layerDesc}>
                任务成败判断、A-Recovery 恢复样本保护与视觉异常/长尾识别。
              </p>
              <div className={styles.layerFooter}>
                <span>
                  {modelConfigured
                    ? `调用：${effectiveModelName ?? "默认项目 VLM"}`
                    : "需先配置项目 VLM"}
                </span>
              </div>
            </div>
          </div>
        </div>

        <footer className={styles.actionBar}>
          <span
            className={`${styles.actionStatus}${canStart ? ` ${styles.actionStatusReady}` : ""}`}
            aria-live="polite"
          >
            {statusText}
          </span>
          <div className={styles.actionButtons}>
            <Button
              icon={<Scissors aria-hidden="true" size={14} />}
              onClick={() =>
                onOpenQuickTrim({
                  datasetIds: selectedDatasetIds,
                  thresholds: activeScheme?.thresholds,
                })
              }
            >
              L2 快速预览裁剪
            </Button>
            {activeJob && isRunning ? (
              <Button
                danger
                icon={<StopCircle aria-hidden="true" size={14} />}
                loading={cancelMutation.isPending}
                onClick={() => cancelMutation.mutate(activeJob.job_id)}
              >
                取消任务
              </Button>
            ) : null}
            <Button
              type="primary"
              icon={<Play aria-hidden="true" size={14} />}
              disabled={!canStart}
              loading={enqueueMutation.isPending}
              onClick={() => enqueueMutation.mutate()}
            >
              开始清理任务
            </Button>
          </div>
        </footer>
      </section>

      {errorObj ? (
        <Alert
          type="error"
          showIcon
          title="清理任务操作失败"
          description={
            errorObj instanceof Error ? errorObj.message : "请稍后重试。"
          }
        />
      ) : null}

      {jobs.length > 0 ? (
        <div className={styles.jobSwitcherWrap}>
          <span className={styles.jobSwitcherLabel}>
            历史清理任务（{jobs.length}）
          </span>
          <div className={styles.jobSwitcher} role="tablist" aria-label="切换历史清理任务">
            {jobs.map((job) => {
              const meta = JOB_STATUS_META[job.status];
              const isActive = job.job_id === activeJobId;
              const dotClass =
                styles[meta.dotClass as keyof typeof styles] ?? styles.statusDotIdle;
              return (
                <button
                  key={job.job_id}
                  type="button"
                  role="tab"
                  aria-selected={isActive}
                  className={`${styles.jobChip}${isActive ? ` ${styles.jobChipActive}` : ""}`}
                  onClick={() => {
                    setActiveJobId(job.job_id);
                    setSyncResult(null);
                  }}
                >
                  <span aria-hidden="true" className={dotClass} />
                  <span>{job.config.scheme_name ?? "自定义方案"}</span>
                  <span>·</span>
                  <span>{job.config.dataset_ids.length} 数据集</span>
                  <span>
                    {job.processed_episodes}/{job.total_episodes || "?"}
                  </span>
                  <span>{formatJobTime(job.created_at)}</span>
                </button>
              );
            })}
          </div>
        </div>
      ) : null}

      {activeJob ? (
        <CleanupJobResultPanel
          key={activeJob.job_id}
          activeJob={activeJob}
          isRunning={isRunning}
          syncState={{
            syncTrim,
            syncRecoveryTag,
            syncRejectDelete,
            reopenApproved,
            canAutoApprove,
            autoApproveL2Trim,
            onChange: (patch) => {
              if (patch.syncTrim !== undefined) setSyncTrim(patch.syncTrim);
              if (patch.syncRecoveryTag !== undefined)
                setSyncRecoveryTag(patch.syncRecoveryTag);
              if (patch.syncRejectDelete !== undefined)
                setSyncRejectDelete(patch.syncRejectDelete);
              if (patch.reopenApproved !== undefined)
                setReopenApproved(patch.reopenApproved);
              if (patch.autoApproveL2Trim !== undefined)
                setAutoApproveL2Trim(patch.autoApproveL2Trim);
            },
          }}
          syncResult={syncResult}
          syncPending={syncMutation.isPending}
          onSync={(jobId) => syncMutation.mutate(jobId)}
        />
      ) : (
        <section className={styles.emptyWorkspace} aria-label="清理任务产出说明">
          <div className={styles.emptyHeader}>
            <strong>尚无清理任务记录</strong>
            <span>选择上方数据集并点击“开始清理任务”后，将自动生成以下结果</span>
          </div>
          <div className={styles.emptyOutcome}>
            <span className={styles.emptyOutcomeIcon}>
              <FileBarChart2 aria-hidden="true" size={16} />
            </span>
            <div>
              <strong>批次体检报告</strong>
              <span>统计四级占比、恢复样本预警、死轴与长尾类别，支持 MD/JSON 导出。</span>
            </div>
          </div>
          <div className={styles.emptyOutcome}>
            <span className={styles.emptyOutcomeIcon}>
              <Activity aria-hidden="true" size={16} />
            </span>
            <div>
              <strong>逐回合 L1/L2/L3 诊断</strong>
              <span>按分级和文件名快速筛查硬伤原因、裁剪帧数与模型语义判决理由。</span>
            </div>
          </div>
          <div className={styles.emptyOutcome}>
            <span className={styles.emptyOutcomeIcon}>
              <ClipboardCheck aria-hidden="true" size={16} />
            </span>
            <div>
              <strong>无损同步标注审核</strong>
              <span>裁剪草稿、恢复标签与删除申请统一送审，通过后导出才正式生效。</span>
            </div>
          </div>
        </section>
      )}
    </div>
  );
}
