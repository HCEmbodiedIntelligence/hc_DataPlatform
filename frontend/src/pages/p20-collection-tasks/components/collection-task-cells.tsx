import { Button, Progress, Tag, Tooltip } from "antd";
import { CircleAlert } from "lucide-react";
import { TaskDataRequirements } from "../../../features/robots/TaskDataRequirements";
import { Link } from "react-router-dom";
import type { DatasetId } from "../../../entities/dataset";
import { routes } from "../../../features/datasets/model/routing";
import { isDomainError } from "../../../shared/api/domain-error";
import { StatusTag } from "../../../shared/ui/state/StatusTag";
import type {
  CollectionTask,
  CollectionTaskProgress,
} from "../../../features/collection-tasks/api";
import type { TaskProgressState } from "./CollectionTaskTable";
import styles from "../styles.module.css";

type TargetMetric = NonNullable<
  CollectionTaskProgress["attainment"]["package_count"]
>;
type QualityStatus = CollectionTaskProgress["attainment"]["quality_status"];

const numberFormat = new Intl.NumberFormat("zh-CN", {
  maximumFractionDigits: 1,
});
const percentFormat = new Intl.NumberFormat("zh-CN", {
  style: "percent",
  maximumFractionDigits: 1,
});
const compactDateTimeFormat = new Intl.DateTimeFormat("zh-CN", {
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  hour12: false,
});
const fullDateTimeFormat = new Intl.DateTimeFormat("zh-CN", {
  dateStyle: "long",
  timeStyle: "medium",
});

export function taskStatusCopy(status: CollectionTask["status"]): string {
  if (status === "ACTIVE") return "进行中";
  if (status === "CLOSED") return "已关闭";
  return "已取消";
}

export function formatTaskCode(taskCode: string): string {
  const compact = taskCode.replace(/\s+/gu, "");
  return /^\d+$/u.test(compact)
    ? `#${compact.replace(/^0+(?=\d)/u, "")}`
    : taskCode;
}

function formatDuration(seconds: number): string {
  if (seconds < 60) return `${numberFormat.format(seconds)} 秒`;
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  if (hours > 0) {
    return minutes > 0 ? `${hours} 小时 ${minutes} 分` : `${hours} 小时`;
  }
  return `${minutes} 分钟`;
}

function targetMetricStatusCopy(status: TargetMetric["status"]): string {
  if (status === "IN_PROGRESS") return "进行中";
  if (status === "MET") return "已达成";
  if (status === "EXCEEDED") return "已超出";
  return "状态未知";
}

function attainmentStatusCopy(
  status: CollectionTaskProgress["attainment"]["status"],
): string {
  if (status === "IN_PROGRESS") return "目标进行中";
  if (status === "ATTAINED") return "目标已达成";
  if (status === "EXCEEDED") return "目标已超出";
  return "未配置目标";
}

function qualityStatusCopy(status: QualityStatus): string {
  if (status === "PENDING_QC") return "存在未出质检包";
  if (status === "NOT_MET") return "未达到阈值";
  if (status === "MET") return "达到阈值";
  return "未配置";
}

function qualityToneClass(status: QualityStatus): string | undefined {
  if (status === "MET") return styles.qualityMet;
  if (status === "NOT_MET") return styles.qualityNotMet;
  if (status === "PENDING_QC") return styles.qualityPending;
  return styles.qualityUnconfigured;
}

function progressErrorDetail(error: unknown): string {
  if (!isDomainError(error)) {
    return "进度暂不可用；任务定义仍可查看。请重试这一行的进度。";
  }
  return `${error.message}${error.problemCode ? ` 问题代码：${error.problemCode}。` : ""}${error.requestId ? ` 请求 ID：${error.requestId}。` : ""}${error.retryable ? " 服务端允许重试。" : " 请核对任务或作用域后重试。"}`;
}

