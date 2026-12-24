import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Button,
  Checkbox,
  Collapse,
  Form,
  InputNumber,
  Progress,
  Tag,
  Tooltip,
} from "antd";
import { Eye, RefreshCw, Scissors, SlidersHorizontal, Square } from "lucide-react";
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

const TRIM_OUTCOME_LABEL: Record<FrameTrimEpisodeItem["status"], { text: string; color?: string }> = {
  WILL_TRIM: { text: "需裁剪", color: "blue" },
  TRIMMED: { text: "已写入草稿", color: "green" },
  NO_TRIM_NEEDED: { text: "无需裁剪" },
  ALREADY_MATCHED: { text: "已是目标区间" },
  NO_MOTION: { text: "无明显运动", color: "gold" },
  TOO_SHORT: { text: "帧数过少" },
  SKIPPED_SUBMITTED: { text: "跳过（待审核）", color: "gold" },
  SKIPPED_APPROVED: { text: "跳过（已审核）", color: "gold" },
  FAILED: { text: "失败", color: "error" },
};

const ANNOTATION_STATUS_TAG: Record<string, { text: string; color?: string }> = {
  SUBMITTED: { text: "待审核", color: "gold" },
  APPROVED: { text: "已审核", color: "green" },
  NEEDS_REVISION: { text: "待修改", color: "orange" },
};

function isAffectedStatus(status: FrameTrimEpisodeItem["status"]): boolean {
  return status === "WILL_TRIM" || status === "TRIMMED";
}

