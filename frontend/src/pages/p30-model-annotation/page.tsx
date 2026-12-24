import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Button,
  Progress,
  Form,
  Input,
  Modal,
  Select,
  Space,
  Tag,
} from "antd";
import { useEffect, useRef, useState } from "react";
import { BookOpenText, ListChecks, Play, RefreshCw, RotateCcw, X } from "lucide-react";
import { useTagSchemes } from "../../features/capture-schemes/model/api";
import {
  EpisodePicker,
  type BatchFilter,
  type Episode,
} from "./EpisodePicker";
import styles from "./styles.module.css";
import { Link } from "react-router-dom";
import { annotationRoutes } from "../../features/annotation/routing";
import type {
  RuntimeAnnotationTask,
} from "../../features/annotation/runtime/contracts";
import {
  annotationTaskListKey,
  preloadHomeModel,
} from "../../features/annotation/runtime/task-preload";
import {
  modelRequest,
  useModelScope,
  type BatchJobItem,
  type BatchJobStatus,
  type Guide,
  type InferenceMethod,
  type ModelScope,
} from "../../features/model-annotation/api";

import { useScopeQueryRevision } from "../../shared/api/use-scoped-query";
import { useCapabilities } from "../../shared/auth/use-capabilities";
import { useShellStore } from "../../shared/scope/shell-store";
import { StandardPageScaffold } from "../../shared/ui";

const METHOD_LABELS: Record<string, string> = {
  sampled_frames: "RGB 抽帧标注",
  codex_rgb_video: "Codex 整段 RGB 视频标注",
};

const STATUS_PRIORITY: Record<BatchJobItem["status"], number> = {
  failed: 0,
  running: 1,
  queued: 2,
  cancelled: 3,
  done: 4,
};

const batchTimeFormatter = new Intl.DateTimeFormat("zh-CN", {
  hour: "2-digit",
  minute: "2-digit",
  hour12: false,
});

function formatBatchLabel(job: BatchJobStatus): string {
  const clock = batchTimeFormatter.format(new Date(job.created_at * 1000));
  if (job.status === "running") {
    return `运行中 ${job.succeeded + job.failed}/${job.total} · ${clock}`;
  }
  if (job.status === "cancelled") {
    return `已取消 ${job.succeeded}/${job.total} · ${clock}`;
  }
  if (job.failed > 0) {
    return `失败 ${job.failed} · ${clock}`;
  }
  return `已完成 ${job.succeeded}/${job.total} · ${clock}`;
}

const newGuide: Guide = {
  name: "",
  revision: 0,
  instructions: "",
  prompt:
    "根据画面和标注规范，从本任务的候选标签中选择动作，标出每个动作的起止帧。无法判断的片段留空。",
};

const pageHeader = {
  title: "模型标注",
  breadcrumbs: [
    { key: "production", label: "数据生产" },
    { key: "model", label: "模型标注" },
  ],
};

