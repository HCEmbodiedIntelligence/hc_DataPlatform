import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Button,
  Card,
  Checkbox,
  Progress,
  Select,
  Space,
  Statistic,
  Table,
  Tag,
  Typography,
} from "antd";
import type { ColumnsType } from "antd/es/table";
import {
  Copy,
  Download,
  Play,
  Scissors,
  Send,
  Settings2,
  StopCircle,
} from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { Link } from "react-router-dom";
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
  type EpisodeQcTier,
  type ModelQcEpisodeItem,
  type ModelQcScope,
  type ModelQcSyncResponse,
} from "../../../features/quality/model-qc-api";
import { useCapabilities } from "../../../shared/auth/use-capabilities";
import { useShellStore } from "../../../shared/scope/shell-store";
import type { RecordingScope } from "../model/api";

const TIER_META: Readonly<
  Record<EpisodeQcTier, { label: string; color: string }>
> = {
  "A-Standard": { label: "A-Standard", color: "success" },
  "A-Recovery": { label: "A-Recovery（黄金恢复）", color: "gold" },
  Review: { label: "Review（人工复核）", color: "warning" },
  Reject: { label: "Reject（建议剔除）", color: "error" },
};

function downloadText(filename: string, content: string, mime: string) {
  const blob = new Blob([content], { type: mime });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.click();
  URL.revokeObjectURL(url);
}

