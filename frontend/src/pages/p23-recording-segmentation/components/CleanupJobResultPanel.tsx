import {
  Alert,
  Button,
  Checkbox,
  Input,
  Progress,
  Space,
  Table,
  Tag,
  Typography,
} from "antd";
import type { ColumnsType } from "antd/es/table";
import { Copy, Download, Search, Send } from "lucide-react";
import { type CSSProperties, useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { annotationRoutes } from "../../../features/annotation/routing";
import type {
  EpisodeQcTier,
  ModelQcEpisodeItem,
  ModelQcJobStatus,
  ModelQcSyncResponse,
} from "../../../features/quality/model-qc-api";
import styles from "./RecordingCleanupWorkspace.module.css";

export const JOB_STATUS_META: Readonly<
  Record<
    ModelQcJobStatus["status"],
    { label: string; tagColor: string; dotClass: string }
  >
> = {
  queued: { label: "排队中", tagColor: "processing", dotClass: "statusDotRunning" },
  running: { label: "运行中", tagColor: "processing", dotClass: "statusDotRunning" },
  done: { label: "已完成", tagColor: "success", dotClass: "statusDotDone" },
  cancelled: { label: "已取消", tagColor: "default", dotClass: "statusDotCancelled" },
  failed: { label: "失败", tagColor: "error", dotClass: "statusDotFailed" },
};

const TIER_META: Readonly<
  Record<
    EpisodeQcTier,
    { label: string; shortLabel: string; color: string; accent: string }
  >
> = {
  "A-Standard": {
    label: "A-Standard（直接入库）",
    shortLabel: "A-Standard",
    color: "success",
    accent: "#16a34a",
  },
  "A-Recovery": {
    label: "A-Recovery（黄金恢复）",
    shortLabel: "A-Recovery",
    color: "gold",
    accent: "#d97706",
  },
  Review: {
    label: "Review（人工复核）",
    shortLabel: "Review",
    color: "warning",
    accent: "#ea580c",
  },
  Reject: {
    label: "Reject（建议剔除）",
    shortLabel: "Reject",
    color: "error",
    accent: "#dc2626",
  },
};

const TIER_ORDER: readonly EpisodeQcTier[] = [
  "A-Standard",
  "A-Recovery",
  "Review",
  "Reject",
];

function downloadText(filename: string, content: string, mime: string) {
  const blob = new Blob([content], { type: mime });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.click();
  URL.revokeObjectURL(url);
}

function formatRatio(count: number, total: number): string {
  if (total <= 0) return "0%";
  return `${Math.round((count / total) * 100)}%`;
}

export interface CleanupSyncState {
  readonly syncTrim: boolean;
  readonly syncRecoveryTag: boolean;
  readonly syncRejectDelete: boolean;
  readonly reopenApproved: boolean;
  readonly canAutoApprove: boolean;
  readonly autoApproveL2Trim: boolean;
  readonly onChange: (patch: Partial<Omit<CleanupSyncState, "onChange">>) => void;
}

export function CleanupJobResultPanel({
  activeJob,
  isRunning,
  syncState,
  syncResult,
  syncPending,
  onSync,
}: {
  readonly activeJob: ModelQcJobStatus;
  readonly isRunning: boolean;
  readonly syncState: CleanupSyncState;
  readonly syncResult: ModelQcSyncResponse | null;
  readonly syncPending: boolean;
  readonly onSync: (jobId: string) => void;
}) {
  const [tierFilter, setTierFilter] = useState<EpisodeQcTier | undefined>();
  const [itemSearch, setItemSearch] = useState("");
  const [copiedNotice, setCopiedNotice] = useState(false);

  const report = activeJob.report;
  const statusMeta = JOB_STATUS_META[activeJob.status];
  const pct =
    activeJob.total_episodes > 0
      ? Math.round(
          (activeJob.processed_episodes / activeJob.total_episodes) * 100,
        )
      : activeJob.status === "done"
        ? 100
        : 0;

  const tierCounts = useMemo(() => {
    const counts: Record<EpisodeQcTier, number> = {
      "A-Standard": 0,
      "A-Recovery": 0,
      Review: 0,
      Reject: 0,
    };
    for (const item of activeJob.items) {
      counts[item.tier] = (counts[item.tier] ?? 0) + 1;
    }
    return counts;
  }, [activeJob.items]);

  const filteredItems = useMemo(() => {
    const q = itemSearch.trim().toLowerCase();
    return activeJob.items.filter((item) => {
      if (tierFilter && item.tier !== tierFilter) return false;
      if (!q) return true;
      return (
        (item.source_file_name ?? "").toLowerCase().includes(q) ||
        item.episode_id.toLowerCase().includes(q)
      );
    });
  }, [activeJob.items, itemSearch, tierFilter]);

  const columns: ColumnsType<ModelQcEpisodeItem> = [
    {
      title: "Episode / 文件",
      key: "episode",
      width: 220,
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
            {meta.shortLabel}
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
            <Tag
              color={row.l3.task_success ? "success" : "error"}
              title={row.l3.reasoning ?? undefined}
            >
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
          <Link to={annotationRoutes.task.build({ taskId: row.task_id })}>
            查看标注
          </Link>
        ) : (
          <Link to={annotationRoutes.annotate.build()}>前往标注</Link>
        ),
    },
  ];

  const toggleTier = (tier: EpisodeQcTier) => {
    setTierFilter((prev) => (prev === tier ? undefined : tier));
  };

  return (
    <section className={styles.panel} aria-label="清理任务结果">
      <header className={styles.panelHeader}>
        <div className={styles.panelTitleGroup}>
          <h3 className={styles.panelTitle} title={activeJob.job_id}>
            清理结果 · {activeJob.config.scheme_name ?? "自定义方案"}
          </h3>
          <Tag color={statusMeta.tagColor}>{statusMeta.label}</Tag>
          <span className={styles.panelMeta} title={activeJob.job_id}>
            任务 {activeJob.job_id.slice(0, 8)} ·{" "}
            {activeJob.config.dataset_ids.length} 个数据集 ·{" "}
            {activeJob.processed_episodes} / {activeJob.total_episodes || "?"} 回合
          </span>
        </div>
        {report ? (
          <Space wrap size={6}>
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
        ) : null}
      </header>

      <div className={styles.panelBody}>
        {activeJob.status === "failed" ? (
          <Alert
            type="error"
            showIcon
            title="清理任务执行失败"
            description={
              activeJob.error || "后端任务执行异常，请检查数据与模型配置后重试。"
            }
          />
        ) : null}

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
          <>
            <div className={styles.kpiGrid} role="group" aria-label="批次体检分级汇总">
              {(["A-Standard", "A-Recovery"] as const).map((tier) => {
                const count = report.tier_counts[tier] ?? 0;
                const active = tierFilter === tier;
                return (
                  <button
                    key={tier}
                    type="button"
                    aria-pressed={active}
                    className={`${styles.kpiTile}${active ? ` ${styles.kpiTileActive}` : ""}`}
                    style={{ "--kpi-accent": TIER_META[tier].accent } as CSSProperties}
                    onClick={() => toggleTier(tier)}
                  >
                    <span className={styles.kpiLabel}>{TIER_META[tier].label}</span>
                    <span className={styles.kpiValueRow}>
                      <span className={styles.kpiValue}>{count}</span>
                      <span className={styles.kpiRatio}>
                        {formatRatio(count, report.total_episodes)}
                      </span>
                    </span>
                  </button>
                );
              })}

              <div
                className={styles.kpiTile}
                style={{ "--kpi-accent": "#2563eb" } as CSSProperties}
              >
                <span className={styles.kpiLabel}>L2 裁剪救活数</span>
                <span className={styles.kpiValueRow}>
                  <span className={styles.kpiValue}>{report.l2_repaired_count}</span>
                  <span className={styles.kpiRatio}>
                    {formatRatio(report.l2_repaired_count, report.total_episodes)}
                  </span>
                </span>
              </div>

              {(["Review", "Reject"] as const).map((tier) => {
                const count = report.tier_counts[tier] ?? 0;
                const active = tierFilter === tier;
                return (
                  <button
                    key={tier}
                    type="button"
                    aria-pressed={active}
                    className={`${styles.kpiTile}${active ? ` ${styles.kpiTileActive}` : ""}`}
                    style={{ "--kpi-accent": TIER_META[tier].accent } as CSSProperties}
                    onClick={() => toggleTier(tier)}
                  >
                    <span className={styles.kpiLabel}>{TIER_META[tier].label}</span>
                    <span className={styles.kpiValueRow}>
                      <span className={styles.kpiValue}>{count}</span>
                      <span className={styles.kpiRatio}>
                        {formatRatio(count, report.total_episodes)}
                      </span>
                    </span>
                  </button>
                );
              })}
            </div>

            {report.top_reject_reasons.length > 0 ? (
              <div className={styles.rejectReasonsRow}>
                <span>Top 拒收原因：</span>
                {report.top_reject_reasons.map((entry) => (
                  <Tag key={entry.reason} color="red">
                    {entry.reason} ({entry.count})
                  </Tag>
                ))}
              </div>
            ) : null}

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

            <div className={styles.syncBar}>
              <div className={styles.syncBarTitle}>
                步骤 3 · 同步到数据标注与审核
                <span className={styles.syncBarSubtitle}>
                  不修改入库原件，审核通过后导出正式生效
                </span>
              </div>
              <div className={styles.syncOptions}>
                <Checkbox
                  checked={syncState.syncTrim}
                  onChange={(e) => syncState.onChange({ syncTrim: e.target.checked })}
                >
                  写入 L2 帧级裁剪草稿
                </Checkbox>
                <Checkbox
                  checked={syncState.syncRecoveryTag}
                  onChange={(e) =>
                    syncState.onChange({ syncRecoveryTag: e.target.checked })
                  }
                >
                  为 A-Recovery 自动打恢复标签
                </Checkbox>
                <Checkbox
                  checked={syncState.syncRejectDelete}
                  onChange={(e) =>
                    syncState.onChange({ syncRejectDelete: e.target.checked })
                  }
                >
                  为 Reject 回合提交删除审核
                </Checkbox>
                <Checkbox
                  checked={syncState.reopenApproved}
                  onChange={(e) =>
                    syncState.onChange({ reopenApproved: e.target.checked })
                  }
                >
                  允许重开已审核通过的标注任务
                </Checkbox>
                {syncState.canAutoApprove ? (
                  <Checkbox
                    checked={syncState.autoApproveL2Trim && syncState.syncTrim}
                    disabled={!syncState.syncTrim}
                    onChange={(e) =>
                      syncState.onChange({ autoApproveL2Trim: e.target.checked })
                    }
                  >
                    同步并自动审核通过 L2 裁剪（仅非 Reject 回合导出立即可用；Reject 删除仍需人工审核）
                  </Checkbox>
                ) : null}
              </div>
              <div className={styles.syncActions}>
                <Button
                  type="primary"
                  icon={<Send aria-hidden="true" size={14} />}
                  loading={syncPending}
                  disabled={
                    isRunning ||
                    (!syncState.syncTrim &&
                      !syncState.syncRecoveryTag &&
                      !syncState.syncRejectDelete)
                  }
                  onClick={() => onSync(activeJob.job_id)}
                >
                  {syncState.canAutoApprove &&
                  syncState.syncTrim &&
                  syncState.autoApproveL2Trim
                    ? "同步并自动通过 L2 裁剪"
                    : "同步到数据标注（待审核）"}
                </Button>
                <Link to={annotationRoutes.annotate.build()}>
                  <Button>前往数据标注审核</Button>
                </Link>
                <Link to="/annotations/model">
                  <Button>前往模型标注</Button>
                </Link>
              </div>
            </div>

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
          </>
        ) : null}

        <div className={styles.tableToolbar}>
          <div className={styles.filterPills} role="group" aria-label="按分级筛选">
            <button
              type="button"
              aria-pressed={!tierFilter}
              className={`${styles.filterPill}${!tierFilter ? ` ${styles.filterPillActive}` : ""}`}
              onClick={() => setTierFilter(undefined)}
            >
              全部 ({activeJob.items.length})
            </button>
            {TIER_ORDER.map((tier) => {
              const active = tierFilter === tier;
              return (
                <button
                  key={tier}
                  type="button"
                  aria-pressed={active}
                  className={`${styles.filterPill}${active ? ` ${styles.filterPillActive}` : ""}`}
                  onClick={() => toggleTier(tier)}
                >
                  {TIER_META[tier].shortLabel} ({tierCounts[tier]})
                </button>
              );
            })}
          </div>
          <Input
            className={styles.searchInput}
            allowClear
            prefix={<Search aria-hidden="true" size={14} />}
            placeholder="搜索文件名或 Episode ID"
            aria-label="搜索清理结果明细"
            value={itemSearch}
            onChange={(e) => setItemSearch(e.target.value)}
          />
        </div>

        <Table<ModelQcEpisodeItem>
          size="small"
          rowKey={(row) => `${row.dataset_id}:${row.data_version_id}`}
          columns={columns}
          dataSource={filteredItems}
          pagination={{ pageSize: 12, hideOnSinglePage: true }}
          scroll={{ x: 960 }}
        />
      </div>
    </section>
  );
}
