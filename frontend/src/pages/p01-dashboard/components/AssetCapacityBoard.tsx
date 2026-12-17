import { Select } from "antd";
import {
  ChevronRight,
  CircleAlert,
} from "lucide-react";
import { lazy, Suspense, useState } from "react";
import { Link } from "react-router-dom";
import { dataUploadRoutes } from "../../../shared/routing/navigation-routes";
import type {
  DashboardDataIssue,
  DashboardScope,
  DashboardTaskStatus,
} from "../../../features/dashboard/types";
import { StatusTag } from "../../../shared/ui";
import {
  DashboardSectionNotice,
  sectionLabel,
  sectionTone,
} from "./DashboardSectionNotice";
import styles from "./AssetCapacityBoard.module.css";

const TaskIssueDrawer = lazy(() => import("./TaskIssueDrawer"));

type TaskStage = DashboardTaskStatus["pipeline"]["stages"][number];
type TaskStageCode = TaskStage["stage"];

const ALL_TASKS_VALUE = "__all_tasks__";

const stageOrder = [
  "TASK_EXECUTION",
  "PACKAGE_UPLOAD",
  "RAW_RECEIPT",
  "AUTOMATIC_VALIDATION",
  "STANDARDIZATION",
  "ANNOTATION",
  "REVIEW",
  "PUBLICATION",
] as const satisfies readonly TaskStageCode[];

const stageTargetRoutes: Record<TaskStageCode, string> = {
  TASK_EXECUTION: "/collection-tasks",
  PACKAGE_UPLOAD: "/ingest/uploads/records",
  RAW_RECEIPT: "/recordings",
  AUTOMATIC_VALIDATION: "/manual/issues",
  STANDARDIZATION: "/datasets",
  ANNOTATION: "/annotations/annotate",
  REVIEW: "/annotations/review",
  PUBLICATION: "/exports",
};

const stagePresentation: Readonly<
  Record<
    TaskStageCode,
    Readonly<{ label: string; eyebrow: string; group: "ingest" | "quality" | "backlog" }>
  >
> = {
  TASK_EXECUTION: { label: "采集", eyebrow: "已登记", group: "ingest" },
  PACKAGE_UPLOAD: { label: "登记上传", eyebrow: "已上传", group: "ingest" },
  RAW_RECEIPT: { label: "云端接收", eyebrow: "已接收", group: "ingest" },
  AUTOMATIC_VALIDATION: { label: "自动校验", eyebrow: "质检通过", group: "quality" },
  STANDARDIZATION: { label: "标准化入库", eyebrow: "已入库", group: "quality" },
  ANNOTATION: { label: "数据标注", eyebrow: "已提交", group: "backlog" },
  REVIEW: { label: "人工审核", eyebrow: "审核通过", group: "backlog" },
  PUBLICATION: { label: "发布", eyebrow: "已发布", group: "quality" },
};

const lifecycleLabels = {
  ACTIVE: "ACTIVE / 进行中",
  CLOSED: "CLOSED / 已关闭",
  CANCELLED: "CANCELLED / 已取消",
} as const;

const attainmentLabels = {
  NOT_CONFIGURED: "未配置目标",
  IN_PROGRESS: "目标进行中",
  ATTAINED: "已达标",
  EXCEEDED: "已超额达标",
  UNKNOWN: "目标进度未知",
} as const;

const countFormatter = new Intl.NumberFormat("zh-CN");

const issueLabels: Record<DashboardDataIssue["category"], string> = {
  QUALITY: "质检问题",
  DUPLICATE: "重复数据",
  TECHNICAL: "处理失败",
  PROCESSING_CONFLICT: "处理冲突",
  RESUME_REQUIRED: "待继续处理",
};

