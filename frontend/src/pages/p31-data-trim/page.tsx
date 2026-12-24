import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Button,
  Checkbox,
  Collapse,
  Empty,
  Form,
  InputNumber,
  Progress,
  Space,
  Table,
  Tag,
  Tooltip,
} from "antd";
import { Eye, ListChecks, RefreshCw, Scissors, SlidersHorizontal, Square } from "lucide-react";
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
  applyFrameTrim,
  listModelQcEpisodes,
  previewFrameTrim,
  useQualityScope,
  type FrameTrimBatchResponse,
  type FrameTrimEpisodeItem,
  type ModelQcScope,
  type QcEpisodeCandidate,
} from "../../features/quality/model-qc-api";
import { useScopeQueryRevision } from "../../shared/api/use-scoped-query";
import { useCapabilities } from "../../shared/auth/use-capabilities";
import { StandardPageScaffold } from "../../shared/ui";

const CHUNK_SIZE = 40;

type PrimaryTab = "all" | "untrimmed" | "trimmed" | "details";
type ResultFilter = "all" | "affected" | "noop" | "issue";

const pageHeader = {
  title: "数据裁剪",
  breadcrumbs: [
    { key: "production", label: "数据生产" },
    { key: "data-trim", label: "数据裁剪" },
  ],
};

interface TrimRunState {
  mode: "preview" | "apply";
  running: boolean;
  cancelled: boolean;
  processed: number;
  total: number;
  affected: number;
  approved: number;
  skipped: number;
  failed: number;
  framesBefore: number;
  framesAfter: number;
  headTrimmed: number;
  tailTrimmed: number;
  error: string | null;
  items: FrameTrimEpisodeItem[];
}

const TRIM_OUTCOME_LABEL: Record<
  FrameTrimEpisodeItem["status"],
  { text: string; color?: string }
> = {
  WILL_TRIM: { text: "待应用裁剪", color: "blue" },
  TRIMMED: { text: "已应用裁剪", color: "green" },
  NO_TRIM_NEEDED: { text: "无需裁剪" },
  ALREADY_MATCHED: { text: "已是目标区间" },
  NO_MOTION: { text: "未检测到明显运动", color: "gold" },
  TOO_SHORT: { text: "帧数过短" },
  SKIPPED_SUBMITTED: { text: "跳过（处理中）", color: "gold" },
  SKIPPED_APPROVED: { text: "跳过（已有生效裁剪）", color: "gold" },
  FAILED: { text: "裁剪失败", color: "error" },
};

function isAffectedStatus(status: FrameTrimEpisodeItem["status"]): boolean {
  return status === "WILL_TRIM" || status === "TRIMMED";
}

function isNoopStatus(status: FrameTrimEpisodeItem["status"]): boolean {
  return status === "NO_TRIM_NEEDED" || status === "ALREADY_MATCHED";
}

function isIssueStatus(status: FrameTrimEpisodeItem["status"]): boolean {
  return (
    status === "FAILED" ||
    status === "SKIPPED_SUBMITTED" ||
    status === "SKIPPED_APPROVED" ||
    status === "NO_MOTION" ||
    status === "TOO_SHORT"
  );
}

