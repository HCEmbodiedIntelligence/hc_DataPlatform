import {
  Alert,
  Button,
  Collapse,
  Empty,
  Popconfirm,
  Progress,
  Space,
  Table,
  Tag,
} from "antd";
import { Copy, Download, Trash2 } from "lucide-react";
import { useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { annotationRoutes } from "../../features/annotation/routing";
import styles from "../../features/quality/EpisodeWorkspace.module.css";
import type {
  EpisodeQcTier,
  ModelQcEpisodeItem,
  ModelQcJobStatus,
  ModelQcSyncResponse,
  QcEpisodeCandidate,
} from "../../features/quality/model-qc-api";
import {
  formatModelQcReason,
  formatModelQcReasonList,
  MODEL_QC_TIER_META,
} from "../../features/quality/model-qc-labels";

const batchDateTimeFmt = new Intl.DateTimeFormat("zh-CN", {
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  hour12: false,
});

function formatJobTabLabel(job: ModelQcJobStatus): string {
  const clock = batchDateTimeFmt.format(new Date(job.created_at * 1000));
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

export function QcReportPanel({
  jobs,
  activeJob,
  episodeByVersion,
  canSubmitDeletion,
  syncPending,
  syncResult,
  syncError,
  cancelPending,
  onSelectJob,
  onCancelJob,
  onLocateEpisode,
  onSubmitRejectDeletion,
}: Readonly<{
  jobs: readonly ModelQcJobStatus[];
  activeJob: ModelQcJobStatus | undefined;
  episodeByVersion: ReadonlyMap<string, QcEpisodeCandidate>;
  canSubmitDeletion: boolean;
  syncPending: boolean;
  syncResult: ModelQcSyncResponse | null;
  syncError: string | null;
  cancelPending: boolean;
  onSelectJob: (jobId: string) => void;
  onCancelJob: (jobId: string) => void;
  onLocateEpisode: (dataVersionId: string, tier?: EpisodeQcTier) => void;
  onSubmitRejectDeletion: (jobId: string) => void;
}>) {
  const [copied, setCopied] = useState(false);

  const rejectedItems = useMemo(
    () => (activeJob?.items ?? []).filter((item) => item.tier === "Reject"),
    [activeJob],
  );

  if (!activeJob) {
    return (
      <section className={styles.reportShell} aria-label="质检报告">
        <Empty description="暂无模型质检批次记录，请先在「待质检」或「全部」中选择 Episode 并启动模型质检。" />
      </section>
    );
  }

  const isRunning = activeJob.status === "running" || activeJob.status === "queued";
  const report = activeJob.report;
  const counts = {
    standard:
      report?.tier_counts["A-Standard"] ??
      activeJob.items.filter((i) => i.tier === "A-Standard").length,
    recovery:
      report?.tier_counts["A-Recovery"] ??
      activeJob.items.filter((i) => i.tier === "A-Recovery").length,
    review:
      report?.tier_counts["Review"] ??
      activeJob.items.filter((i) => i.tier === "Review").length,
    reject:
      report?.tier_counts["Reject"] ?? rejectedItems.length,
  };
  const total = report?.total_episodes ?? activeJob.total_episodes;
  const passedTotal = counts.standard + counts.recovery;
  const passRate = total > 0 ? Math.round((passedTotal / total) * 100) : 0;

  const copyMarkdown = async () => {
    if (!report?.markdown) return;
    try {
      await navigator.clipboard.writeText(report.markdown);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      setCopied(false);
    }
  };

  const downloadMarkdown = () => {
    if (!report?.markdown) return;
    const blob = new Blob([report.markdown], { type: "text/markdown;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = `model-qc-report-${activeJob.job_id}.md`;
    link.click();
    URL.revokeObjectURL(url);
  };

  const maxRejectCount = Math.max(
    1,
    ...(report?.top_reject_reasons.map((item) => item.count) ?? [1]),
  );

  return (
    <section className={styles.reportShell} aria-label="质检报告">
      <div className={styles.reportToolbar}>
        <div className={styles.reportBatchMeta}>
          <h2 style={{ margin: 0, fontSize: 16, fontWeight: 680 }}>
            批次质检报告
          </h2>
          <span className={styles.muted}>
            {activeJob.config.scheme_name
              ? `方案「${activeJob.config.scheme_name}」`
              : "通用语义质检"}
            {activeJob.config.model_name ? ` · 模型 ${activeJob.config.model_name}` : ""}
            {` · ${batchDateTimeFmt.format(new Date(activeJob.created_at * 1000))}`}
          </span>
        </div>
        <Space wrap>
          {isRunning && (
            <Button
              size="small"
              danger
              loading={cancelPending}
              onClick={() => onCancelJob(activeJob.job_id)}
            >
              停止质检
            </Button>
          )}
          {report?.markdown && (
            <>
              <Button
                size="small"
                icon={<Copy size={14} aria-hidden="true" />}
                onClick={() => void copyMarkdown()}
              >
                {copied ? "已复制" : "复制报告"}
              </Button>
              <Button
                size="small"
                icon={<Download size={14} aria-hidden="true" />}
                onClick={downloadMarkdown}
              >
                下载 Markdown
              </Button>
            </>
          )}
        </Space>
      </div>

      {jobs.length > 1 && (
        <div
          role="group"
          aria-label="切换质检批次"
          className={styles.jobSwitcher}
          style={{ marginTop: 10 }}
        >
          {jobs.slice(0, 10).map((job) => (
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
              onClick={() => onSelectJob(job.job_id)}
            >
              {formatJobTabLabel(job)}
            </button>
          ))}
        </div>
      )}

      {isRunning && (
        <Progress
          percent={Math.round(
            (100 * activeJob.processed_episodes) / Math.max(1, activeJob.total_episodes),
          )}
          status="active"
          style={{ marginTop: 10 }}
        />
      )}

      {activeJob.error && (
        <Alert
          type="error"
          showIcon
          style={{ marginTop: 12 }}
          title={activeJob.error}
        />
      )}

      <div className={styles.kpiGrid} style={{ marginTop: 14 }}>
        <div className={styles.kpiCard}>
          <span>本批质检总数</span>
          <strong>{total}</strong>
          <small className={styles.muted}>已处理 {activeJob.processed_episodes} 条</small>
        </div>
        <div className={styles.kpiCard}>
          <span>合格率（标准 + 含纠错）</span>
          <strong>
            {passedTotal} <small style={{ fontSize: 13, fontWeight: 600 }}>({passRate}%)</small>
          </strong>
          <small className={styles.muted}>
            标准 {counts.standard} · 含纠错 {counts.recovery}
          </small>
        </div>
        <div className={styles.kpiCard}>
          <span>待复核</span>
          <strong>{counts.review}</strong>
          <small className={styles.muted}>建议人工查看回放定夺</small>
        </div>
        <div className={`${styles.kpiCard} ${counts.reject > 0 ? styles.kpiCardDanger : ""}`}>
          <span>不合格（已拒绝）</span>
          <strong>{counts.reject}</strong>
          <small className={styles.muted}>不会自动删除原始数据</small>
        </div>
      </div>

      {report?.recovery_warning && (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 14 }}
          title={report.recovery_warning}
        />
      )}

      <div className={styles.reportCard}>
        <div className={styles.reportCardHeader}>
          <div>
            <h3>不合格（已拒绝）数据明细（{rejectedItems.length} 条）</h3>
            <p className={styles.muted} style={{ margin: "2px 0 0", fontSize: 12 }}>
              下列 Episode 被模型判定为不合格，可通过查看回放人工核查；确认无需保留时可一键提交剔除审核。
            </p>
          </div>
          {rejectedItems.length > 0 && canSubmitDeletion && activeJob.status === "done" && (
            <Popconfirm
              title={`确认对本批 ${rejectedItems.length} 条不合格数据提交剔除审核？`}
              description="仅发起删除审核申请，需人工审核确认后才会移除，不会立即删除原始数据。"
              okText="确认提交"
              cancelText="取消"
              onConfirm={() => onSubmitRejectDeletion(activeJob.job_id)}
            >
              <Button
                danger
                type="primary"
                size="small"
                icon={<Trash2 size={14} aria-hidden="true" />}
                loading={syncPending}
              >
                提交剔除审核（{rejectedItems.length} 条）
              </Button>
            </Popconfirm>
          )}
        </div>

        {syncError && (
          <Alert
            type="error"
            showIcon
            style={{ marginBottom: 10 }}
            title={syncError}
          />
        )}
        {syncResult && (
          <Alert
            type="success"
            showIcon
            style={{ marginBottom: 10 }}
            title={`已提交剔除审核 ${syncResult.deletion_submitted_count} 条，标记含纠错 ${syncResult.recovery_tagged_count} 条，目标物标签 ${syncResult.sku_tagged_count ?? 0} 条，跳过 ${syncResult.skipped_count} 条`}
            action={
              <Link to="/annotations">
                <Button size="small" type="link">
                  前往数据标注审核
                </Button>
              </Link>
            }
          />
        )}

        {rejectedItems.length === 0 ? (
          <Alert
            type="success"
            showIcon
            title="本批次无不合格数据"
            description="所有已质检 Episode 均未触发不合格判定。"
          />
        ) : (
          <Table<ModelQcEpisodeItem>
            size="small"
            rowKey="data_version_id"
            dataSource={rejectedItems}
            pagination={{ pageSize: 10, hideOnSinglePage: true }}
            scroll={{ x: "max-content" }}
            columns={[
              {
                title: "Episode",
                key: "episode",
                render: (_, item) => {
                  const candidate = episodeByVersion.get(item.data_version_id);
                  return (
                    <div className={styles.identity}>
                      <strong>
                        {candidate?.label ?? item.source_file_name ?? item.episode_id}
                      </strong>
                      <small>
                        {candidate?.collection_task_name?.trim()
                          ? `${candidate.collection_task_name.trim()}${candidate.collection_task_code ? ` · ${candidate.collection_task_code}` : ""}`
                          : `数据集 ${item.dataset_id}`}
                      </small>
                    </div>
                  );
                },
              },
              {
                title: "拒绝原因（中文）",
                key: "reasons",
                render: (_, item) => {
                  const labels = formatModelQcReasonList(item.tier_reasons);
                  return (
                    <Space wrap size={[4, 4]}>
                      <Tag color={MODEL_QC_TIER_META.Reject.color}>
                        {MODEL_QC_TIER_META.Reject.shortLabel}
                      </Tag>
                      {labels.length > 0 ? (
                        labels.map((label) => (
                          <Tag key={label} color="error">
                            {label}
                          </Tag>
                        ))
                      ) : (
                        <Tag color="error">未通过质检</Tag>
                      )}
                    </Space>
                  );
                },
              },
              {
                title: "模型详细说明",
                key: "reasoning",
                width: 340,
                render: (_, item) => (
                  <span style={{ fontSize: 12, color: "var(--hc-color-text-muted, #475569)" }}>
                    {item.l3?.reasoning || item.error || "无额外文字说明"}
                  </span>
                ),
              },
              {
                title: "操作",
                key: "actions",
                width: 160,
                render: (_, item) => {
                  const taskId =
                    item.task_id ?? episodeByVersion.get(item.data_version_id)?.task_id;
                  return (
                    <Space size={10}>
                      {taskId && (
                        <Link to={annotationRoutes.task.build({ taskId })}>
                          查看回放
                        </Link>
                      )}
                      <button
                        type="button"
                        className={styles.inlineLinkBtn}
                        onClick={() => onLocateEpisode(item.data_version_id, "Reject")}
                      >
                        在列表中定位
                      </button>
                    </Space>
                  );
                },
              },
            ]}
          />
        )}
      </div>

      <div className={styles.reportTwoCol}>
        <div className={styles.reportCard}>
          <h3>不合格原因分布（中文）</h3>
          {report && report.top_reject_reasons.length > 0 ? (
            <ul className={styles.reasonBarList}>
              {report.top_reject_reasons.map((item) => (
                <li key={item.reason}>
                  <div className={styles.reasonBarHead}>
                    <span>{formatModelQcReason(item.reason)}</span>
                    <strong>{item.count} 条</strong>
                  </div>
                  <div className={styles.reasonBarTrack} aria-hidden="true">
                    <i
                      style={{
                        width: `${Math.max(4, Math.round((item.count / maxRejectCount) * 100))}%`,
                      }}
                    />
                  </div>
                </li>
              ))}
            </ul>
          ) : (
            <p className={styles.muted} style={{ margin: "8px 0 0", fontSize: 13 }}>
              暂无不合格原因记录。
            </p>
          )}
        </div>

        <div className={styles.reportCard}>
          <h3>目标物 / SKU 分布</h3>
          {report && report.object_cluster_distribution.length > 0 ? (
            <Space wrap size={[6, 6]} style={{ marginTop: 6 }}>
              {report.object_cluster_distribution.map((item) => (
                <Tag
                  key={item.cluster}
                  color={item.is_long_tail ? "gold" : "blue"}
                >
                  {item.cluster}: {item.count} 条 ({Math.round(item.ratio * 100)}%)
                  {item.is_long_tail ? " · 长尾" : ""}
                </Tag>
              ))}
            </Space>
          ) : (
            <p className={styles.muted} style={{ margin: "8px 0 0", fontSize: 13 }}>
              本批次未识别出额外目标物聚类标签。
            </p>
          )}
        </div>
      </div>

      {report && report.static_joints.length > 0 && (
        <div className={styles.reportCard}>
          <h3>零方差死轴预警</h3>
          <Table
            size="small"
            rowKey="index"
            pagination={false}
            dataSource={[...report.static_joints]}
            columns={[
              { title: "索引", dataIndex: "index", key: "index", width: 80 },
              { title: "关节名称", dataIndex: "name", key: "name" },
              {
                title: "标准差 (rad)",
                dataIndex: "std_rad",
                key: "std_rad",
                render: (v: number) => v.toExponential(2),
              },
            ]}
          />
        </div>
      )}

      {report?.markdown && (
        <Collapse
          ghost
          size="small"
          style={{ marginTop: 10 }}
          items={[
            {
              key: "md",
              label: "查看 Markdown 报告原文",
              children: <pre className={styles.reportMarkdown}>{report.markdown}</pre>,
            },
          ]}
        />
      )}
    </section>
  );
}