function isIssueStatus(status: FrameTrimEpisodeItem["status"]): boolean {
  return (
    status === "FAILED" ||
    status === "SKIPPED_SUBMITTED" ||
    status === "SKIPPED_APPROVED" ||
    status === "NO_MOTION"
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

  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [focusFilter, setFocusFilter] = useState<EpisodeFocusFilter | null>(null);
  const [resultFilter, setResultFilter] = useState<"all" | "affected" | "noop" | "issue">("all");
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

  const tabs = useMemo<EpisodeStatusTab[]>(() => {
    const list: EpisodeStatusTab[] = [
      { key: "all", label: "全部" },
      { key: "untrimmed", label: "未裁剪" },
      { key: "trimmed", label: "已有裁剪" },
      { key: "approved", label: "已审核" },
    ];
    if (runState) {
      const affectedCount = runState.items.filter((i) => isAffectedStatus(i.status)).length;
      const issueCount = runState.items.filter((i) => isIssueStatus(i.status)).length;
      if (affectedCount > 0) {
        list.push({ key: "run_affected", label: `本次需裁剪 (${affectedCount})` });
      }
      if (issueCount > 0) {
        list.push({
          key: "run_issue",
          label: `跳过/失败 (${issueCount})`,
          danger: true,
        });
      }
    }
    return list;
  }, [runState]);

  const matchTab = useCallback(
    (item: QcEpisodeCandidate, tabKey: string) => {
      if (tabKey === "untrimmed") return !item.has_exclusions;
      if (tabKey === "trimmed") return item.has_exclusions;
      if (tabKey === "approved") return item.annotation_status === "APPROVED";
      if (tabKey === "run_affected") {
        const res = resultByVersion.get(item.data_version_id);
        return Boolean(res && isAffectedStatus(res.status));
      }
      if (tabKey === "run_issue") {
        const res = resultByVersion.get(item.data_version_id);
        return Boolean(res && isIssueStatus(res.status));
      }
      return true;
    },
    [resultByVersion],
  );

  const visibleRunItems = useMemo(() => {
    const items = runState?.items ?? [];
    if (resultFilter === "affected") {
      return items.filter((item) => isAffectedStatus(item.status));
    }
    if (resultFilter === "noop") {
      return items.filter(
        (item) =>
          item.status === "NO_TRIM_NEEDED" || item.status === "ALREADY_MATCHED",
      );
    }
    if (resultFilter === "issue") {
      return items.filter((item) => isIssueStatus(item.status));
    }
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
      <div className={styles.workspace}>
        <div className={styles.main}>
          <EpisodeSelectionPanel
            idPrefix="trim"
            sectionRef={pickerRef}
            items={episodes}
            selectedIds={selectedIds}
            onSelectedIdsChange={setSelectedIds}
            tabs={tabs}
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
              const annTag = ANNOTATION_STATUS_TAG[item.annotation_status];
              const runItem = resultByVersion.get(item.data_version_id);
              const runMeta = runItem ? TRIM_OUTCOME_LABEL[runItem.status] : null;
              return (
                <div className={styles.state}>
                  <Tag color={item.has_exclusions ? "blue" : undefined}>
                    {item.has_exclusions
                      ? `已裁剪 · ${item.excluded_frames} 帧`
                      : "未裁剪"}
                  </Tag>
                  {annTag && <Tag color={annTag.color}>{annTag.text}</Tag>}
                  {runItem && runMeta && (
                    <Tooltip
                      title={
                        runItem.message ??
                        `保留 [${runItem.keep_start}, ${runItem.keep_end})，裁首 ${runItem.head_trimmed} 帧 / 裁尾 ${runItem.tail_trimmed} 帧`
                      }
                    >
                      <Tag color={runMeta.color} className={styles.errorTag}>
                        {runItem.status === "WILL_TRIM" || runItem.status === "TRIMMED"
                          ? `${runMeta.text} · 首${runItem.head_trimmed}/尾${runItem.tail_trimmed}`
                          : runMeta.text}
                      </Tag>
                    </Tooltip>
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

        <aside className={styles.sidebar} aria-label="数据裁剪设置">
          {runState ? (
            <section
              className={`${styles.results} ${runState.running ? styles.resultsRunning : ""}`}
              aria-label="裁剪执行结果"
            >
              <div
                style={{
                  display: "flex",
                  justifyContent: "space-between",
                  alignItems: "center",
                  gap: 8,
                }}
              >
                <h3 aria-live="polite" style={{ margin: 0 }}>
                  {runState.running
                    ? `${runState.mode === "preview" ? "正在预览" : "正在应用裁剪"} ${runState.processed} / ${runState.total}`
                    : runState.cancelled
                      ? `已停止 · ${runState.processed} / ${runState.total}`
                      : runState.mode === "preview"
                        ? `预览完成 · 需裁剪 ${runState.affected} / ${runState.total}`
                        : `已应用 · 写入 ${runState.affected} 条${runState.approved ? `（自动审核 ${runState.approved} 条）` : ""}`}
                </h3>
                {runState.running && (
                  <Button
                    size="small"
                    danger
                    icon={<Square size={12} aria-hidden="true" />}
                    onClick={() => abortRef.current?.abort()}
                  >
                    停止
                  </Button>
                )}
              </div>
              <p className={styles.batchMeta}>
                总帧数 {runState.framesBefore} → {runState.framesAfter}（裁首{" "}
                {runState.headTrimmed} 帧 / 裁尾 {runState.tailTrimmed} 帧）
              </p>
              <Progress
                percent={Math.round(
                  (100 * runState.processed) / Math.max(1, runState.total),
                )}
                status={
                  runState.running
                    ? "active"
                    : runState.failed > 0
                      ? "exception"
                      : "success"
                }
                showInfo={false}
                style={{ marginTop: 8 }}
              />
              {runState.error && (
                <Alert
                  type="error"
                  showIcon
                  style={{ marginTop: 8 }}
                  title={runState.error}
                />
              )}
              <div role="group" aria-label="裁剪结果筛选" className={styles.resultFilters}>
                <button
                  type="button"
                  aria-pressed={resultFilter === "all"}
                  onClick={() => setResultFilter("all")}
                >
                  全部 ({runState.items.length})
                </button>
                <button
                  type="button"
                  aria-pressed={resultFilter === "affected"}
                  onClick={() => setResultFilter("affected")}
                >
                  需裁剪/已写入 (
                  {runState.items.filter((i) => isAffectedStatus(i.status)).length})
                </button>
                <button
                  type="button"
                  aria-pressed={resultFilter === "noop"}
                  onClick={() => setResultFilter("noop")}
                >
                  无需裁剪 (
                  {
                    runState.items.filter(
                      (i) =>
                        i.status === "NO_TRIM_NEEDED" ||
                        i.status === "ALREADY_MATCHED",
                    ).length
                  }
                  )
                </button>
                {runState.items.some((i) => isIssueStatus(i.status)) && (
                  <button
                    type="button"
                    className={styles.tabDanger}
                    aria-pressed={resultFilter === "issue"}
                    onClick={() => setResultFilter("issue")}
                  >
                    跳过/失败 (
                    {runState.items.filter((i) => isIssueStatus(i.status)).length})
                  </button>
                )}
              </div>
              <ul>
                {visibleRunItems.slice(0, 100).map((item) => {
                  const candidate = episodeByVersion.get(item.data_version_id);
                  const meta = TRIM_OUTCOME_LABEL[item.status];
                  return (
                    <li
                      key={item.data_version_id}
                      className={
                        item.status === "FAILED" ? styles.resultItemFailed : undefined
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
                          pickerRef.current?.scrollIntoView({ behavior: "smooth", block: "nearest" });
                        }}
                      >
                        {candidate?.label ?? item.source_file_name ?? item.episode_id}
                      </button>
                      <span className={styles.muted}>
                        {meta.text} · 保留 {item.kept_frames}/{item.total_frames} 帧（裁首{" "}
                        {item.head_trimmed} / 裁尾 {item.tail_trimmed}）
                        {item.mid_stall ? " · 检测到中段停顿" : ""}
                        {item.message ? ` · ${item.message}` : ""}
                      </span>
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
              {visibleRunItems.length > 100 && (
                <small>仅展示前 100 条明细，可在左侧列表中筛选查看全部</small>
              )}
            </section>
          ) : (
            <section className={styles.resultsEmpty} aria-label="裁剪说明">
              <strong>非破坏性帧级裁剪</strong>：只读预览不会修改任何数据；应用裁剪后将作为排除区间写入标注草稿，不修改原始数据包。
            </section>
          )}

          <section className={styles.stepCard} aria-label="配置裁剪参数">
            <div className={styles.stepHeader}>
              <span className={styles.stepBadge}>1</span>
              <h2>
                <SlidersHorizontal size={16} aria-hidden="true" />
                配置裁剪参数
              </h2>
            </div>
            <p className={styles.hint} style={{ marginTop: 0, marginBottom: 10 }}>
              按运动阈值自动检测每条 Episode 首尾静止段，仅在有效动作前后多留少量缓冲帧（填 0 则贴边裁剪）。
            </p>
            <Form layout="vertical" disabled={isRunning}>
              <div className={styles.paramGrid}>
                <Form.Item label="位移阈值 (rad)" htmlFor="trim-threshold-rad">
                  <InputNumber
                    id="trim-threshold-rad"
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
                    max={10}
                    step={0.01}
                    value={velocityThreshold}
                    onChange={(v) => setVelocityThreshold(Number(v ?? 0.08))}
                  />
                </Form.Item>
                <Form.Item label="动作前留白缓冲 (帧)" htmlFor="trim-head-buffer">
                  <InputNumber
                    id="trim-head-buffer"
                    min={0}
                    max={300}
                    value={headBuffer}
                    onChange={(v) => setHeadBuffer(Number(v ?? 5))}
                  />
                </Form.Item>
                <Form.Item label="动作后留白缓冲 (帧)" htmlFor="trim-tail-buffer">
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
                    label: "高级阈值",
                    children: (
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
                    ),
                  },
                ]}
              />
              <div className={styles.checkboxStack}>
                <Checkbox
                  checked={reopenApproved}
                  onChange={(e) => setReopenApproved(e.target.checked)}
                >
                  重新打开已审核的标注任务
                </Checkbox>
                {canAutoApprove && (
                  <Checkbox
                    checked={autoApprove}
                    onChange={(e) => setAutoApprove(e.target.checked)}
                  >
                    写入后自动审核通过（立即在导出时生效）
                  </Checkbox>
                )}
              </div>
            </Form>
            <Alert
              type="info"
              showIcon
              style={{ marginTop: 12 }}
              title="裁剪区间写入标注草稿后，需审核通过才会在数据导出时生效；未审核草稿不影响导出。"
            />
          </section>

          <section className={styles.stepCard} aria-label="执行数据裁剪">
            <div className={styles.stepHeader}>
              <span className={styles.stepBadge}>2</span>
              <h2>
                <Scissors size={16} aria-hidden="true" />
                执行数据裁剪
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
                ? `覆盖 ${selectedDatasetIds.length} 个数据集 · 将按每批 ${CHUNK_SIZE} 条分段执行`
                : "请在左侧勾选需要预览或裁剪的 Episode"}
            </p>
            <div className={styles.actionStack}>
              <Button
                icon={<Eye size={15} aria-hidden="true" />}
                disabled={!selectedIds.length || isRunning}
                onClick={() => void runTrim("preview")}
              >
                预览裁剪区间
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
                  ? "应用裁剪并自动审核"
                  : "应用裁剪到草稿"}
              </Button>
              {!canSave && (
                <small className={styles.muted}>
                  当前账号仅可预览裁剪区间，应用写入需要标注保存权限。
                </small>
              )}
            </div>
          </section>
        </aside>
      </div>
    </StandardPageScaffold>
  );
}