export function Component() {
  const scope = useQualityScope();
  const session = useScopeQueryRevision();
  return scope ? (
    <DataTrimWorkspace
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

function DataTrimWorkspace({
  scope,
  session,
}: Readonly<{ scope: ModelQcScope; session: string }>) {
  const client = useQueryClient();
  const rights = useCapabilities();
  const canSave = rights.has("annotation.save");
  const canAutoApprove =
    rights.has("annotation.submit") && rights.has("annotation.review");

  const episodesKey = ["qc-episodes", session, scope];
  const episodesQuery = useQuery({
    queryKey: episodesKey,
    queryFn: ({ signal }) => listModelQcEpisodes(scope, signal),
  });
  const episodes = episodesQuery.data ?? [];

  const [activeTab, setActiveTab] = useState<PrimaryTab>("all");
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [focusFilter, setFocusFilter] = useState<EpisodeFocusFilter | null>(null);
  const [resultFilter, setResultFilter] = useState<ResultFilter>("all");
  const [thresholdRad, setThresholdRad] = useState(0.02);
  const [velocityThreshold, setVelocityThreshold] = useState(0.08);
  const [headBuffer, setHeadBuffer] = useState(5);
  const [tailBuffer, setTailBuffer] = useState(10);
  const [trackingMaxErr, setTrackingMaxErr] = useState(0.25);
  const [midStallSec, setMidStallSec] = useState(3.0);
  const [reopenApproved, setReopenApproved] = useState(true);
  const [autoApprove, setAutoApprove] = useState(false);
  const [runState, setRunState] = useState<TrimRunState | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const pickerRef = useRef<HTMLElement | null>(null);

  const selectedEpisodes = useMemo(() => {
    const idSet = new Set(selectedIds);
    return episodes.filter((item) => idSet.has(item.data_version_id));
  }, [episodes, selectedIds]);

  const selectedDatasetIds = useMemo(
    () => Array.from(new Set(selectedEpisodes.map((item) => item.dataset_id))),
    [selectedEpisodes],
  );

  const episodeByVersion = useMemo(
    () => new Map(episodes.map((item) => [item.data_version_id, item])),
    [episodes],
  );

  const resultByVersion = useMemo(() => {
    const map = new Map<string, FrameTrimEpisodeItem>();
    for (const item of runState?.items ?? []) {
      map.set(item.data_version_id, item);
    }
    return map;
  }, [runState]);

  const counts = useMemo(() => {
    let trimmed = 0;
    let untrimmed = 0;
    for (const ep of episodes) {
      if (ep.has_exclusions) trimmed += 1;
      else untrimmed += 1;
    }
    return { total: episodes.length, trimmed, untrimmed };
  }, [episodes]);

  const runTrim = useCallback(
    async (mode: "preview" | "apply") => {
      if (!selectedEpisodes.length || runState?.running) return;
      abortRef.current?.abort();
      const controller = new AbortController();
      abortRef.current = controller;

      const total = selectedEpisodes.length;
      const state: TrimRunState = {
        mode,
        running: true,
        cancelled: false,
        processed: 0,
        total,
        affected: 0,
        approved: 0,
        skipped: 0,
        failed: 0,
        framesBefore: 0,
        framesAfter: 0,
        headTrimmed: 0,
        tailTrimmed: 0,
        error: null,
        items: [],
      };
      setRunState({ ...state });
      setResultFilter("all");

      try {
        for (let offset = 0; offset < selectedEpisodes.length; offset += CHUNK_SIZE) {
          if (controller.signal.aborted) {
            state.cancelled = true;
            break;
          }
          const chunk = selectedEpisodes.slice(offset, offset + CHUNK_SIZE);
          const datasetIds = Array.from(new Set(chunk.map((item) => item.dataset_id)));
          const dataVersionIds = chunk.map((item) => item.data_version_id);
          const payload = {
            dataset_ids: datasetIds,
            data_version_ids: dataVersionIds,
            threshold_rad: thresholdRad,
            velocity_threshold_rad_s: velocityThreshold,
            head_buffer_frames: headBuffer,
            tail_buffer_frames: tailBuffer,
            tracking_max_err_rad: trackingMaxErr,
            mid_stall_seconds: midStallSec,
            reopen_approved: reopenApproved,
            auto_approve: mode === "apply" && canAutoApprove && autoApprove,
          };
          const resp: FrameTrimBatchResponse =
            mode === "preview"
              ? await previewFrameTrim(scope, payload, controller.signal)
              : await applyFrameTrim(scope, payload, controller.signal);

          state.processed = Math.min(total, offset + chunk.length);
          state.affected += resp.affected_episodes;
          state.approved += resp.approved_episodes ?? 0;
          state.skipped += resp.skipped_episodes;
          state.failed += resp.failed_episodes;
          state.framesBefore += resp.total_frames_before;
          state.framesAfter += resp.total_frames_after;
          state.headTrimmed += resp.total_head_trimmed;
          state.tailTrimmed += resp.total_tail_trimmed;
          state.items = [...state.items, ...resp.items];
          setRunState({ ...state });
        }
        state.running = false;
        setRunState({ ...state });
        if (mode === "apply") {
          void client.invalidateQueries({ queryKey: episodesKey });
        }
      } catch (err) {
        if (controller.signal.aborted) {
          state.cancelled = true;
          state.running = false;
          setRunState({ ...state });
          return;
        }
        state.running = false;
        state.error = err instanceof Error ? err.message : "数据裁剪请求失败";
        setRunState({ ...state });
      } finally {
        if (abortRef.current === controller) {
          abortRef.current = null;
        }
      }
    },
    [
      selectedEpisodes,
      runState?.running,
      thresholdRad,
      velocityThreshold,
      headBuffer,
      tailBuffer,
      trackingMaxErr,
      midStallSec,
      reopenApproved,
      canAutoApprove,
      autoApprove,
      scope,
      client,
      episodesKey,
    ],
  );

  const dummyTabs = useMemo<EpisodeStatusTab[]>(
    () => [
      { key: "all", label: "全部" },
      { key: "untrimmed", label: "待裁剪" },
      { key: "trimmed", label: "已裁剪" },
    ],
    [],
  );

  const matchTab = useCallback((item: QcEpisodeCandidate, tabKey: string) => {
    if (tabKey === "untrimmed") return !item.has_exclusions;
    if (tabKey === "trimmed") return item.has_exclusions;
    return true;
  }, []);

  const runCounts = useMemo(() => {
    const items = runState?.items ?? [];
    return {
      all: items.length,
      affected: items.filter((i) => isAffectedStatus(i.status)).length,
      noop: items.filter((i) => isNoopStatus(i.status)).length,
      issue: items.filter((i) => isIssueStatus(i.status)).length,
    };
  }, [runState]);

  const visibleRunItems = useMemo(() => {
    const items = runState?.items ?? [];
    if (resultFilter === "affected") return items.filter((i) => isAffectedStatus(i.status));
    if (resultFilter === "noop") return items.filter((i) => isNoopStatus(i.status));
    if (resultFilter === "issue") return items.filter((i) => isIssueStatus(i.status));
    return items;
  }, [runState, resultFilter]);

  const isRunning = Boolean(runState?.running);

  return (
    <StandardPageScaffold
      header={{
        ...pageHeader,
        actions: (
          <Button
            icon={<RefreshCw size={15} aria-hidden="true" />}
            onClick={() => void episodesQuery.refetch()}
            loading={episodesQuery.isFetching}
          >
            刷新
          </Button>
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

      <nav className={styles.primaryTabBar} aria-label="数据裁剪视图切换">
        <button
          type="button"
          aria-pressed={activeTab === "all"}
          onClick={() => {
            setFocusFilter(null);
            setActiveTab("all");
          }}
        >
          全部 <span className={styles.tabCount}>{counts.total}</span>
        </button>
        <button
          type="button"
          aria-pressed={activeTab === "untrimmed"}
          onClick={() => {
            setFocusFilter(null);
            setActiveTab("untrimmed");
          }}
        >
          待裁剪 <span className={styles.tabCount}>{counts.untrimmed}</span>
        </button>
        <button
          type="button"
          aria-pressed={activeTab === "trimmed"}
          onClick={() => {
            setFocusFilter(null);
            setActiveTab("trimmed");
          }}
        >
          已裁剪 <span className={styles.tabCount}>{counts.trimmed}</span>
        </button>
        <button
          type="button"
          aria-pressed={activeTab === "details"}
          onClick={() => setActiveTab("details")}
        >
          <ListChecks size={14} aria-hidden="true" />
          裁剪明细
          {runState && <span className={styles.tabCount}>{runState.items.length}</span>}
          {isRunning && <span className={styles.tabRunningDot} aria-hidden="true" />}
        </button>
      </nav>

      {activeTab === "details" ? (
        <section className={styles.reportShell} aria-label="裁剪明细">
          {!runState ? (
            <Empty description="暂无本次裁剪记录，请先在「待裁剪」或「全部」中勾选 Episode 并点击「预览裁剪效果」或「应用数据裁剪」。" />
          ) : (
            <>
              <div className={styles.reportToolbar}>
                <div className={styles.reportBatchMeta}>
                  <h2 style={{ margin: 0, fontSize: 16, fontWeight: 680 }}>
                    {runState.running
                      ? `${runState.mode === "preview" ? "正在预览裁剪" : "正在应用裁剪"} ${runState.processed} / ${runState.total}`
                      : runState.cancelled
                        ? `已停止 · ${runState.processed} / ${runState.total}`
                        : runState.mode === "preview"
                          ? "裁剪预览明细"
                          : "裁剪执行明细"}
                  </h2>
                  <span className={styles.muted}>
                    阈值 {thresholdRad} rad / {velocityThreshold} rad/s · 前后留白{" "}
                    {headBuffer} / {tailBuffer} 帧
                  </span>
                </div>
                <Space wrap>
                  {isRunning && (
                    <Button
                      size="small"
                      danger
                      icon={<Square size={12} aria-hidden="true" />}
                      onClick={() => abortRef.current?.abort()}
                    >
                      停止
                    </Button>
                  )}
                  {!isRunning &&
                    runState.mode === "preview" &&
                    runState.affected > 0 &&
                    canSave && (
                      <Button
                        type="primary"
                        size="small"
                        icon={<Scissors size={14} aria-hidden="true" />}
                        onClick={() => void runTrim("apply")}
                      >
                        确认应用以上裁剪（{runState.affected} 条）
                      </Button>
                    )}
                </Space>
              </div>

              {isRunning && (
                <Progress
                  percent={Math.round(
                    (100 * runState.processed) / Math.max(1, runState.total),
                  )}
                  status="active"
                  style={{ marginTop: 10 }}
                />
              )}

              {runState.error && (
                <Alert
                  type="error"
                  showIcon
                  style={{ marginTop: 12 }}
                  title={runState.error}
                />
              )}

              <div className={styles.kpiGrid} style={{ marginTop: 14 }}>
                <div className={styles.kpiCard}>
                  <span>处理条数</span>
                  <strong>
                    {runState.processed} <small className={styles.muted}>/ {runState.total}</small>
                  </strong>
                </div>
                <div className={styles.kpiCard}>
                  <span>{runState.mode === "preview" ? "需裁剪" : "已裁剪"}</span>
                  <strong>{runState.affected}</strong>
                  <small className={styles.muted}>
                    {runState.approved > 0 ? `已生效导出 ${runState.approved} 条` : "非破坏性裁剪"}
                  </small>
                </div>
                <div className={styles.kpiCard}>
                  <span>总帧数变化</span>
                  <strong>
                    {runState.framesBefore} → {runState.framesAfter}
                  </strong>
                  <small className={styles.muted}>
                    裁首 {runState.headTrimmed} 帧 / 裁尾 {runState.tailTrimmed} 帧
                  </small>
                </div>
                <div
                  className={`${styles.kpiCard} ${runState.failed > 0 ? styles.kpiCardDanger : ""}`}
                >
                  <span>跳过 / 异常</span>
                  <strong>{runState.skipped + runState.failed}</strong>
                  <small className={styles.muted}>
                    跳过 {runState.skipped} · 失败 {runState.failed}
                  </small>
                </div>
              </div>

              <div
                role="group"
                aria-label="裁剪明细筛选"
                className={styles.subFilterBar}
                style={{ marginBottom: 12 }}
              >
                <button
                  type="button"
                  aria-pressed={resultFilter === "all"}
                  onClick={() => setResultFilter("all")}
                >
                  全部 ({runCounts.all})
                </button>
                <button
                  type="button"
                  aria-pressed={resultFilter === "affected"}
                  onClick={() => setResultFilter("affected")}
                >
                  需裁剪 / 已裁剪 ({runCounts.affected})
                </button>
                <button
                  type="button"
                  aria-pressed={resultFilter === "noop"}
                  onClick={() => setResultFilter("noop")}
                >
                  无需裁剪 ({runCounts.noop})
                </button>
                <button
                  type="button"
                  className={runCounts.issue > 0 ? styles.tabDanger : undefined}
                  aria-pressed={resultFilter === "issue"}
                  onClick={() => setResultFilter("issue")}
                >
                  跳过 / 异常 ({runCounts.issue})
                </button>
              </div>

              <Table<FrameTrimEpisodeItem>
                size="small"
                rowKey="data_version_id"
                dataSource={visibleRunItems}
                pagination={{ pageSize: 15, hideOnSinglePage: true }}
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
                    title: "帧数变化（原始 → 保留）",
                    key: "frames",
                    render: (_, item) => (
                      <span style={{ fontVariantNumeric: "tabular-nums" }}>
                        {item.total_frames} → <strong>{item.kept_frames}</strong> 帧
                      </span>
                    ),
                  },
                  {
                    title: "裁首 / 裁尾",
                    key: "trim",
                    render: (_, item) => (
                      <span style={{ fontVariantNumeric: "tabular-nums" }}>
                        首 {item.head_trimmed} / 尾 {item.tail_trimmed}
                        <small className={styles.muted} style={{ display: "block" }}>
                          保留 [{item.keep_start}, {item.keep_end})
                        </small>
                      </span>
                    ),
                  },
                  {
                    title: "状态说明",
                    key: "status",
                    render: (_, item) => {
                      const meta = TRIM_OUTCOME_LABEL[item.status];
                      return (
                        <div className={styles.stateStack}>
                          <Tag color={meta.color}>{meta.text}</Tag>
                          {item.message && (
                            <small className={item.status === "FAILED" ? styles.error : styles.muted}>
                              {item.message}
                            </small>
                          )}
                        </div>
                      );
                    },
                  },
                  {
                    title: "操作",
                    key: "actions",
                    width: 150,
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
                            onClick={() => {
                              const candidate = episodeByVersion.get(item.data_version_id);
                              setFocusFilter({
                                kind: "single",
                                label: `已定位：${candidate?.label ?? item.episode_id}`,
                                versionIds: [item.data_version_id],
                              });
                              setActiveTab("all");
                            }}
                          >
                            定位
                          </button>
                        </Space>
                      );
                    },
                  },
                ]}
              />
            </>
          )}
        </section>
      ) : (
        <div className={styles.workspace}>
          <div className={styles.main}>
            <EpisodeSelectionPanel
              idPrefix="trim"
              sectionRef={pickerRef}
              items={episodes}
              selectedIds={selectedIds}
              onSelectedIdsChange={setSelectedIds}
              tabs={dummyTabs}
              hideTabs
              controlledTab={activeTab}
              matchTab={matchTab}
              focusFilter={focusFilter}
              onClearFocusFilter={() => setFocusFilter(null)}
              statusColumnTitle="裁剪状态"
              busy={isRunning}
              loading={episodesQuery.isLoading}
              renderSubtitle={(item) => (
                <small>
                  {item.collection_task_name?.trim()
                    ? `${item.collection_task_name.trim()}${item.collection_task_code ? ` · ${item.collection_task_code}` : ""}`
                    : `数据集 ${item.dataset_id}`}
                </small>
              )}
              renderStatus={(item) => {
                const runItem = resultByVersion.get(item.data_version_id);
                const runMeta = runItem ? TRIM_OUTCOME_LABEL[runItem.status] : null;
                return (
                  <div className={styles.stateStack}>
                    <div className={styles.state}>
                      <Tag color={item.has_exclusions ? "blue" : undefined}>
                        {item.has_exclusions
                          ? `已裁剪 · 删去 ${item.excluded_frames} 帧`
                          : "待裁剪"}
                      </Tag>
                      <Link
                        to={annotationRoutes.task.build({ taskId: item.task_id })}
                        style={{ fontSize: 12, whiteSpace: "nowrap" }}
                      >
                        查看回放
                      </Link>
                    </div>
                    {runItem && runMeta && (
                      <Tooltip
                        title={
                          runItem.message ??
                          `保留区间 [${runItem.keep_start}, ${runItem.keep_end})，裁首 ${runItem.head_trimmed} 帧 / 裁尾 ${runItem.tail_trimmed} 帧`
                        }
                      >
                        <Tag color={runMeta.color} className={styles.errorTag}>
                          {isAffectedStatus(runItem.status)
                            ? `${runMeta.text} · 首${runItem.head_trimmed}/尾${runItem.tail_trimmed}`
                            : runMeta.text}
                        </Tag>
                      </Tooltip>
                    )}
                  </div>
                );
              }}
            />
          </div>

          <aside className={styles.sidebar} aria-label="数据裁剪设置">
            <section className={styles.stepCard} aria-label="裁剪参数设置">
              <div className={styles.stepHeader}>
                <span className={styles.stepBadge}>1</span>
                <h2>
                  <SlidersHorizontal size={16} aria-hidden="true" />
                  裁剪参数设置
                </h2>
              </div>
              <p className={styles.muted} style={{ margin: "0 0 10px", fontSize: 12 }}>
                自动识别每条 Episode 首尾静止段并做非破坏性标记，留白填 0 表示紧贴动作起止。
              </p>
              <Form layout="vertical">
                <div className={styles.paramGrid}>
                  <Form.Item label="位移阈值 (rad)" htmlFor="trim-threshold">
                    <InputNumber
                      id="trim-threshold"
                      min={0.001}
                      max={1}
                      step={0.005}
                      value={thresholdRad}
                      onChange={(v) => setThresholdRad(Number(v ?? 0.02))}
                    />
                  </Form.Item>
                  <Form.Item label="速度阈值 (rad/s)" htmlFor="trim-velocity">
                    <InputNumber
                      id="trim-velocity"
                      min={0.01}
                      max={5}
                      step={0.02}
                      value={velocityThreshold}
                      onChange={(v) => setVelocityThreshold(Number(v ?? 0.08))}
                    />
                  </Form.Item>
                  <Form.Item label="动作前留白 (帧)" htmlFor="trim-head-buffer">
                    <InputNumber
                      id="trim-head-buffer"
                      min={0}
                      max={300}
                      value={headBuffer}
                      onChange={(v) => setHeadBuffer(Number(v ?? 5))}
                    />
                  </Form.Item>
                  <Form.Item label="动作后留白 (帧)" htmlFor="trim-tail-buffer">
                    <InputNumber
                      id="trim-tail-buffer"
                      min={0}
                      max={300}
                      value={tailBuffer}
                      onChange={(v) => setTailBuffer(Number(v ?? 10))}
                    />
                  </Form.Item>
                </div>
                <Collapse
                  ghost
                  size="small"
                  items={[
                    {
                      key: "advanced",
                      label: "高级选项",
                      children: (
                        <>
                          <div className={styles.paramGrid}>
                            <Form.Item label="最大跟踪误差 (rad)" htmlFor="trim-track-err">
                              <InputNumber
                                id="trim-track-err"
                                min={0.01}
                                max={5}
                                step={0.05}
                                value={trackingMaxErr}
                                onChange={(v) => setTrackingMaxErr(Number(v ?? 0.25))}
                              />
                            </Form.Item>
                            <Form.Item label="中段停顿阈值 (s)" htmlFor="trim-mid-stall">
                              <InputNumber
                                id="trim-mid-stall"
                                min={0.5}
                                max={60}
                                step={0.5}
                                value={midStallSec}
                                onChange={(v) => setMidStallSec(Number(v ?? 3.0))}
                              />
                            </Form.Item>
                          </div>
                          <div className={styles.checkboxStack}>
                            <Checkbox
                              checked={reopenApproved}
                              onChange={(e) => setReopenApproved(e.target.checked)}
                            >
                              覆盖已有已生效裁剪区间
                            </Checkbox>
                            {canAutoApprove && (
                              <Checkbox
                                checked={autoApprove}
                                onChange={(e) => setAutoApprove(e.target.checked)}
                              >
                                应用后立即生效于数据导出
                              </Checkbox>
                            )}
                          </div>
                        </>
                      ),
                    },
                  ]}
                />
              </Form>
            </section>

            <section className={styles.stepCard} aria-label="预览与执行裁剪">
              <div className={styles.stepHeader}>
                <span className={styles.stepBadge}>2</span>
                <h2>
                  <Scissors size={16} aria-hidden="true" />
                  预览与执行裁剪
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
                    disabled={isRunning}
                    onClick={() => setSelectedIds([])}
                  >
                    清空选择
                  </Button>
                )}
              </div>
              <p className={styles.hint}>
                {selectedDatasetIds.length > 0
                  ? `覆盖 ${selectedDatasetIds.length} 个数据集 · 将按每批 ${CHUNK_SIZE} 条分段处理`
                  : "请在左侧勾选需要预览或裁剪的 Episode"}
              </p>

              {isRunning && runState && (
                <div className={styles.runningBox}>
                  <div className={styles.runningHead}>
                    <span aria-live="polite">
                      {runState.mode === "preview" ? "正在预览" : "正在应用"}{" "}
                      {runState.processed} / {runState.total}
                    </span>
                    <Button
                      size="small"
                      danger
                      icon={<Square size={12} aria-hidden="true" />}
                      onClick={() => abortRef.current?.abort()}
                    >
                      停止
                    </Button>
                  </div>
                  <Progress
                    percent={Math.round(
                      (100 * runState.processed) / Math.max(1, runState.total),
                    )}
                    status="active"
                    showInfo={false}
                  />
                </div>
              )}

              <div className={styles.actionStack}>
                <Button
                  icon={<Eye size={15} aria-hidden="true" />}
                  disabled={!selectedIds.length || isRunning}
                  onClick={() => void runTrim("preview")}
                >
                  预览裁剪效果
                </Button>
                <Button
                  type="primary"
                  className={styles.runCta}
                  icon={<Scissors size={15} aria-hidden="true" />}
                  disabled={!selectedIds.length || !canSave || isRunning}
                  loading={isRunning && runState?.mode === "apply"}
                  onClick={() => void runTrim("apply")}
                >
                  {autoApprove && canAutoApprove
                    ? "应用裁剪并立即生效"
                    : "应用数据裁剪"}
                </Button>
                {!canSave && (
                  <small className={styles.muted}>
                    当前账号仅可预览裁剪效果，应用写入需要保存权限。
                  </small>
                )}
              </div>
            </section>

            {runState && (
              <section className={styles.results} aria-label="最近裁剪摘要">
                <div className={styles.stepHeader}>
                  <span className={styles.stepBadge}>3</span>
                  <h2>最近裁剪摘要</h2>
                </div>
                <p className={styles.batchMeta} aria-live="polite">
                  {runState.running
                    ? `${runState.mode === "preview" ? "预览中" : "执行中"} ${runState.processed} / ${runState.total}`
                    : runState.cancelled
                      ? `已停止 · ${runState.processed} / ${runState.total}`
                      : runState.mode === "preview"
                        ? `预览完成 · 需裁剪 ${runState.affected} / ${runState.total}`
                        : `已应用 · 裁剪 ${runState.affected} 条${runState.approved ? `（已生效 ${runState.approved} 条）` : ""}`}
                </p>
                <p className={styles.batchMeta}>
                  总帧数 {runState.framesBefore} → {runState.framesAfter}（裁首{" "}
                  {runState.headTrimmed} / 裁尾 {runState.tailTrimmed}）
                </p>
                {runState.error && (
                  <Alert
                    type="error"
                    showIcon
                    style={{ marginTop: 8 }}
                    title={runState.error}
                  />
                )}
                <div className={styles.batchActions}>
                  <Button
                    size="small"
                    icon={<ListChecks size={13} aria-hidden="true" />}
                    onClick={() => setActiveTab("details")}
                  >
                    查看裁剪明细 ({runState.items.length})
                  </Button>
                </div>
                <small className={styles.muted} style={{ display: "block", marginTop: 4 }}>
                  裁剪不修改原始入库文件；未在导出前确认生效的区间不会影响数据集导出。
                </small>
              </section>
            )}
          </aside>
        </div>
      )}
    </StandardPageScaffold>
  );
}