export function TaskIdentity({ task }: Readonly<{ task: CollectionTask }>) {
  return (
    <div className={styles.taskIdentity}>
      <Link
        aria-label={`查看采集任务 ${task.name}（${task.task_code}）的数据集`}
        className={styles.taskNameLink}
        to={routes.datasetDetail.build({
          datasetId: task.dataset_id as DatasetId,
          tab: "episodes",
          collectionTaskId: task.collection_task_id,
          returnTo: "/collection-tasks",
        })}
      >
        <strong title={task.name}>{task.name}</strong>
      </Link>
      {task.collection_description && (
        <span title={task.collection_description} style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
          {task.collection_description}
        </span>
      )}
      <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
        <code
          className={styles.taskCode}
          title={`原始任务码：${task.task_code}`}
          translate="no"
        >
          {formatTaskCode(task.task_code)}
        </code>
        {task.parent_task_spec_id ? (
          <Link to={`/data-trace?task=${encodeURIComponent(task.collection_task_id)}`}>
            <Tag color="purple" style={{ marginInlineEnd: 0 }}>DAgger 补采</Tag>
          </Link>
        ) : null}
        {task.target?.scene_fingerprint ? (
          <Tag
            title={`场景/标定指纹：${task.target.scene_fingerprint}`}
            style={{ marginInlineEnd: 0, maxWidth: 180, overflow: "hidden", textOverflow: "ellipsis" }}
          >
            {task.target.scene_fingerprint}
          </Tag>
        ) : null}
      </div>
    </div>
  );
}

export function ProgressUnavailable({
  progress,
}: Readonly<{ progress: TaskProgressState | undefined }>) {
  const detail = progressErrorDetail(progress?.error);
  return (
    <span className={styles.progressUnavailable}>
      <Tooltip title={detail}>
        <span aria-label={detail} className={styles.progressError}>
          <CircleAlert aria-hidden="true" size={15} />
          进度不可用
        </span>
      </Tooltip>
      {progress?.retry ? (
        <Button size="small" type="link" onClick={progress.retry}>
          重试
        </Button>
      ) : null}
    </span>
  );
}

function MetricProgress({
  actual,
  ariaLabel,
  label,
  metric,
  target,
  unit,
}: Readonly<{
  actual: number | null;
  ariaLabel: string;
  label: string;
  metric: TargetMetric | null;
  target: number | null;
  unit: "包" | "duration";
}>) {
  const formattedActual =
    actual === null
      ? unit === "duration"
        ? "时长待汇总"
        : "数量未知"
      : unit === "duration"
        ? formatDuration(actual)
        : `${numberFormat.format(actual)} 包`;
  const formattedTarget =
    target === null
      ? "未设置目标"
      : unit === "duration"
        ? formatDuration(target)
        : `${numberFormat.format(target)} 包`;
  const percent =
    metric?.progress == null
      ? null
      : Math.min(100, Math.max(0, metric.progress * 100));

  return (
    <div className={styles.metricProgress}>
      <span className={styles.metricHeading}>
        <b>{label}</b>
        {target !== null ? (
          <small>
            {metric ? targetMetricStatusCopy(metric.status) : "状态未知"}
          </small>
        ) : null}
      </span>
      <span className={styles.metricValue}>
        {formattedActual}
        {target !== null ? ` / ${formattedTarget}` : ` · ${formattedTarget}`}
      </span>
      {target !== null && percent !== null ? (
        <Progress
          aria-label={ariaLabel}
          percent={percent}
          showInfo={false}
          size="small"
          status="normal"
        />
      ) : null}
    </div>
  );
}

export function ReceivedProgress({
  compact = false,
  progress,
  task,
}: Readonly<{
  compact?: boolean;
  progress: TaskProgressState | undefined;
  task: CollectionTask;
}>) {
  if (progress?.pending && !progress.data) {
    return (
      <span className={styles.progressPending} role="status">
        正在加载进度…
      </span>
    );
  }
  if (!progress?.data) return <ProgressUnavailable progress={progress} />;

  const data = progress.data;
  const packageTarget = task.target?.package_count ?? null;
  const durationTarget = task.target?.duration_seconds ?? null;

  if (compact) {
    return (
      <div className={styles.progressSummary}>
        <strong className={styles.summaryValue}>
          {data.captures
            ? `${numberFormat.format(data.captures.received_count)} 条录制 · ${numberFormat.format(data.captures.episode_count)} 条成片`
            : `${numberFormat.format(data.received_package_count)} 包${packageTarget === null ? "" : ` / ${numberFormat.format(packageTarget)} 包`}`}
        </strong>
        <span className={styles.summaryMeta}>
          <span>
            已入库时长{" "}
            {data.captured_duration_seconds == null
              ? "时长待汇总"
              : formatDuration(data.captured_duration_seconds)}
          </span>
          {data.captures && data.captures.awaiting_slice_count > 0 ? (
            <span className={styles.qualityPending}>
              {numberFormat.format(data.captures.awaiting_slice_count)} 待分片
            </span>
          ) : data.attainment.status !== "NOT_CONFIGURED" ? (
            <span
              className={styles.attainmentStatus}
              data-status={data.attainment.status}
            >
              {attainmentStatusCopy(data.attainment.status)}
            </span>
          ) : null}
        </span>
      </div>
    );
  }

  return (
    <div className={styles.receivedProgress}>
      <span
        className={styles.attainmentStatus}
        data-status={data.attainment.status}
      >
        {attainmentStatusCopy(data.attainment.status)}
      </span>
      {data.captures && (
        <span className={styles.captureCounts}>
          <b>{data.captures.received_count} 条录制</b>
          <span>
            {data.captures.awaiting_slice_count} 待分片 ·{" "}
            {data.captures.episode_count} 条成片
          </span>
          <span>
            {data.captures.ready_episode_count} 已入库 ·{" "}
            {data.captures.failed_episode_count} 未通过
          </span>
        </span>
      )}
      <MetricProgress
        actual={data.received_package_count}
        ariaLabel="数据包接收目标进度"
        label="数据包"
        metric={data.attainment.package_count ?? null}
        target={packageTarget}
        unit="包"
      />
      <MetricProgress
        actual={data.captured_duration_seconds ?? null}
        ariaLabel="已入库时长目标进度"
        label="已入库时长"
        metric={data.attainment.duration_seconds ?? null}
        target={durationTarget}
        unit="duration"
      />
      {data.duration_unknown_package_count > 0 ? (
        <span className={styles.durationWarning}>
          <CircleAlert aria-hidden="true" size={13} />
          {numberFormat.format(data.duration_unknown_package_count)}{" "}
          条已入库成片时长未知
        </span>
      ) : null}
    </div>
  );
}