export function RecordingCleanupWorkspace({
  scope,
  onOpenQuickTrim,
}: {
  readonly scope: RecordingScope | null;
  readonly onOpenQuickTrim: () => void;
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
  const [enableL1, setEnableL1] = useState(true);
  const [enableL2, setEnableL2] = useState(true);
  const [enableL3, setEnableL3] = useState(false);
  const [activeJobId, setActiveJobId] = useState<string | null>(null);
  const [tierFilter, setTierFilter] = useState<EpisodeQcTier | undefined>();
  const [syncTrim, setSyncTrim] = useState(true);
  const [syncRecoveryTag, setSyncRecoveryTag] = useState(true);
  const [syncRejectDelete, setSyncRejectDelete] = useState(false);
  const [autoApproveL2Trim, setAutoApproveL2Trim] = useState(false);
  const [syncResult, setSyncResult] = useState<ModelQcSyncResponse | null>(null);
  const [copiedNotice, setCopiedNotice] = useState(false);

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
      setEnableL3(
        activeScheme.enable_l3 && Boolean(statusQuery.data?.model_configured),
      );
    }
  }, [activeScheme?.name, statusQuery.data?.model_configured]);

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

  const jobsListQuery = useQuery({
    queryKey: ["model-qc-jobs", scopeKey],
    queryFn: ({ signal }) => listModelQcJobs(qcScope!, signal),
    enabled: qcScope !== null,
    staleTime: 5_000,
  });

  useEffect(() => {
    const firstJob = jobsListQuery.data?.[0];
    if (!activeJobId && firstJob) {
      setActiveJobId(firstJob.job_id);
    }
  }, [activeJobId, jobsListQuery.data]);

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
        task_prompt:
          activeScheme?.prompt?.trim() ||
          "X1L 翻包任务：双臂从头部视野外进入，抓取并翻转目标包体后稳定放置完成。",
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
    onSuccess: () => void activeJobQuery.refetch(),
  });

  const syncMutation = useMutation({
    mutationFn: (jobId: string) =>
      syncModelQcToAnnotation(qcScope!, jobId, {
        apply_l2_trim: syncTrim,
        tag_recovery: syncRecoveryTag,
        submit_reject_deletion: syncRejectDelete,
        reopen_approved: true,
        auto_approve_l2_trim: canAutoApprove && syncTrim && autoApproveL2Trim,
      }),
    onSuccess: (res) => setSyncResult(res),
  });

  const datasetOptions = useMemo(() => {
    const items: readonly DatasetListItemVm[] = datasetsQuery.data?.items ?? [];
    return items.map((item) => ({ value: item.datasetId, label: item.name }));
  }, [datasetsQuery.data?.items]);

  if (!qcScope) {
    return <Alert type="info" showIcon title="请先选择项目和 Region" />;
  }

  const activeJob = activeJobQuery.data;
  const isRunning =
    activeJob?.status === "queued" || activeJob?.status === "running";
  const report = activeJob?.report ?? null;
  const filteredItems = (activeJob?.items ?? []).filter(
    (item) => !tierFilter || item.tier === tierFilter,
  );
  const pct =
    activeJob && activeJob.total_episodes > 0
      ? Math.round(
          (activeJob.processed_episodes / activeJob.total_episodes) * 100,
        )
      : activeJob?.status === "done"
        ? 100
        : 0;

  const columns: ColumnsType<ModelQcEpisodeItem> = [
    {
      title: "Episode / 文件",
      key: "episode",
      width: 210,
      ellipsis: true,
      render: (_, row) => (
        <span title={row.source_file_name ?? row.episode_id}>
          {row.source_file_name ?? row.episode_id}
        </span>
      ),
    },
    {
      title: "分级",
      dataIndex: "tier",
      width: 155,
      render: (tier: EpisodeQcTier, row) => {
        const meta = TIER_META[tier];
        return (
          <Tag color={meta.color} title={row.tier_reasons.join("、")}>
            {meta.label}
          </Tag>
        );
      },
    },
    {
      title: "L1 信号检查",
      key: "l1",
      width: 195,
      render: (_, row) => (
        <Space size={[4, 4]} wrap>
          <Tag color={row.l1.passed ? "success" : "error"}>
            {row.l1.passed ? "通过" : "硬伤拒收"}
          </Tag>
          {row.l1.flags.map((flag) => (
            <Tag key={flag} color="orange">
              {flag}
            </Tag>
          ))}
          {row.l1.hard_reject_reasons.map((reason) => (
            <Tag key={reason} color="red">
              {reason}
            </Tag>
          ))}
        </Space>
      ),
    },
    {
      title: "L2 帧级裁剪",
      key: "l2",
      width: 165,
      render: (_, row) => {
        if (!row.l2) return "—";
        if (row.l2.repaired) {
          return (
            <span>
              头 {row.l2.head_trimmed} / 尾 {row.l2.tail_trimmed}（留{" "}
              {row.l2.kept_frames}）
              {row.l2.mid_stall ? <Tag color="warning">mid_stall</Tag> : null}
            </span>
          );
        }
        return (
          <span>
            无需裁剪{" "}
            {row.l2.mid_stall ? <Tag color="warning">mid_stall</Tag> : null}
          </span>
        );
      },
    },
    {
      title: "L3 模型语义",
      key: "l3",
      width: 220,
      render: (_, row) => {
        if (!row.l3 || !row.l3.executed) {
          return (
            <Typography.Text type="secondary">
              {row.l3?.skipped_reason ?? "未开启"}
            </Typography.Text>
          );
        }
        return (
          <Space size={[4, 4]} wrap>
            <Tag color={row.l3.task_success ? "success" : "error"}>
              {row.l3.task_success ? "成功" : "失败"}
              {row.l3.confidence !== null
                ? ` (${Math.round(row.l3.confidence * 100)}%)`
                : ""}
            </Tag>
            {row.l3.has_recovery ? (
              <Tag color="gold">
                {row.l3.progress_recovery_triggered ? "W曲线恢复" : "含恢复"}
              </Tag>
            ) : null}
            {row.l3.visual_anomaly && row.l3.visual_anomaly !== "none" ? (
              <Tag color="volcano">{row.l3.visual_anomaly}</Tag>
            ) : null}
            {row.l3.object_cluster ? <Tag>{row.l3.object_cluster}</Tag> : null}
          </Space>
        );
      },
    },
    {
      title: "操作",
      key: "action",
      width: 100,
      render: (_, row) =>
        row.task_id ? (
          <Link to={`/annotation/tasks/${encodeURIComponent(row.task_id)}`}>
            查看标注
          </Link>
        ) : (
          <Link to="/annotation">前往标注</Link>
        ),
    },
  ];

  const errorObj =
    enqueueMutation.error ?? cancelMutation.error ?? syncMutation.error;

  return (
    <Space
      direction="vertical"
      size={14}
      style={{ width: "100%", padding: "12px 16px 20px" }}
    >
      <Card
        size="small"
        title="手动运行清理任务（L2 帧级裁剪 + L3 模型语义质检）"
        extra={
          <Space wrap>
            <Tag color={statusQuery.data?.model_configured ? "success" : "default"}>
              {statusQuery.data?.model_configured
                ? `模型服务：${statusQuery.data.model_name}`
                : "未配置项目 VLM（仍可运行 L1/L2）"}
            </Tag>
            <Link to="/settings/quality-rules">
              <Button size="small" icon={<Settings2 aria-hidden="true" size={14} />}>
                配置质检方案
              </Button>
            </Link>
            <Button
              size="small"
              icon={<Scissors aria-hidden="true" size={14} />}
              onClick={onOpenQuickTrim}
            >
              仅 L2 快速预览裁剪
            </Button>
          </Space>
        }
      >
        <Space direction="vertical" size={12} style={{ width: "100%" }}>
          <div
            style={{
              display: "grid",
              gridTemplateColumns: "minmax(240px, 1fr) minmax(300px, 2fr)",
              gap: 12,
            }}
          >
            <div>
              <label
                htmlFor="cleanup-scheme"
                style={{ display: "block", marginBottom: 4, fontWeight: 500 }}
              >
                选择模型质检方案
              </label>
              <Select
                id="cleanup-scheme"
                value={activeScheme?.name}
                style={{ width: "100%" }}
                options={schemes.map((s) => ({
                  value: s.name,
                  label: s.model_name ? `${s.name} · ${s.model_name}` : s.name,
                }))}
                onChange={setSelectedSchemeName}
              />
            </div>
            <div>
              <label
                htmlFor="cleanup-datasets"
                style={{ display: "block", marginBottom: 4, fontWeight: 500 }}
              >
                选择需要清理的数据集
              </label>
              <Select
                id="cleanup-datasets"
                mode="multiple"
                allowClear
                showSearch={{ filterOption: false, onSearch: setDatasetQuery }}
                placeholder="请选择一个或多个数据集（最多 20 个）"
                loading={datasetsQuery.isFetching}
                options={datasetOptions}
                value={selectedDatasetIds}
                onChange={setSelectedDatasetIds}
                style={{ width: "100%" }}
                maxCount={20}
              />
            </div>
          </div>

          {activeScheme ? (
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              方案提示词：{activeScheme.prompt}
            </Typography.Text>
          ) : null}

          <Space wrap size={16}>
            <Checkbox
              checked={enableL1}
              onChange={(e) => setEnableL1(e.target.checked)}
            >
              L1 确定性信号硬过滤
            </Checkbox>
            <Checkbox
              checked={enableL2}
              onChange={(e) => setEnableL2(e.target.checked)}
            >
              L2 通用帧级自动裁剪
            </Checkbox>
            <Checkbox
              checked={enableL3}
              onChange={(e) => setEnableL3(e.target.checked)}
            >
              L3 模型语义质检（手动开启）
            </Checkbox>
          </Space>

          <Space wrap>
            <Button
              type="primary"
              icon={<Play aria-hidden="true" size={14} />}
              disabled={selectedDatasetIds.length === 0 || isRunning}
              loading={enqueueMutation.isPending}
              onClick={() => enqueueMutation.mutate()}
            >
              开始清理任务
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
          </Space>
        </Space>
      </Card>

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

      {activeJob ? (
        <Card
          size="small"
          title={`清理结果 ${activeJob.job_id}（${activeJob.status}）`}
          extra={
            report ? (
              <Space wrap>
                <Button
                  size="small"
                  icon={<Copy aria-hidden="true" size={14} />}
                  onClick={() => {
                    void navigator.clipboard?.writeText(report.markdown);
                    setCopiedNotice(true);
                    window.setTimeout(() => setCopiedNotice(false), 2_000);
                  }}
                >
                  {copiedNotice ? "已复制 MD" : "复制 MD"}
                </Button>
                <Button
                  size="small"
                  icon={<Download aria-hidden="true" size={14} />}
                  onClick={() =>
                    downloadText(
                      `cleanup-report-${activeJob.job_id}.md`,
                      report.markdown,
                      "text/markdown;charset=utf-8",
                    )
                  }
                >
                  下载 MD
                </Button>
                <Button
                  size="small"
                  icon={<Download aria-hidden="true" size={14} />}
                  onClick={() =>
                    downloadText(
                      `cleanup-report-${activeJob.job_id}.json`,
                      JSON.stringify(activeJob, null, 2),
                      "application/json;charset=utf-8",
                    )
                  }
                >
                  下载 JSON
                </Button>
              </Space>
            ) : null
          }
        >
          {isRunning ? (
            <Progress
              percent={pct}
              status="active"
              format={() =>
                `${activeJob.processed_episodes} / ${activeJob.total_episodes || "?"} 回合`
              }
            />
          ) : null}

          {report ? (
            <Space
              direction="vertical"
              size={12}
              style={{ width: "100%", marginBottom: 14 }}
            >
              <div
                style={{
                  display: "grid",
                  gridTemplateColumns: "repeat(5, minmax(0, 1fr))",
                  gap: 12,
                }}
              >
                <Statistic
                  title="A-Standard（直接入库）"
                  value={report.tier_counts["A-Standard"] ?? 0}
                />
                <Statistic
                  title="A-Recovery（黄金恢复）"
                  value={report.tier_counts["A-Recovery"] ?? 0}
                />
                <Statistic
                  title="L2 裁剪救活数"
                  value={report.l2_repaired_count}
                />
                <Statistic
                  title="Review（人工复核）"
                  value={report.tier_counts.Review ?? 0}
                />
                <Statistic
                  title="Reject（建议剔除）"
                  value={report.tier_counts.Reject ?? 0}
                />
              </div>

              {report.recovery_warning ? (
                <Alert
                  type="warning"
                  showIcon
                  title="恢复样本占比偏低"
                  description={report.recovery_warning}
                />
              ) : null}

              {report.static_joints.length > 0 ? (
                <Alert
                  type="warning"
                  showIcon
                  title="零方差死轴预警（std < 1e-3 rad，不删回合，建议导出/训练侧剥离）"
                  description={report.static_joints
                    .map((j) => `${j.name} (std=${j.std_rad})`)
                    .join("、")}
                />
              ) : null}

              {report.long_tail_clusters.length > 0 ? (
                <Alert
                  type="info"
                  showIcon
                  title="极长尾目标物外观 / SKU 类别（≤2 条）"
                  description={report.long_tail_clusters.join("、")}
                />
              ) : null}

              <Card size="small" type="inner" title="同步到数据标注 / 审核（审核通过后导出正式生效）">
                <Alert
                  type="info"
                  showIcon
                  style={{ marginBottom: 10 }}
                  title="导出生效说明"
                  description="L2 裁剪写入标注草稿后，需审核通过才会进入导出；未审核草稿不会影响导出数据。"
                />
                <Space wrap size={16} style={{ marginBottom: 8 }}>
                  <Checkbox
                    checked={syncTrim}
                    onChange={(e) => setSyncTrim(e.target.checked)}
                  >
                    写入 L2 帧级裁剪草稿（不修改入库原件，导出时同步裁剪）
                  </Checkbox>
                  <Checkbox
                    checked={syncRecoveryTag}
                    onChange={(e) => setSyncRecoveryTag(e.target.checked)}
                  >
                    为 A-Recovery 自动打恢复标签
                  </Checkbox>
                  <Checkbox
                    checked={syncRejectDelete}
                    onChange={(e) => setSyncRejectDelete(e.target.checked)}
                  >
                    为 Reject 回合提交删除审核
                  </Checkbox>
                  {canAutoApprove ? (
                    <Checkbox
                      checked={autoApproveL2Trim && syncTrim}
                      disabled={!syncTrim}
                      onChange={(e) => setAutoApproveL2Trim(e.target.checked)}
                    >
                      同步并自动审核通过 L2 裁剪（仅非 Reject 回合导出立即可用；Reject 删除仍需人工审核）
                    </Checkbox>
                  ) : null}
                </Space>
                <div>
                  <Space wrap>
                    <Button
                      type="primary"
                      icon={<Send aria-hidden="true" size={14} />}
                      loading={syncMutation.isPending}
                      disabled={
                        isRunning ||
                        (!syncTrim && !syncRecoveryTag && !syncRejectDelete)
                      }
                      onClick={() => syncMutation.mutate(activeJob.job_id)}
                    >
                      {canAutoApprove && syncTrim && autoApproveL2Trim
                        ? "同步并自动通过 L2 裁剪"
                        : "同步到数据标注（待审核）"}
                    </Button>
                    <Link to="/annotation">
                      <Button>前往数据标注审核</Button>
                    </Link>
                    <Link to="/model-annotation">
                      <Button>前往模型标注</Button>
                    </Link>
                  </Space>
                </div>
              </Card>

              {syncResult ? (
                <Alert
                  type={syncResult.failed_count > 0 ? "warning" : "success"}
                  showIcon
                  title={`同步完成：裁剪 ${syncResult.trimmed_count} 条，自动通过 ${syncResult.auto_approved_count ?? 0} 条，恢复打标 ${syncResult.recovery_tagged_count} 条，提交删除审核 ${syncResult.deletion_submitted_count} 条，跳过 ${syncResult.skipped_count} 条，失败 ${syncResult.failed_count} 条`}
                  description={
                    (syncResult.auto_approved_count ?? 0) > 0
                      ? "已自动审核通过的 L2 裁剪将在导出时直接生效；其余待审核标注及 Reject 删除需在“数据标注”审核通过后生效。"
                      : "所有变更均需在“数据标注”页面提交审核并通过后生效。"
                  }
                />
              ) : null}
            </Space>
          ) : null}

          <Space style={{ marginBottom: 10 }}>
            <Select
              aria-label="按分级筛选"
              placeholder="全部分级"
              allowClear
              value={tierFilter}
              style={{ minWidth: 180 }}
              options={(Object.keys(TIER_META) as EpisodeQcTier[]).map(
                (tier) => ({
                  value: tier,
                  label: TIER_META[tier].label,
                }),
              )}
              onChange={setTierFilter}
            />
          </Space>

          <Table<ModelQcEpisodeItem>
            size="small"
            rowKey={(row) => `${row.dataset_id}:${row.data_version_id}`}
            columns={columns}
            dataSource={filteredItems}
            pagination={{ pageSize: 12, hideOnSinglePage: true }}
            scroll={{ x: 960 }}
          />
        </Card>
      ) : null}
    </Space>
  );
}