function stageMeta(
  stage: TaskStage,
  awaitingSlice: number,
  currentStage?: TaskStageCode,
): string | null {
  const parts: string[] = [];
  if (currentStage && stage.stage === currentStage) parts.push("当前");
  if (stage.stage === "AUTOMATIC_VALIDATION" && awaitingSlice > 0) {
    parts.push(`待分片 ${countFormatter.format(awaitingSlice)}`);
  }
  if (stage.waiting > 0) {
    const waitingLabel =
      stage.stage === "AUTOMATIC_VALIDATION" ? "待质检" : "等待";
    parts.push(`${waitingLabel} ${countFormatter.format(stage.waiting)}`);
  }
  if (stage.running > 0)
    parts.push(
      `${stage.stage === "ANNOTATION" ? "未提交" : "运行"} ${countFormatter.format(stage.running)}`,
    );
  if (stage.blocked > 0 && stage.stage !== "STANDARDIZATION")
    parts.push(`阻塞 ${countFormatter.format(stage.blocked)}`);

  if (stage.unavailable > 0)
    parts.push(`不可用 ${countFormatter.format(stage.unavailable)}`);
  return parts.length > 0 ? parts.join(" · ") : null;
}

export function AssetCapacityBoard({
  taskStatus,
  onTaskChange,
  scope,
  hideTaskSelector = false,
}: Readonly<{
  scope?: DashboardScope;
  taskStatus: DashboardTaskStatus;
  onTaskChange: (taskId: string | null) => void;
  hideTaskSelector?: boolean;
}>) {
  const selected = taskStatus.selected;
  const pipeline = taskStatus.pipeline;
  const stagesByCode = new Map(
    pipeline.stages.map((stage) => [stage.stage, stage]),
  );
  const [issueFilter, setIssueFilter] = useState<{
    stage: TaskStageCode;
    category: DashboardDataIssue["category"];
  } | null>(null);
  const issues = pipeline.issues ?? [];
  const totalCancelled = pipeline.stages.reduce((max, s) => Math.max(max, s.cancelled ?? 0), 0);
  const uploadQuery = new URLSearchParams({ unfinished: "1" });
  if (taskStatus.selectedTaskId)
    uploadQuery.set("taskId", taskStatus.selectedTaskId);
  const unfinishedUploadsPath = `${dataUploadRoutes.records}?${uploadQuery}`;

  return (
    <section
      className={styles.panel}
      aria-labelledby="signal-pipeline-title"
      data-section-status={taskStatus.section.status}
    >
      <header className={styles.header}>
        <div className={styles.heading}>
          <div className={styles.titleLine}>
            <h2 id="signal-pipeline-title">数据生产链路</h2>
            <StatusTag
              status={taskStatus.section.status}
              label={sectionLabel(taskStatus.section.status)}
              known
              tone={sectionTone(taskStatus.section.status)}
            />
          </div>
          <p>等待只包含已进入该阶段的数据。</p>
        </div>

        <div className={styles.taskContext}>
          <span className={styles.unitHint}>单位：数据包</span>
          {totalCancelled > 0 || (pipeline.qc.discarded ?? 0) > 0 ? (
            <div className={styles.headerPills}>
              {totalCancelled > 0 ? (
                <span className={styles.headerPill}>已取消 {countFormatter.format(totalCancelled)}</span>
              ) : null}
              {(pipeline.qc.discarded ?? 0) > 0 ? (
                <span className={styles.headerPill} title="已移除的数据包，不再计入后续待办">
                  已移除 {countFormatter.format(pipeline.qc.discarded!)}
                </span>
              ) : null}
            </div>
          ) : null}
          {!hideTaskSelector && taskStatus.tasks.length > 0 ? (
            <label className={styles.taskSelector}>
              <span>任务范围</span>
              <Select
                aria-label="筛选采集任务"
                value={taskStatus.selectedTaskId ?? ALL_TASKS_VALUE}
                options={[
                  {
                    value: ALL_TASKS_VALUE,
                    label: `全部任务（${countFormatter.format(taskStatus.tasks.length)}）`,
                  },
                  ...taskStatus.tasks.map((task) => ({
                    value: task.taskId,
                    label: `${task.taskCode} · ${task.name}`,
                  })),
                ]}
                onChange={(value) =>
                  onTaskChange(value === ALL_TASKS_VALUE ? null : value)
                }
              />
            </label>
          ) : null}
          {selected ? (
            <div className={styles.taskMeta}>
              <div className={styles.taskCopy}>
                <span>当前任务 · {selected.task.taskCode}</span>
                <strong title={selected.task.name}>{selected.task.name}</strong>
              </div>
              <div className={styles.statusLine}>
                <StatusTag
                  status={selected.task.lifecycle}
                  label={lifecycleLabels[selected.task.lifecycle]}
                  known
                  tone={
                    selected.task.lifecycle === "ACTIVE" ? "info" : "neutral"
                  }
                />
                <StatusTag
                  status={selected.attainment}
                  label={attainmentLabels[selected.attainment]}
                  known={selected.attainment !== "UNKNOWN"}
                  tone={
                    selected.attainment === "ATTAINED" ||
                    selected.attainment === "EXCEEDED"
                      ? "success"
                      : "neutral"
                  }
                />
              </div>
            </div>
          ) : taskStatus.tasks.length > 0 ? (
            <div className={styles.taskMeta} aria-label="全部任务汇总">
              <div className={styles.taskCopy}>
                <span>当前范围 · 全部任务</span>
                <strong>
                  {countFormatter.format(pipeline.taskCount)} 个任务 ·{" "}
                  {countFormatter.format(pipeline.packageCount)} 个数据包
                </strong>
              </div>
            </div>
          ) : null}
        </div>
      </header>

      <div className={styles.railScroll}>
      <ol className={styles.rail} aria-label="采集到发布的固定八阶段">
        {(() => {
          const captureCount = stagesByCode.get("TASK_EXECUTION")?.succeeded ?? 0;
          const denominator = captureCount > 0
            ? captureCount
            : Math.max(0, ...stageOrder.map((code) => stagesByCode.get(code)?.succeeded ?? 0));
          return stageOrder.map((stageCode, index) => {
          const stage = stagesByCode.get(stageCode);
          const { label, eyebrow, group } = stagePresentation[stageCode];
          const count = stage?.succeeded ?? 0;
          const activePending = (stage?.waiting ?? 0) + (stage?.running ?? 0);
          const ratioPct = denominator > 0 ? Math.min(100, Math.max(0, (count / denominator) * 100)) : 0;
          const conversionText =
            denominator > 0
              ? `${ratioPct >= 10 || ratioPct === 0 ? ratioPct.toFixed(ratioPct % 1 === 0 ? 0 : 1) : ratioPct.toFixed(1)}%`
              : "—";
          const semanticTone =
            count === 0 && activePending === 0 && (stage?.blocked ?? 0) === 0 && (stage?.failed ?? 0) === 0
              ? "empty"
              : group === "backlog"
                ? activePending > 0
                  ? "backlog"
                  : "quality"
                : group;
          const meta = stage
            ? stageMeta(
                stage,
                pipeline.qc.awaitingSlice,
                selected?.currentStage,
              )
            : null;
          const tone = !stage
            ? undefined
            : stage.blocked + stage.failed + stage.unavailable > 0
              ? "danger"
              : stage.stage === "AUTOMATIC_VALIDATION" &&
                  pipeline.qc.risk + pipeline.qc.rejected > 0
                ? "quality"
                : undefined;
          return (
            <li
              key={stageCode}
              className={styles.stage}
              data-stage={stageCode}
              data-semantic={semanticTone}
              data-current={
                selected?.currentStage === stageCode ? "true" : undefined
              }
            >
              {index < stageOrder.length - 1 ? (
                <ChevronRight
                  size={13}
                  aria-hidden="true"
                  className={styles.stageChevron}
                />
              ) : null}
              <Link className={styles.stageNav} to={stageTargetRoutes[stageCode]}>
                <div className={styles.stageHeadRow}>
                  <span className={styles.stageLabel}>{label}</span>
                  <span className={styles.stageRatio} title="占初始采集转化率">
                    {conversionText}
                  </span>
                </div>
                <div className={styles.stageCountValue}>
                  {countFormatter.format(count)}
                </div>
                <div className={styles.stageBarTrack} aria-hidden="true">
                  <div
                    className={styles.stageBarFill}
                    style={{ width: count > 0 ? `${Math.max(ratioPct, 4)}%` : "0%" }}
                  />
                </div>
                <div className={styles.stageStatusRow}>
                  <strong className={styles.stageEyebrow}>{eyebrow}</strong>
                </div>
              </Link>
              {stageCode === "PACKAGE_UPLOAD" &&
              stage &&
              stage.waiting + stage.running + stage.blocked + stage.failed >
                0 ? (
                <Link
                  className={`${styles.stageMeta} ${styles.stageLink}`}
                  data-tone={tone}
                  to={unfinishedUploadsPath}
                  aria-label="处理未完成上传"
                  title="查看并处理当前任务范围的未完成上传"
                >
                  {meta || "处理未完成上传"}
                  <ChevronRight size={12} aria-hidden="true" />
                </Link>
              ) : (
                <span
                  className={styles.stageMeta}
                  data-tone={tone}
                  aria-hidden={meta ? undefined : true}
                >
                  {meta}
                </span>
              )}
              <div className={styles.stageBadges}>
                {(
                  [
                    {
                      category: "QUALITY",
                      label: "质检问题",
                      count:
                        stageCode === "AUTOMATIC_VALIDATION"
                          ? pipeline.qc.risk + pipeline.qc.rejected
                          : 0,
                    },
                    {
                      category: "PROCESSING_CONFLICT",
                      label: "处理冲突",
                      count:
                        stageCode === "STANDARDIZATION"
                          ? (pipeline.qc.reprocessingConflicts ?? 0)
                          : 0,
                    },
                    {
                      category: "RESUME_REQUIRED",
                      label: "待继续处理",
                      count: issues.filter(
                        (issue) =>
                          issue.stage === stageCode &&
                          issue.category === "RESUME_REQUIRED",
                      ).length,
                    },
                    {
                      category: "TECHNICAL",
                      label: "处理失败",
                      count: stage?.failed ?? 0,
                    },
                  ] as const
                ).map(({ category, label: issueLabel, count }) =>
                  count > 0 ? (
                    <button
                      type="button"
                      key={category}
                      className={`${styles.stageBadge} ${styles.issueButton}`}
                      data-tone={
                        category === "TECHNICAL" ? "danger" : "quality"
                      }
                      aria-label={`${issueLabel} ${countFormatter.format(count)}`}
                      title={`查看${issueLabel}的 ${countFormatter.format(count)} 个数据包`}
                      onClick={() =>
                        setIssueFilter({ stage: stageCode, category })
                      }
                    >
                      <CircleAlert size={12} aria-hidden="true" />
                      <span className={styles.badgeLabel}>{issueLabel}</span>
                      <span className={styles.badgeCount}>
                        {countFormatter.format(count)}
                      </span>
                      <ChevronRight size={11} aria-hidden="true" />
                    </button>
                  ) : null,
                )}
              </div>
            </li>
          );
        });
        })()}
      </ol>
      </div>

      {issueFilter ? (
        <Suspense fallback={<span role="status">正在加载问题数据…</span>}>
          <TaskIssueDrawer
            key={JSON.stringify([scope?.organizationId, scope?.projectId, scope?.regionCode, taskStatus.selectedTaskId, issueFilter.stage, issueFilter.category])}
            scope={scope}
            issues={issues.filter(
              (issue) =>
                issue.stage === issueFilter.stage &&
                issue.category === issueFilter.category,
            )}
            tasks={taskStatus.tasks}
            title={`${stagePresentation[issueFilter.stage].label} · ${issueLabels[issueFilter.category]}`}
            onClose={() => setIssueFilter(null)}
          />
        </Suspense>
      ) : null}

      {taskStatus.tasks.length === 0 ? (
        <div className={styles.chooseNotice} role="status">
          <strong>当前范围没有采集任务</strong>
          <span>创建并关联任务后，数据生产链路将自动显示全部任务的真实流转。</span>
        </div>
      ) : null}

      <DashboardSectionNotice
        section={taskStatus.section}
        label="数据生产链路"
        compact
      />
    </section>
  );
}