export function QualityProgress({
  compact = false,
  progress,
}: Readonly<{ compact?: boolean; progress: TaskProgressState | undefined }>) {
  if (progress?.pending && !progress.data) {
    return <span className={styles.mutedValue}>质检加载中…</span>;
  }
  if (!progress?.data) {
    return <span className={styles.mutedValue}>质量结果不可用</span>;
  }

  const data = progress.data;
  const { qc } = data;
  const qualityStatus = data.attainment.quality_status;
  const passRate = qc.evaluated_count > 0 ? (qc.pass_rate.value ?? null) : null;
  const threshold = data.attainment.quality_threshold ?? null;

  return (
    <div className={compact ? styles.progressSummary : styles.qualityProgress}>
      {!compact ? (
        <div
          aria-label={`Pass ${qc.pass_count}，Risk ${qc.risk_count}，Reject ${qc.reject_count}，未出质检 ${qc.pending_count}`}
          className={styles.qcCounts}
        >
          <span className={styles.qcPass}>
            P {numberFormat.format(qc.pass_count)}
          </span>
          <span className={styles.qcRisk}>
            R {numberFormat.format(qc.risk_count)}
          </span>
          <span className={styles.qcReject}>
            X {numberFormat.format(qc.reject_count)}
          </span>
          <span className={styles.qcPending}>
            未出质检 {numberFormat.format(qc.pending_count)}
          </span>
        </div>
      ) : null}
      {passRate !== null ? (
        <strong
          className={`${styles.passRate} ${qualityToneClass(qualityStatus)}`}
        >
          通过率 {percentFormat.format(passRate)}
        </strong>
      ) : (
        <span className={styles.mutedValue}>暂无已评估数据</span>
      )}
      {compact ? (
        <span
          className={`${styles.summaryMeta} ${qualityToneClass(qualityStatus)}`}
        >
          {qc.pending_count > 0
            ? `${numberFormat.format(qc.pending_count)} 待质检`
            : qualityStatus === "NOT_CONFIGURED"
              ? `${numberFormat.format(qc.evaluated_count)} 已评估`
              : qualityStatusCopy(qualityStatus)}
        </span>
      ) : (
        <small className={styles.qualityRequirement}>
          {threshold === null
            ? "未配置质量阈值"
            : `阈值 ${percentFormat.format(threshold)}`}
          <span aria-hidden="true"> · </span>
          <b className={qualityToneClass(qualityStatus)}>
            {qualityStatusCopy(qualityStatus)}
          </b>
        </small>
      )}
      {!compact && data.acceptance ? (
        <small className={styles.qualityRequirement}>
          <Tag
            color={
              data.acceptance.effective_stage === "ROLLBACK_FULL"
                ? "error"
                : data.acceptance.effective_stage === "PRODUCTION_SAMPLING"
                  ? "processing"
                  : "default"
            }
          >
            {data.acceptance.effective_stage === "ROLLBACK_FULL"
              ? "已触发回退全检"
              : data.acceptance.effective_stage === "PRODUCTION_SAMPLING"
                ? `正式抽检 ${Math.round(data.acceptance.sampling_ratio * 100)}%`
                : "试采全检"}
          </Tag>
          {data.acceptance.manual_reviewed_count > 0 &&
          data.acceptance.manual_pass_rate.value != null
            ? ` 人工通过率 ${percentFormat.format(data.acceptance.manual_pass_rate.value)}`
            : ` 应抽样 >= ${data.acceptance.sampling_target_count} 条`}
          {data.acceptance.effective_billable_duration_seconds != null
            ? ` · 折算有效 ${(data.acceptance.effective_billable_duration_seconds / 60).toFixed(1)} min`
            : ""}
          {` · SLA T+${data.acceptance.feedback_sla_days}`}
        </small>
      ) : null}
    </div>
  );
}