export function Component() {
  const scope = useModelScope();
  const session = useScopeQueryRevision();
  return scope ? (
    <Workspace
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

function Workspace({ scope, session }: { scope: ModelScope; session: string }) {
  const client = useQueryClient();
  const rights = useCapabilities();
  const actor = useShellStore((s) => s.principal?.actorId);
  const listKey = annotationTaskListKey(scope, session);
  const episodesKey = ["model-annotation-episodes", session, scope];
  const list = useQuery({
    queryKey: episodesKey,
    queryFn: ({ signal }) =>
      modelRequest<Episode[]>(scope, "/episodes", { method: "GET", signal }),
  });
  const tagSchemes = useTagSchemes(scope.organizationId);
  const [tagSchemeName, setTagSchemeName] = useState<string | undefined>();
  const selectedScheme = tagSchemes.data?.find((s) => s.name === tagSchemeName);
  const guideKey = ["model-annotation-guides", session, scope];
  const guides = useQuery({
    queryKey: guideKey,
    queryFn: ({ signal }) =>
      modelRequest<Guide[]>(scope, "/guides", { method: "GET", signal }),
  });
  const jobsKey = ["model-annotation-jobs", session, scope];
  const jobs = useQuery({
    queryKey: jobsKey,
    queryFn: ({ signal }) =>
      modelRequest<BatchJobStatus[]>(scope, "/jobs", { method: "GET", signal }),
    retry: 3,
    refetchInterval: (query) =>
      query.state.data?.some((j) => j.status === "running")
        ? 2500
        : query.state.status === "error"
          ? 5000
          : false,
  });
  const allJobs = jobs.data ?? [];
  const runningJobs = allJobs.filter((j) => j.status === "running");
  const [selectedJobId, setSelectedJobId] = useState<string | undefined>();
  const latestJob =
    (selectedJobId
      ? allJobs.find((j) => j.job_id === selectedJobId)
      : undefined) ??
    runningJobs[0] ??
    allJobs[0];
  const isJobRunning = latestJob?.status === "running";
  const [batchFilter, setBatchFilter] = useState<BatchFilter | null>(null);
  const [resultFilter, setResultFilter] = useState<
    "all" | "failed" | "active" | "done"
  >("all");
  const pickerRef = useRef<HTMLElement | null>(null);
  const prevJobIdRef = useRef<string | undefined>(undefined);
  useEffect(() => {
    if (latestJob?.job_id !== prevJobIdRef.current) {
      prevJobIdRef.current = latestJob?.job_id;
      setBatchFilter(null);
      setResultFilter("all");
    }
  }, [latestJob?.job_id]);
  const prevDoneRef = useRef(0);
  const prevRefreshJobIdRef = useRef<string | undefined>(undefined);
  const prevStatusRef = useRef<BatchJobStatus["status"] | undefined>(undefined);
  useEffect(() => {
    if (latestJob?.job_id !== prevRefreshJobIdRef.current) {
      prevRefreshJobIdRef.current = latestJob?.job_id;
      prevDoneRef.current = 0;
      prevStatusRef.current = undefined;
    }
    const completedCount =
      (latestJob?.succeeded ?? 0) +
      (latestJob?.failed ?? 0) +
      (latestJob?.cancelled ?? 0);
    const finishedNow =
      prevStatusRef.current === "running" &&
      latestJob?.status !== undefined &&
      latestJob.status !== "running";
    if (completedCount > prevDoneRef.current || finishedNow) {
      void client.invalidateQueries({ queryKey: episodesKey });
      void client.invalidateQueries({ queryKey: listKey });
    }
    prevDoneRef.current = completedCount;
    prevStatusRef.current = latestJob?.status;
  }, [
    latestJob?.succeeded,
    latestJob?.failed,
    latestJob?.cancelled,
    latestJob?.status,
    latestJob?.job_id,
  ]);
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [method, setMethod] = useState<InferenceMethod>("sampled_frames");
  const [guideNames, setGuideNames] = useState<Partial<Record<InferenceMethod, string>>>({});
  const guideName = guideNames[method];
  const builtinGuide = method === "codex_rgb_video" && guideName === undefined;
  const setGuideName = (name: string | undefined) =>
    setGuideNames((current) => ({ ...current, [method]: name }));
  const [edit, setEdit] = useState<Guide | null>(null);
  useEffect(() => {
    const ac = new AbortController();
    void preloadHomeModel(client, scope, session, ac.signal).catch(() => undefined);
    return () => ac.abort();
  }, [client, scope, session]);
  function blocked(
    task: Pick<
      RuntimeAnnotationTask,
      "allowed_tags" | "status" | "assignee_id"
    >,
  ) {
    if (!["DRAFT", "NEEDS_REVISION"].includes(task.status))
      return "已不在待标注队列";
    if (!rights.has("annotation_task.assign")) {
      if (task.assignee_id && task.assignee_id !== actor)
        return "其他标注员已领取";
      if (
        !task.assignee_id &&
        (task.status !== "DRAFT" || !rights.has("annotation_task.claim"))
      )
        return "暂无领取权限";
    }
  }
  const items = list.data ?? [];
  const selectedKeys = new Set(selectedIds);
  const selected = items.filter(
    (item) => selectedKeys.has(item.task_id) && !blocked(item),
  );
  const missingTags = selectedScheme
    ? []
    : selected.filter((item) => !item.allowed_tags.length);
  const tags = selectedScheme
    ? [...selectedScheme.tags]
    : [...new Set(selected.flatMap((item) => item.allowed_tags))];
  const guide = guides.data?.find((g) => g.name === guideName);
  const schemeHasPrompt = Boolean(selectedScheme?.instructions || selectedScheme?.prompt);
  const effectiveGuide =
    guide ??
    (schemeHasPrompt && selectedScheme
      ? {
          name: selectedScheme.name,
          revision: 1,
          instructions: selectedScheme.instructions,
          prompt: selectedScheme.prompt,
        }
      : undefined);
  const hasGuide = Boolean(effectiveGuide) || builtinGuide;
  const saveGuide = useMutation({
    mutationFn: (draft: Guide) =>
      modelRequest<Guide>(scope, "/guides", { method: "PUT", body: draft }),
    onSuccess: (saved) => {
      client.setQueryData<Guide[]>(guideKey, (current) => [
        ...(current ?? []).filter((g) => g.name !== saved.name),
        saved,
      ]);
      setGuideName(saved.name);
      setEdit(null);
    },
  });
  const [submitError, setSubmitError] = useState<string>();
  const run = useMutation({
    mutationFn: async () => {
      setSubmitError(undefined);
      if (!hasGuide || !selected.length || missingTags.length) return;
      return await modelRequest<BatchJobStatus>(scope, "/jobs", {
        method: "POST",
        body: {
          task_ids: selected.map((item) => item.task_id),
          method,
          ...(guide && { guide: guide.name, guide_revision: guide.revision }),
          ...(selectedScheme && { tag_scheme: selectedScheme.name }),
        },
      });
    },
    onSuccess: (created) => {
      if (!created) return;
      prevDoneRef.current = 0;
      setSelectedIds([]);
      setSelectedJobId(created.job_id);
      client.setQueryData<BatchJobStatus[]>(jobsKey, (old) => [
        created,
        ...(old ?? []).filter((j) => j.job_id !== created.job_id),
      ]);
      void jobs.refetch();
    },
    onError: (err) => {
      setSubmitError(err instanceof Error ? err.message : "提交后台任务失败");
    },
  });
  const cancelJob = useMutation({
    mutationFn: (jobId: string) =>
      modelRequest<BatchJobStatus>(scope, "/jobs/" + encodeURIComponent(jobId) + "/cancel", {
        method: "POST",
      }),
    onSuccess: () => void jobs.refetch(),
  });
  const retryJob = useMutation({
    mutationFn: async (input: {
      jobId: string;
      taskIds?: string[];
      includeCancelled?: boolean;
    }) => {
      setSubmitError(undefined);
      return await modelRequest<BatchJobStatus>(
        scope,
        "/jobs/" + encodeURIComponent(input.jobId) + "/retry",
        {
          method: "POST",
          body: {
            ...(input.taskIds?.length ? { task_ids: input.taskIds } : {}),
            ...(input.includeCancelled ? { include_cancelled: true } : {}),
          },
        },
      );
    },
    onSuccess: (updated) => {
      client.setQueryData<BatchJobStatus[]>(jobsKey, (old) => [
        updated,
        ...(old ?? []).filter((j) => j.job_id !== updated.job_id),
      ]);
      void jobs.refetch();
    },
    onError: (err) => {
      setSubmitError(err instanceof Error ? err.message : "重试预标注任务失败");
    },
  });
  const retryingTaskIds = new Set<string>(
    retryJob.isPending && retryJob.variables?.taskIds
      ? retryJob.variables.taskIds
      : [],
  );
  const labelByTask = new Map(items.map((item) => [item.task_id, item.label]));
  const batchItemsByTask = new Map<string, BatchJobItem>();
  for (const job of runningJobs) {
    for (const it of job.items) {
      if (it.status === "running" || it.status === "queued") {
        batchItemsByTask.set(it.task_id, it);
      }
    }
  }
  for (const it of latestJob?.items ?? []) {
    batchItemsByTask.set(it.task_id, it);
  }
  const failedItems = (latestJob?.items ?? []).filter(
    (it) => it.status === "failed",
  );
  const cancelledItems = (latestJob?.items ?? []).filter(
    (it) => it.status === "cancelled",
  );
  const activeCount = latestJob
    ? latestJob.running + latestJob.queued + latestJob.cancelled
    : 0;
  function scrollPickerIntoView() {
    pickerRef.current?.scrollIntoView?.({
      behavior: "smooth",
      block: "nearest",
    });
  }
  function focusFailedInTable() {
    if (!failedItems.length) return;
    setBatchFilter({
      kind: "failed",
      label: `最近批次失败的 ${failedItems.length} 条数据`,
      taskIds: failedItems.map((it) => it.task_id),
    });
    scrollPickerIntoView();
  }
  function focusSingleTaskInTable(taskId: string) {
    setBatchFilter({
      kind: "single",
      label: labelByTask.get(taskId) ?? taskId,
      taskIds: [taskId],
    });
    scrollPickerIntoView();
  }
  const sortedJobItems = latestJob
    ? [...latestJob.items].sort(
        (a, b) => STATUS_PRIORITY[a.status] - STATUS_PRIORITY[b.status],
      )
    : [];
  const filteredJobItems = sortedJobItems.filter((row) => {
    if (resultFilter === "failed") return row.status === "failed";
    if (resultFilter === "active")
      return (
        row.status === "running" ||
        row.status === "queued" ||
        row.status === "cancelled"
      );
    if (resultFilter === "done") return row.status === "done";
    return true;
  });
  const displayLimit = resultFilter === "failed" ? filteredJobItems.length : 100;
  const visibleJobItems = filteredJobItems.slice(0, displayLimit);
  function beginEdit(draft: Guide) {
    saveGuide.reset();
    setEdit(draft);
  }
  return (
    <StandardPageScaffold
      header={{
        ...pageHeader,
        actions: (
          <Button
            icon={<RefreshCw aria-hidden="true" size={16} />}
            loading={list.isFetching || guides.isFetching || jobs.isFetching}
            disabled={run.isPending}
            onClick={() => {
              void list.refetch();
              void guides.refetch();
              void jobs.refetch();
            }}
          >
            刷新
          </Button>
        ),
      }}
    >
    <div className={styles.workspace}>
      <div className={styles.main}>
        {list.error && (
          <Alert
            type="error"
            showIcon
            title={list.error.message}
            action={<Button onClick={() => void list.refetch()}>重试</Button>}
          />
        )}
        <EpisodePicker
          sectionRef={pickerRef}
          items={items}
          selected={selected.map((item) => item.task_id)}
          setSelected={setSelectedIds}
          blocked={blocked}
          tagSchemeSelected={Boolean(selectedScheme)}
          busy={run.isPending}
          loading={list.isLoading}
          batchItemsByTask={batchItemsByTask}
          batchFilter={batchFilter}
          failedCount={failedItems.length}
          onFilterFailed={focusFailedInTable}
          onClearBatchFilter={() => setBatchFilter(null)}
          onRetryTask={
            latestJob
              ? (taskId) =>
                  retryJob.mutate({
                    jobId: latestJob.job_id,
                    taskIds: [taskId],
                  })
              : undefined
          }
          retryingTaskIds={retryingTaskIds}
        />
      </div>
      <aside className={styles.sidebar} aria-label="预标注设置">
        {jobs.isError && !latestJob && (
          <Alert
            type="warning"
            showIcon
            title="后台任务状态暂时获取失败，正在自动重试"
            action={
              <Button size="small" onClick={() => void jobs.refetch()}>
                立即重试
              </Button>
            }
          />
        )}
        {jobs.isError && latestJob && (
          <Alert
            type="warning"
            showIcon
            title="后台任务状态刷新失败，正在自动重试"
            action={
              <Button size="small" onClick={() => void jobs.refetch()}>
                立即重试
              </Button>
            }
          />
        )}
        {latestJob && (
          <section
            className={`${styles.results} ${isJobRunning ? styles.resultsRunning : ""}`}
            aria-label="后台执行进度"
          >
            {allJobs.length > 1 && (
              <div
                role="group"
                aria-label="切换标注批次"
                className={styles.jobSwitcher}
              >
                {allJobs.slice(0, 5).map((job) => (
                  <button
                    key={job.job_id}
                    type="button"
                    className={
                      job.status === "running"
                        ? styles.jobPillRunning
                        : job.failed > 0
                          ? styles.tabDanger
                          : undefined
                    }
                    aria-pressed={job.job_id === latestJob.job_id}
                    onClick={() => setSelectedJobId(job.job_id)}
                  >
                    {formatBatchLabel(job)}
                  </button>
                ))}
              </div>
            )}
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8 }}>
              <h3 aria-live="polite" style={{ margin: 0 }}>
                {isJobRunning
                  ? `后台标注 ${latestJob.succeeded + latestJob.failed} / ${latestJob.total}`
                  : `最近批次 · 成功 ${latestJob.succeeded}，失败 ${latestJob.failed}${latestJob.cancelled ? `，取消 ${latestJob.cancelled}` : ""}`}
              </h3>
              {isJobRunning && (
                <Button
                  size="small"
                  danger
                  loading={cancelJob.isPending}
                  onClick={() => cancelJob.mutate(latestJob.job_id)}
                >
                  停止标注
                </Button>
              )}
            </div>
            <p className={styles.batchMeta}>
              {METHOD_LABELS[latestJob.method] ?? latestJob.method}
              {latestJob.tag_scheme ? ` · 方案「${latestJob.tag_scheme}」` : ""}
              {latestJob.guide_name && latestJob.guide_name !== latestJob.tag_scheme
                ? ` · 规范「${latestJob.guide_name}」`
                : ""}
            </p>
            <Progress
              percent={
                !isJobRunning &&
                latestJob.total > 0 &&
                latestJob.succeeded === latestJob.total
                  ? 100
                  : Math.round(
                      (100 *
                        (latestJob.succeeded +
                          latestJob.failed +
                          latestJob.cancelled)) /
                        Math.max(1, latestJob.total),
                    )
              }
              status={isJobRunning ? "active" : latestJob.failed ? "exception" : "success"}
              showInfo={false}
              style={{ marginTop: 8 }}
            />
            <small style={{ color: "var(--hc-color-text-muted, #64748B)", display: "block", marginBottom: 6 }}>
              {isJobRunning
                ? `进行中 ${latestJob.running} · 排队 ${latestJob.queued}（4 并发，已持久化，刷新页面或服务重启后自动续跑）`
                : `共 ${latestJob.total} 条 · 成功结果已自动写入草稿`}
            </small>
            {(failedItems.length > 0 || (!isJobRunning && cancelledItems.length > 0)) && (
              <div className={styles.batchActions}>
                {failedItems.length > 0 && (
                  <>
                    <Button
                      size="small"
                      type="primary"
                      danger
                      icon={<RotateCcw size={13} aria-hidden="true" />}
                      loading={
                        retryJob.isPending &&
                        !retryJob.variables?.taskIds &&
                        !retryJob.variables?.includeCancelled
                      }
                      onClick={() =>
                        retryJob.mutate({ jobId: latestJob.job_id })
                      }
                    >
                      重试全部失败 ({failedItems.length})
                    </Button>
                    <Button
                      size="small"
                      aria-pressed={batchFilter?.kind === "failed"}
                      onClick={() =>
                        batchFilter?.kind === "failed"
                          ? setBatchFilter(null)
                          : focusFailedInTable()
                      }
                    >
                      {batchFilter?.kind === "failed"
                        ? "取消左侧筛选"
                        : `查看失败数据 (${failedItems.length})`}
                    </Button>
                  </>
                )}
                {!isJobRunning && cancelledItems.length > 0 && (
                  <Button
                    size="small"
                    loading={
                      retryJob.isPending &&
                      Boolean(retryJob.variables?.includeCancelled)
                    }
                    onClick={() =>
                      retryJob.mutate({
                        jobId: latestJob.job_id,
                        includeCancelled: true,
                      })
                    }
                  >
                    {failedItems.length > 0
                      ? `重试全部未完成 (${failedItems.length + cancelledItems.length})`
                      : `重试已取消 (${cancelledItems.length})`}
                  </Button>
                )}
              </div>
            )}
            <div role="group" aria-label="批次结果筛选" className={styles.resultFilters}>
              <button
                type="button"
                aria-pressed={resultFilter === "all"}
                onClick={() => setResultFilter("all")}
              >
                全部 ({latestJob.total})
              </button>
              {latestJob.failed > 0 && (
                <button
                  type="button"
                  className={styles.tabDanger}
                  aria-pressed={resultFilter === "failed"}
                  onClick={() => setResultFilter("failed")}
                >
                  失败 ({latestJob.failed})
                </button>
              )}
              {activeCount > 0 && (
                <button
                  type="button"
                  aria-pressed={resultFilter === "active"}
                  onClick={() => setResultFilter("active")}
                >
                  未完成 ({activeCount})
                </button>
              )}
              {latestJob.succeeded > 0 && (
                <button
                  type="button"
                  aria-pressed={resultFilter === "done"}
                  onClick={() => setResultFilter("done")}
                >
                  成功 ({latestJob.succeeded})
                </button>
              )}
            </div>
            <ul>
              {visibleJobItems.map((row) => (
                <li
                  key={row.task_id}
                  className={
                    row.status === "failed" ? styles.resultItemFailed : undefined
                  }
                >
                  <button
                    type="button"
                    className={styles.resultTitleBtn}
                    title="在左侧列表中定位该 Episode"
                    onClick={() => focusSingleTaskInTable(row.task_id)}
                  >
                    {labelByTask.get(row.task_id) ?? row.task_id}
                    {(row.attempts ?? 1) > 1 ? ` · 第 ${row.attempts} 次` : ""}
                  </button>
                  {row.status === "done" ? (
                    <span>
                      {row.added ? `标注 ${row.added} 段` : "无新分段"}
                      {row.revision != null ? ` · 草稿 r${row.revision}` : ""}
                    </span>
                  ) : row.status === "failed" ? (
                    <span className={styles.error}>{row.error ?? "失败"}</span>
                  ) : row.status === "running" ? (
                    <Tag color="processing" style={{ width: "fit-content" }}>标注中</Tag>
                  ) : row.status === "cancelled" ? (
                    <Tag style={{ width: "fit-content" }}>已取消</Tag>
                  ) : (
                    <Tag style={{ width: "fit-content" }}>排队中</Tag>
                  )}
                  <div className={styles.resultActions}>
                    {(row.status === "failed" || row.status === "cancelled") && (
                      <Button
                        size="small"
                        type="link"
                        className={styles.inlineAction}
                        loading={retryingTaskIds.has(row.task_id)}
                        onClick={() =>
                          retryJob.mutate({
                            jobId: latestJob.job_id,
                            taskIds: [row.task_id],
                          })
                        }
                      >
                        重试
                      </Button>
                    )}
                    <button
                      type="button"
                      className={styles.inlineLinkBtn}
                      onClick={() => focusSingleTaskInTable(row.task_id)}
                    >
                      定位
                    </button>
                    <Link to={annotationRoutes.task.build({ taskId: row.task_id })}>
                      查看
                    </Link>
                  </div>
                </li>
              ))}
            </ul>
            {filteredJobItems.length > displayLimit && (
              <small style={{ color: "var(--hc-color-text-muted, #64748B)" }}>
                仅展示前 {displayLimit} 条明细，可切换筛选或点击左侧列表查看
              </small>
            )}
          </section>
        )}
        <section className={styles.stepCard} aria-labelledby="p30-step1-heading">
          <div className={styles.stepHeader}>
            <span className={styles.stepBadge} aria-hidden="true">1</span>
            <h2 id="p30-step1-heading">
              <BookOpenText size={18} aria-hidden="true" />
              选择预标注规范
            </h2>
          </div>
        <Form layout="vertical" disabled={run.isPending}>
          <Form.Item label="标注方式" htmlFor="model-method">
            <Select<InferenceMethod>
              id="model-method"
              value={method}
              onChange={setMethod}
              options={[
                { value: "sampled_frames", label: "RGB 抽帧标注" },
                { value: "codex_rgb_video", label: "Codex 整段 RGB 视频标注" },
              ]}
            />
          </Form.Item>
          <Form.Item label="标注标签方案（独立于采集方案）" htmlFor="model-tag-scheme">
            <Select
              id="model-tag-scheme"
              allowClear
              showSearch
              optionFilterProp="label"
              value={tagSchemeName}
              loading={tagSchemes.isLoading}
              placeholder="直接选择标注方案（不依赖采集方案）"
              options={(tagSchemes.data ?? []).map((s) => ({
                value: s.name,
                label: `${s.name}（${s.tags.length} 个标签）`,
              }))}
              onChange={(value) => setTagSchemeName(value)}
              notFoundContent={
                <span>
                  暂无方案，前往<Link to="/settings/annotation-tags">标签库</Link>创建
                </span>
              }
            />
          </Form.Item>
          <Form.Item label="项目标注规范" htmlFor="model-guide">
            <Select<string | 0>
              id="model-guide"
              showSearch
              optionFilterProp="label"
              allowClear
              value={guideName ?? (schemeHasPrompt ? undefined : builtinGuide ? 0 : undefined)}
              loading={guides.isLoading}
              placeholder={schemeHasPrompt ? "已使用标注方案内置提示词（可覆盖）" : "选择已保存的规范"}
              options={[
                ...(method === "codex_rgb_video" && !schemeHasPrompt
                  ? [{ value: 0 as const, label: "内置 · 英文动作标注" }]
                  : []),
                ...(guides.data ?? []).map((g) => ({ value: g.name, label: g.name })),
              ]}
              onChange={(value) => setGuideName(value === 0 ? undefined : value)}
            />
          </Form.Item>
          {effectiveGuide && (
            <div className={styles.guide}>
              <h3>{guide ? "规范内容" : `规范内容（来自方案「${effectiveGuide.name}」）`}</h3>
              <p>{effectiveGuide.instructions}</p>
              <h3>标注提示词</h3>
              <p>{effectiveGuide.prompt}</p>
            </div>
          )}
          <Space wrap>
            <Button onClick={() => beginEdit(newGuide)}>新建标注规范</Button>
            {guide && (
              <Button type="link" onClick={() => beginEdit(guide)}>
                编辑规范
              </Button>
            )}
          </Space>
        </Form>
        {guides.error && <Alert type="error" title={guides.error.message} />}
        </section>
        <section className={`${styles.summary} ${styles.stepCard}`} aria-labelledby="p30-step2-heading">
          <div className={styles.stepHeaderRow}>
            <div className={styles.stepHeader}>
              <span className={styles.stepBadge} aria-hidden="true">2</span>
              <h2 id="p30-step2-heading">
                <ListChecks size={18} aria-hidden="true" />
                确认待处理数量并开始执行
              </h2>
            </div>
            {!!selected.length && (
              <Button
                type="link"
                size="small"
                disabled={run.isPending}
                onClick={() => setSelectedIds([])}
              >
                清空选择
              </Button>
            )}
          </div>
          <div className={styles.quantity}>
            <span>已选 Episode</span>
            <strong>{selected.length}</strong>
          </div>
          {!!selected.length && (
            <details className={styles.selection}>
              <summary>查看所选 Episode</summary>
              <ul>
                {selected.map((item) => (
                  <li key={item.task_id}>
                    <span>{item.label}</span>
                    <Button
                      size="small"
                      type="text"
                      aria-label={`移除 ${item.label}`}
                      disabled={run.isPending}
                      icon={<X size={14} />}
                      onClick={() =>
                        setSelectedIds((ids) =>
                          ids.filter((id) => id !== item.task_id),
                        )
                      }
                    />
                  </li>
                ))}
              </ul>
            </details>
          )}
          {!!tags.length && (
            <div className={styles.tagBlock}>
              <h3>所选任务的可用标签</h3>
              {tags.map((name) => (
                <Tag key={name}>{name}</Tag>
              ))}
            </div>
          )}
          {!!missingTags.length && (
            <Alert
              type="warning"
              showIcon
              title={`所选 Episode 中有 ${missingTags.length} 项缺少可用标签`}
              description={
                <>
                  可在对应<Link to="/settings/capture-schemes">采集方案</Link>或
                  <Link to="/settings/annotation-tags">标签库</Link>中配置可用标签，或移除这些项后继续。
                </>
              }
              action={
                <Button
                  size="small"
                  disabled={run.isPending}
                  onClick={() =>
                    setSelectedIds(
                      selected
                        .filter((item) => item.allowed_tags.length)
                        .map((item) => item.task_id),
                    )
                  }
                >
                  移除这些项
                </Button>
              }
            />
          )}
          {!run.isPending && (!selected.length || !hasGuide) && (
            <p className={styles.hint}>
              {!selected.length
                ? "请勾选要预标注的 Episode"
                : "请选择项目标注规范"}
            </p>
          )}
          <Button
            block
            type="primary"
            size="large"
            className={styles.runCta}
            icon={<Play size={16} />}
            loading={run.isPending}
            disabled={
              !selected.length || !!missingTags.length || !hasGuide || list.isError
            }
            onClick={() => run.mutate()}
          >
            开始模型预标注
          </Button>
        </section>
        {submitError && (
          <Alert type="error" showIcon title={submitError} style={{ marginTop: 12 }} />
        )}
        {!latestJob && !jobs.isError && !jobs.isLoading && (
          <section className={styles.resultsEmpty} aria-label="后台执行进度">
            后台标注任务 · 当前暂无进行中或近期批次（提交后任务会持久化运行，关闭页面或服务重启后仍可查看并自动续跑）
          </section>
        )}
            </aside>
      <Modal
        title={edit?.revision ? "编辑标注规范" : "新建标注规范"}
        open={!!edit}
        okText="保存到项目"
        cancelText="取消"
        confirmLoading={saveGuide.isPending}
        onCancel={() => {
          if (!saveGuide.isPending) setEdit(null);
        }}
        okButtonProps={{
          disabled:
            !edit?.name.trim() ||
            !edit.instructions.trim() ||
            !edit.prompt.trim(),
        }}
        onOk={() => edit && saveGuide.mutate(edit)}
      >
        {edit && (
          <Form layout="vertical" disabled={saveGuide.isPending}>
            <Form.Item label="规范名称" htmlFor="guide-name">
              <Input
                id="guide-name"
                maxLength={128}
                value={edit.name}
                disabled={edit.revision > 0}
                onChange={(e) => setEdit({ ...edit, name: e.target.value })}
              />
            </Form.Item>
            <Form.Item label="标注规范" htmlFor="guide-rules">
              <Input.TextArea
                id="guide-rules"
                rows={4}
                maxLength={12000}
                value={edit.instructions}
                placeholder="说明标签含义、动作边界和判断标准"
                onChange={(e) =>
                  setEdit({ ...edit, instructions: e.target.value })
                }
              />
            </Form.Item>
            <Form.Item label="标注提示词" htmlFor="guide-prompt">
              <Input.TextArea
                id="guide-prompt"
                rows={5}
                maxLength={12000}
                value={edit.prompt}
                onChange={(e) => setEdit({ ...edit, prompt: e.target.value })}
              />
            </Form.Item>
            {saveGuide.error && (
              <Alert type="error" title={saveGuide.error.message} />
            )}
          </Form>
        )}
      </Modal>
    </div>
    </StandardPageScaffold>
  );
}