function sourceSummary(progress: CollectionTaskProgress): {
  compact: string;
  detail: string;
} {
  const sources = progress.observed_sources;
  const total =
    sources.device_ids.length +
    sources.camera_ids.length +
    sources.topic_names.length;
  if (total === 0) {
    return {
      compact: "未识别来源",
      detail: "当前进度尚未识别设备、相机或 Topic 来源。",
    };
  }
  const parts = [
    sources.device_ids.length > 0 ? `${sources.device_ids.length} 设备` : null,
    sources.camera_ids.length > 0 ? `${sources.camera_ids.length} 相机` : null,
    sources.topic_names.length > 0
      ? `${sources.topic_names.length} Topic`
      : null,
  ].filter((part): part is string => part !== null);
  const detailParts = [
    sources.device_ids.length > 0
      ? `设备：${sources.device_ids.join("、")}`
      : null,
    sources.camera_ids.length > 0
      ? `相机：${sources.camera_ids.join("、")}`
      : null,
    sources.topic_names.length > 0
      ? `Topic：${sources.topic_names.join("、")}`
      : null,
  ].filter((part): part is string => part !== null);
  return { compact: parts.join(" · "), detail: detailParts.join("；") };
}

export function ProgressTime({
  progress,
}: Readonly<{ progress: TaskProgressState | undefined }>) {
  if (progress?.pending && !progress.data) {
    return <span className={styles.mutedValue}>时间加载中…</span>;
  }
  if (!progress?.data) {
    return <span className={styles.mutedValue}>数据截至不可用</span>;
  }

  const date = new Date(progress.data.as_of);
  if (Number.isNaN(date.valueOf())) {
    return <span className={styles.progressError}>数据截至时间不可用</span>;
  }
  const sources = sourceSummary(progress.data);

  return (
    <div className={styles.progressTime}>
      <time
        dateTime={progress.data.as_of}
        title={fullDateTimeFormat.format(date)}
      >
        {compactDateTimeFormat.format(date)}
      </time>
      <small title={sources.detail}>{sources.compact}</small>
    </div>
  );
}

export function dropdownContainer(): HTMLElement {
  return document.body;
}

export function TaskDetails({
  task,
  progress,
}: Readonly<{
  task: CollectionTask;
  progress: TaskProgressState | undefined;
}>) {
  return (
    <section aria-label="任务详情">
      <TaskDataRequirements taskId={task.collection_task_id} />
      <dl className={styles.taskDetails}>
        <dt>任务码</dt>
        <dd>
          <code translate="no">{task.task_code}</code>
        </dd>
        <dt>关联数据集</dt>
        <dd>
          <code translate="no">{task.dataset_id}</code>
        </dd>
        <dt>采集描述</dt>
        <dd style={{ whiteSpace: "pre-wrap" }}>{task.collection_description || "尚未填写"}</dd>
        {Object.entries(task.upload_day_notes ?? {}).sort(([a], [b]) => b.localeCompare(a)).map(([day, note]) => (
          <div key={day} style={{ display: "contents" }}>
            <dt>{day}</dt>
            <dd style={{ whiteSpace: "pre-wrap" }}>{note}</dd>
          </div>
        ))}
        <dt>采集场景</dt>
        <dd>{task.scenario}</dd>
        {task.description ? (
          <>
            <dt>任务说明</dt>
            <dd>{task.description}</dd>
          </>
        ) : null}
        <dt>接收与目标</dt>
        <dd>
          <ReceivedProgress progress={progress} task={task} />
        </dd>
        <dt>质量结果</dt>
        <dd>
          <QualityProgress progress={progress} />
        </dd>
        <dt>数据截至</dt>
        <dd>
          <ProgressTime progress={progress} />
        </dd>
      </dl>
    </section>
  );
}

