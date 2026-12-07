import { RecordingQualityReview } from "../../features/quality/RecordingQualityReview";
import { ProblemProcessingButton } from "../../features/quality/ProblemProcessingButton";
import { useProblemLocations } from "../../features/quality/ProblemLocations";
import { recordingPreviewPath } from "../../shared/routing/navigation-routes";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  App,
  Button,
  Drawer,
  Modal,
  Pagination,
  Tag,
  Tooltip,
} from "antd";
import {
  ArrowLeft,
  BadgeCheck,
  CheckCircle2,
  ClipboardCheck,
  Clock3,
  Keyboard,
  Plus,
  RefreshCw,
  Save,
  Scissors,
  Split,
  X,
} from "lucide-react";
import {
  lazy,
  Suspense,
  useCallback,
  useDeferredValue,
  useEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent as ReactKeyboardEvent,
} from "react";
const DatasetSourceFiles = lazy(
  () => import("../../features/ingest/browser/DatasetSourceFiles"),
);
import {
  Link,
  useNavigate,
  useParams,
  useSearchParams,
} from "react-router-dom";
import { EpisodePreview } from "./EpisodePreview";
import { EpisodeSliceList } from "./EpisodeSliceList";
import { recordingQualityLabel, wholeRecordingLabel } from "./quality";
import { progressLocation, RecordingIngestProgress, RecordingSliceTarget } from "./RecordingIngestProgress";
import { qualityReasonLabels, qualityRuleLabels } from "../../features/quality/labels";
import { RecordingNavigator, type RecordingFilter } from "./RecordingNavigator";
import {
  recordingFileName,
  recordingRobotName,
  recordingTaskNumber,
  recordingSearchValues,
} from "./presentation";
import { useToast } from "../../shared/ui/ToastProvider";
import { usePlaybackClock } from "../../features/viewer/use-playback-clock";
import { useEpisodeRobotScene } from "../../features/viewer/use-episode-robot-scene";
import {
  CameraViewToolbar,
  selectCameraStreams,
  SynchronizedEpisodeWorkbench,
} from "../../features/viewer";
import { isDomainError } from "../../shared/api/domain-error";
import { useCapabilities } from "../../shared/auth/use-capabilities";
import { useShellStore } from "../../shared/scope/shell-store";
import { StandardPageScaffold } from "../../shared/ui/layout/StandardPageScaffold";
import { PageState } from "../../shared/ui/state/PageState";
import { StatusTag } from "../../shared/ui/state/StatusTag";
import { WorkflowQueuePage } from "../../shared/ui/workflow/WorkflowQueuePage";
import {
  recordingGateway,
  type ContinuousRecording,
  type RecordingGateway,
  type RecordingScope,
} from "./api";
import {
  formatDuration,
  formatTimecode,
  fromServerSlices,
  nextEpisodeId,
  parseNanoseconds,
  toSliceInputs,
  validateSlices,
  type EditableSlice,
} from "./model";
import { selectRobotActionTopic } from "../../features/viewer/robot-action-stream";
import { buildRecordingJointAngleStream } from "./raw-joint-angle-stream";
import {
  buildEpisodeTimelineTracks,
  buildRecordingCameraStreams,
} from "./workbench-adapter";
import styles from "./styles.module.css";

interface PageProps {
  readonly gateway?: RecordingGateway;
  readonly capabilityOverride?: "manage" | "read-only";
}

function useRecordingScope(): RecordingScope | null {
  const shellScope = useShellStore((state) => state.scope);
  return useMemo(
    () =>
      shellScope?.projectId && shellScope.regionCode
        ? {
            organizationId: shellScope.organizationId,
            projectId: shellScope.projectId,
            regionCode: shellScope.regionCode,
          }
        : null,
    [shellScope?.organizationId, shellScope?.projectId, shellScope?.regionCode],
  );
}

function pageError(error: unknown, fallback: string): string {
  return isDomainError(error) ? error.message : fallback;
}

function durationOf(recording: ContinuousRecording): number {
  try {
    return parseNanoseconds(recording.duration_ns);
  } catch {
    return 0;
  }
}

function statusTag(recording: ContinuousRecording) {
  const wholeLabel = wholeRecordingLabel(recording);
  if (wholeLabel) return <StatusTag status={recording.whole_episode_status ?? recording.status} label={wholeLabel}
    tone={recording.whole_episode_status === "READY" ? "success" : ["QC_FAILED", "QC_ERROR", "FAILED"].includes(recording.whole_episode_status ?? recording.status) ? "danger" : "info"} />;
  const qualityLabel = recordingQualityLabel(recording);
  if (qualityLabel) {
    return <StatusTag status={recording.status} label={qualityLabel}
      tone={recording.status === "QC_FAILED" || recording.status === "QC_ERROR" ? "danger" : "info"} />;
  }
  if (recording.status === "SLICED") {
    return (
      <StatusTag status={recording.status} label="已成片" tone="success" />
    );
  }
  if (recording.current_revision > 0) {
    return <StatusTag status="DRAFT" label="待检查" tone="warning" />;
  }
  return <StatusTag status={recording.status} label="待分割" tone="info" />;
}

type RecordingQueueStage = "QUALITY" | "INGESTING" | "PENDING" | "REVIEW" | "SLICED";

function recordingQueueStage(
  recording: ContinuousRecording,
): RecordingQueueStage {
  if (recording.ingest_mode === "WHOLE_RECORDING") {
    if (recordingQualityLabel(recording)) return "QUALITY";
    return recording.whole_episode_status === "READY" ? "PENDING" : "INGESTING";
  }
  if (recording.status === "SLICED") return "SLICED";
  if (recordingQualityLabel(recording)) return "QUALITY";
  return recording.current_revision > 0 ? "REVIEW" : "PENDING";
}

function RecordingListPage({
  gateway, capabilityOverride,
}: {
  readonly gateway: RecordingGateway;
  readonly capabilityOverride?: PageProps["capabilityOverride"];
}) {
  const navigate = useNavigate();
  const scope = useRecordingScope();
  const scopeKey = useShellStore((state) => state.scopeKey);
  const [searchParams, setSearchParams] = useSearchParams();
  const query = searchParams.get("q") ?? "";
  const deferredQuery = useDeferredValue(query);
  const requestedStage = searchParams.get("stage");
  const page = Math.max(1, Number(searchParams.get("page")) || 1);
  const pageSize = 10;
  const stage: RecordingQueueStage =
    requestedStage === "INGESTING" || requestedStage === "QUALITY" || requestedStage === "REVIEW" || requestedStage === "SLICED"
      ? requestedStage
      : "PENDING";
  const list = useQuery({
    queryKey: ["continuous-recordings", scopeKey],
    queryFn: ({ signal }) => gateway.list(scope as RecordingScope, signal),
    enabled: scope !== null,
    retry: false,
    refetchInterval: (query) => {
      const items = query.state.data?.items;
      if (!items) return 5_000;
      const hasActive = items.some(
        (item) =>
          item.status === "PENDING_QC" ||
          item.status === "QC_RUNNING" ||
          (item.ingest_mode === "WHOLE_RECORDING" &&
            item.whole_episode_status !== "READY" &&
            item.whole_episode_status !== "FAILED" &&
            item.whole_episode_status !== "QC_FAILED" &&
            item.whole_episode_status !== "DISCARDED"),
      );
      return hasActive ? 5_000 : 30_000;
    },
  });
  const progressId = searchParams.get("progress");
  const progressRow = list.data?.items.find(item => item.recording_id === progressId);
  const fallbackDetail = useQuery({
    queryKey: ["continuous-recording", scopeKey, progressId],
    queryFn: ({ signal }) => gateway.detail(scope!, progressId!, signal),
    enabled: Boolean(scope && progressId && list.isSuccess && !progressRow),
    retry: false,
  });
  const selected = progressRow ?? fallbackDetail.data?.data;
  const capabilities = useCapabilities();
  const canManage = capabilityOverride === "manage" ||
    (capabilityOverride === undefined && (capabilities.has("upload.manage") || capabilities.has("annotation.edit")));
  const openRecording = (item: ContinuousRecording) => {
    const wholePending = item.ingest_mode === "WHOLE_RECORDING" &&
      (recordingQualityLabel(item) || item.whole_episode_status !== "READY");
    navigate(wholePending ? progressLocation(item) : `/recordings/${encodeURIComponent(item.recording_id)}/slice`);
  };
  const closeProgress = () => {
    const next = new URLSearchParams(searchParams);
    next.delete("progress");
    setSearchParams(next, { replace: true });
  };
  const rows = useMemo(() => {
    const normalized = deferredQuery.trim().toLocaleLowerCase("zh-CN");
    return (list.data?.items ?? [])
      .filter((recording) => {
        if (recording.quality_discarded_at || recordingQueueStage(recording) !== stage) return false;
        if (!normalized) return true;
        return recordingSearchValues(recording).some((value) =>
          value.toLocaleLowerCase("zh-CN").includes(normalized),
        );
      })
      .toSorted((left, right) =>
        right.capture_started_at.localeCompare(left.capture_started_at),
      );
  }, [deferredQuery, list.data?.items, stage]);

  const counts = useMemo<Record<RecordingQueueStage, number>>(() => {
    const next = { QUALITY: 0, INGESTING: 0, PENDING: 0, REVIEW: 0, SLICED: 0 };
    for (const recording of list.data?.items ?? []) {
      if (!recording.quality_discarded_at) next[recordingQueueStage(recording)] += 1;
    }
    return next;
  }, [list.data?.items]);

  const updateQuery = (value: string) => {
    const next = new URLSearchParams(searchParams);
    const normalized = value.normalize("NFC").slice(0, 100);
    next.delete("page");
    if (normalized) next.set("q", normalized);
    else next.delete("q");
    setSearchParams(next, { replace: true });
  };

  const stageHref = (nextStage: RecordingQueueStage) => {
    const next = new URLSearchParams(searchParams);
    next.delete("page");
    next.delete("progress");
    if (nextStage === "PENDING") next.delete("stage");
    else next.set("stage", nextStage);
    const encoded = next.toString();
    return encoded ? `/recordings?${encoded}` : "/recordings";
  };

  let state = null;
  if (scope && list.isPending) {
    state = <PageState state="loading" layout="list" label="录制列表" />;
  } else if (list.isError) {
    state = (
      <PageState
        state="error"
        title="录制列表加载失败"
        description={pageError(list.error, "暂时无法读取连续录制。")}
        onRetry={() => void list.refetch()}
      />
    );
  }

  if (state) {
    return (
      <StandardPageScaffold header={{ title: "录制切片" }} state={state} />
    );
  }

  return (
    <>
    <WorkflowQueuePage
      title="录制切片"
      density="compact"
      headerActions={
        <button
          disabled={!scope || list.isFetching}
          type="button"
          onClick={() => void list.refetch()}
        >
          <RefreshCw aria-hidden="true" size={16} />
          {list.isFetching ? "刷新中…" : "刷新"}
        </button>
      }
      stages={[
        {
          key: "QUALITY",
          label: "录制质检",
          description: "上传后自动检查整段录制",
          queueDescription: "等待质检、正在质检或质检未通过的录制。通过后自动对齐并整段入库。",
          emptyDescription: "当前没有待完成的录制质检。",
          icon: ClipboardCheck,
          count: counts.QUALITY,
          href: stageHref("QUALITY"),
        },
        {
          key: "INGESTING", label: "整段入库",
          description: "自动对齐并准备数据",
          queueDescription: "正在整段入库或需要处理入库问题的录制。",
          emptyDescription: "当前没有等待入库的录制。",
          icon: Clock3, count: counts.INGESTING, href: stageHref("INGESTING"),
        },
        {
          key: "PENDING",
          label: "切片与标注",
          description: "在已入库数据上划分片段",
          queueDescription: "新录制整段入库后，在同一工作台划分片段并标注；历史录制仍可继续原有切片。",
          emptyDescription: "连续录制完成自动入库后会进入此队列。",
          icon: Scissors,
          count: counts.PENDING,
          href: stageHref("PENDING"),
        },
        {
          key: "REVIEW",
          label: "待检查",
          description: "检查边界并确认切片",
          queueDescription: "已有切片草稿，等待检查边界和 Episode 信息。",
          emptyDescription: "保存的人工草稿或模型建议会进入此队列。",
          icon: ClipboardCheck,
          count: counts.REVIEW,
          href: stageHref("REVIEW"),
        },
        {
          key: "SLICED",
          label: "历史切片",
          description: "查看已生成的 Episode",
          queueDescription: "按片段查看与播放已生成的 Episode。",
          emptyDescription: "提交成片后的录制会进入此队列。",
          icon: BadgeCheck,
          count: counts.SLICED,
          href: stageHref("SLICED"),
        },
      ]}
      selectedStage={stage}
      stageNavigationLabel="录制切片状态"
      visibleCount={rows.length}
      resultLabel="条录制"
      search={{
        id: "recording-search",
        name: "recording-search",
        label: "搜索文件名、机器人名称或任务编号",
        placeholder: "搜索文件名 / 机器人 / 任务编号…",
        value: query,
        meta: `${counts[stage]} 条处于此状态 · 共 ${list.data?.total ?? 0} 条录制`,
        onChange: updateQuery,
      }}
      pagination={
        <Pagination
          current={Math.min(
            page,
            Math.max(1, Math.ceil(rows.length / pageSize)),
          )}
          total={rows.length}
          pageSize={pageSize}
          showSizeChanger={false}
          onChange={(value) => {
            const next = new URLSearchParams(searchParams);
            next.set("page", String(value));
            setSearchParams(next);
          }}
        />
      }
      tableLabel="录制表"
      table={
        <table>
          <caption>{stage} 录制列表</caption>
          <thead>
            <tr>
              <th>录制文件名</th>
              <th>当前状态</th>
              <th>机器人 / 采集任务</th>
              <th>采集时间</th>
              <th>时长</th>
              <th>原始视频</th>
              <th>切片版本</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            {rows
              .slice(
                (Math.min(
                  page,
                  Math.max(1, Math.ceil(rows.length / pageSize)),
                ) -
                  1) *
                  pageSize,
                Math.min(page, Math.max(1, Math.ceil(rows.length / pageSize))) *
                  pageSize,
              )
              .map((recording) => (
                <tr
                  key={recording.recording_id}
                  className={styles.recordingRow}
                  tabIndex={0}
                  aria-label={`打开录制 ${recordingFileName(recording)}`}
                  onClick={(event) => {
                    if (
                      !(event.target as HTMLElement).closest("a,button,input")
                    )
                      openRecording(recording);
                  }}
                  onKeyDown={(event) => {
                    if (
                      event.target === event.currentTarget &&
                      (event.key === "Enter" || event.key === " ")
                    ) {
                      event.preventDefault();
                      openRecording(recording);
                    }
                  }}
                >
                  <th scope="row">
                    <span
                      className={styles.recordingPrimary}
                      title={recordingFileName(recording)}
                    >
                      {recordingFileName(recording)}
                    </span>
                  </th>
                  <td>{statusTag(recording)}</td>
                  <td>
                    <span
                      className={styles.recordingPrimary}
                      title={recordingRobotName(recording)}
                    >
                      {recordingRobotName(recording)}
                    </span>
                    <small>{recordingTaskNumber(recording)}</small>
                  </td>
                  <td>
                    <time dateTime={recording.capture_started_at}>
                      {new Intl.DateTimeFormat("zh-CN", {
                        dateStyle: "medium",
                        timeStyle: "short",
                      }).format(new Date(recording.capture_started_at))}
                    </time>
                  </td>
                  <td>
                    <span className={styles.recordingDuration}>
                      <Clock3 aria-hidden="true" size={13} />
                      {formatDuration(durationOf(recording))}
                    </span>
                  </td>
                  <td>
                    <span className={styles.numeric}>
                      {recording.video_asset_count} 路
                    </span>
                  </td>
                  <td>
                    <span className={styles.numeric}>
                      r{recording.current_revision}
                    </span>
                  </td>
                  <td>
                    <Button
                      type="link"
                      onClick={() =>
                        openRecording(recording)
                      }
                    >
                      {recording.ingest_mode === "WHOLE_RECORDING"
                        ? recording.whole_episode_status === "READY" ? "切片与标注" : "查看入库进度"
                        : recordingQualityLabel(recording)
                        ? "查看质检"
                        : recording.status === "SLICED"
                        ? "查看"
                        : recording.current_revision
                          ? "检查切片"
                          : "开始切片"}
                    </Button>
                    {recording.schema_version === "continuous-recording/v2" && (
                      <Link to={recordingPreviewPath(recording.recording_id)}>预览原始数据</Link>
                    )}
                  </td>
                </tr>
              ))}
          </tbody>
        </table>
      }
      emptyActionLabel={query ? "清除搜索" : "重新检查队列"}
      emptyActionDisabled={!query && !scope}
      onEmptyAction={() => {
        if (query) updateQuery("");
        else if (scope) void list.refetch();
      }}
    />
    <Drawer open={Boolean(scope && progressId)} onClose={closeProgress} destroyOnHidden
      title={selected ? recordingFileName(selected) : "入库进度"}>
      {scope && selected ? <RecordingIngestProgress key={selected.recording_id}
        recording={selected} scope={scope} gateway={gateway} canManage={canManage} />
        : fallbackDetail.isError ? <Alert type="error" title="录制加载失败"
            action={<Button onClick={() => void fallbackDetail.refetch()}>重试</Button>} />
        : <PageState state="loading" layout="list" label="录制进度" />}
    </Drawer>
    </>
  );
}

function RecordingSegmentationPage({
  gateway,
  recordingId,
  capabilityOverride,
  recordingFilter,
  onRecordingFilterChange,
  navigatorCollapsed,
  onNavigatorToggle,
}: {
  readonly gateway: RecordingGateway;
  readonly recordingId: string;
  readonly capabilityOverride?: "manage" | "read-only";
  readonly recordingFilter: RecordingFilter;
  readonly onRecordingFilterChange: (next: RecordingFilter) => void;
  readonly navigatorCollapsed: boolean;
  readonly onNavigatorToggle: () => void;
}) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { modal } = App.useApp();
  const { showToast } = useToast();
  const capabilities = useCapabilities();
  const scope = useRecordingScope();
  const scopeKey = useShellStore((state) => state.scopeKey);
  const detailKey = useMemo(
    () => ["continuous-recording", scopeKey, recordingId] as const,
    [recordingId, scopeKey],
  );
  const detail = useQuery({
    queryKey: detailKey,
    queryFn: ({ signal }) =>
      gateway.detail(scope as RecordingScope, recordingId, signal),
    enabled: scope !== null,
    retry: false,
    refetchInterval: (query) =>
      ["PENDING_QC", "QC_RUNNING"].includes(query.state.data?.data.status ?? "") ? 3_000 : false,
    staleTime: 5_000,
  });
  const [episodeSearch] = useSearchParams();
  const previewOnly = episodeSearch.get("view") === "preview";
  const loadRawRecording = detail.data?.data.schema_version === "continuous-recording/v2" &&
    (previewOnly || detail.data.data.ingest_mode !== "WHOLE_RECORDING");
  const uploadId = detail.data?.data.recording_upload_id;
  const actionTopic = useQuery({
    queryKey: ["recording-action-topic", scopeKey, uploadId],
    enabled: Boolean(scope && loadRawRecording && uploadId),
    queryFn: async ({ signal }) =>
      selectRobotActionTopic(await gateway.sensorTopics(scope!, uploadId!, signal)),
    staleTime: Infinity,
    retry: false,
  });
  const sources = useQuery({
    queryKey: ["continuous-recording-video-sources", scopeKey, recordingId],
    queryFn: ({ signal }) =>
      gateway.videoSources(scope as RecordingScope, recordingId, signal),
    enabled: scope !== null && (!detail.data || loadRawRecording),
    retry: false,
    staleTime: 5 * 60_000,
  });
  const [slices, setSlices] = useState<EditableSlice[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(() =>
    episodeSearch.get("episode"),
  );
  const [markInNs, setMarkInNs] = useState<number | null>(null);
  const [dirty, setDirty] = useState(false);
  const [cameraView, setCameraView] = useState("__quad__");
  const [previewSlice, setPreviewSlice] = useState<EditableSlice | null>(null);
  const [originalFilesOpen, setOriginalFilesOpen] = useState(false);
  const [finalizedNoticeClosed, setFinalizedNoticeClosed] = useState(false);
  const [pendingNavigation, setPendingNavigation] = useState<string | null>(
    null,
  );
  const [switchingPath, setSwitchingPath] = useState<string | null>(null);
  const navigationGeneration = useRef(0);
  const initializedRecordingId = useRef<string | null>(null);
  const initializedEtag = useRef<string | null>(null);
  const initializedEditable = useRef(false);

  const recording = detail.data?.data;
  const qualityLabel = recording ? recordingQualityLabel(recording) : null;
  const retryQuality = useMutation({
    mutationFn: () => gateway.retryQuality!(scope as RecordingScope, recordingId, crypto.randomUUID()),
    onSuccess: (result) => {
      queryClient.setQueryData(detailKey, result);
      void queryClient.invalidateQueries({ queryKey: ["continuous-recordings", scopeKey] });
    },
    onError: (error) => showToast({ tone: "error", title: "重新质检失败",
      message: pageError(error, "请刷新后重试。") }),
  });
  const revision = detail.data?.current_slice_revision ?? null;
  const previousSlices = detail.data?.reusable_slices;
  const canReuse = !!previousSlices && !revision && !dirty;
  const durationNs = recording ? durationOf(recording) : 0;
  const clock = usePlaybackClock("0", String(Math.max(1, durationNs)), recordingId);
  const currentReport = recording?.status === "QC_FAILED"
    ? recording.quality_summary?.report_id.match(/^recording_qc_([0-9a-f]{64})$/)?.[1]
    : undefined;
  const requestedReport = episodeSearch.get("report");
  const report = requestedReport ?? currentReport;
  const code = requestedReport ? episodeSearch.get("finding") :
    recording?.quality_summary?.finding_codes?.includes("MCAP_INTERIOR_ACTION_MISSING")
      ? "MCAP_INTERIOR_ACTION_MISSING" : detail.data?.quality_evidence?.findings?.[0]?.code;
  const diagnostic = useProblemLocations(scope,
    previewOnly && report && code ? {report, code, recordingId} : undefined, clock);
  const firstSource = sources.data?.sources[0];
  const minimumDurationNs = Math.max(
    1,
    Math.round(1_000_000_000 / (firstSource?.fps ?? 30)),
  );
  const canManage =
    capabilityOverride === "manage" ||
    (capabilityOverride === undefined &&
      (capabilities.has("annotation.edit") ||
        capabilities.has("upload.manage")));
  const readOnly =
    previewOnly ||
    capabilityOverride === "read-only" ||
    !canManage ||
    recording?.ingest_mode === "WHOLE_RECORDING" ||
    recording?.status !== "READY_FOR_SLICING";
  const issues = useMemo(
    () => validateSlices(slices, durationNs, minimumDurationNs),
    [durationNs, minimumDurationNs, slices],
  );
  const rawDurationNs = recording?.duration_ns;
  const rawInput = useMemo(
    () => loadRawRecording && rawDurationNs && scope
      ? { gateway, scope, recordingId, durationNs: rawDurationNs }
      : null,
    [gateway, loadRawRecording, rawDurationNs, recordingId, scope],
  );
  const rawJointStream = useMemo(
    () => rawInput && buildRecordingJointAngleStream(rawInput), [rawInput],
  );
  const rawActionStream = useMemo(
    () => rawInput && actionTopic.data
      ? buildRecordingJointAngleStream({ ...rawInput, actionTopic: actionTopic.data })
      : null,
    [rawInput, actionTopic.data],
  );
  const { robotScene, robotSceneUnavailableReason: sceneReason } = useEpisodeRobotScene(
    recording?.robot_id ?? null,
    rawActionStream,
    scope,
  );
  const robotSceneUnavailableReason = loadRawRecording && actionTopic.isError
    ? "录制动作通道配置读取失败。"
    : loadRawRecording && actionTopic.isPending ? "正在读取录制动作通道…" : sceneReason;
  const cameraStreams = useMemo(
    () =>
      buildRecordingCameraStreams({
        sources: sources.data?.sources ?? [],
        refreshSource: async (assetId, signal) => {
          const refreshed = await gateway.videoSources(
            scope as RecordingScope,
            recordingId,
            signal,
          );
          const source = refreshed.sources.find(
            (candidate) => candidate.asset_id === assetId,
          );
          if (!source) throw new Error("刷新后未找到原始视频源");
          return source;
        },
      }),
    [gateway, recordingId, scope, sources.data?.sources],
  );
  const visibleCameraStreams = useMemo(
    () => selectCameraStreams(cameraStreams, cameraView, clock),
    [cameraStreams, cameraView, clock],
  );
  const selectedSlice = slices.find((slice) => slice.episodeId === selectedId);

  useEffect(() => {
    const changedRecording = initializedRecordingId.current !== recordingId;
    if (
      !recording ||
      (!changedRecording && initializedEtag.current === recording.etag &&
        (readOnly || initializedEditable.current))
    )
      return;
    if (changedRecording) {
      setMarkInNs(null);
      setPreviewSlice(null);
      setOriginalFilesOpen(false);
      setFinalizedNoticeClosed(false);
      setPendingNavigation(null);
      setSwitchingPath(null);
    }
    const defaults = readOnly ? [] : (recording.default_task_labels ?? []);
    const initial = fromServerSlices(revision?.slices ?? previousSlices?.slices ?? [], previousSlices ? [] : defaults);
    if (!revision && !previousSlices && !readOnly && defaults.length && durationNs > 0) {
      initial.push({
        episodeId: nextEpisodeId([]),
        startNs: 0,
        endNs: durationNs,
        title: "完整录制",
        taskLabels: defaults,
        notes: "",
      });
    }
    setSlices(initial);
    setSelectedId((previous) =>
      !changedRecording && initial.some((slice) => slice.episodeId === previous)
        ? previous
        : (initial.find((slice) => slice.episodeId === episodeSearch.get("episode"))?.episodeId ??
          initial[0]?.episodeId ?? null),
    );
    setDirty(
      Boolean(
        defaults.length &&
          revision?.slices.some(
            (slice) => slice.task_labels == null && !slice.task_label,
          ),
      ),
    );
    initializedEtag.current = recording.etag;
    initializedRecordingId.current = recordingId;
    initializedEditable.current = !readOnly;
  }, [recording, recordingId, revision, previousSlices, readOnly, durationNs, episodeSearch]);

  useEffect(() => () => { navigationGeneration.current += 1; }, [recordingId]);

  useEffect(() => {
    if (!dirty) return undefined;
    const warn = (event: BeforeUnloadEvent) => event.preventDefault();
    globalThis.addEventListener("beforeunload", warn);
    return () => globalThis.removeEventListener("beforeunload", warn);
  }, [dirty]);

  const seek = useCallback(
    (valueNs: number) => {
      const next = Math.min(durationNs, Math.max(0, Math.round(valueNs)));
      clock.seek(String(next));
    },
    [clock, durationNs],
  );

  const updateSlices = useCallback((next: readonly EditableSlice[]) => {
    setSlices([...next]);
    setDirty(true);
  }, []);

  const deleteSlice = useCallback(
    (episodeId: string) => {
      if (readOnly) return;
      const index = slices.findIndex((slice) => slice.episodeId === episodeId);
      if (index < 0) return;
      const remaining = slices.filter((slice) => slice.episodeId !== episodeId);
      updateSlices(remaining);
      setSelectedId((current) =>
        current === episodeId
          ? (remaining[Math.min(index, remaining.length - 1)]?.episodeId ?? null)
          : current,
      );
    },
    [readOnly, slices, updateSlices],
  );

  const addSlice = useCallback(() => {
    if (readOnly) return;
    const currentNs = Number(clock.currentNs());
    if (markInNs === null) {
      setMarkInNs(currentNs);
      showToast({
        title: "已设置入点",
        message: "移动播放头后按 O 或点击添加 Episode。",
        tone: "info",
      });
      return;
    }
    const startNs = Math.min(markInNs, currentNs);
    const endNs = Math.max(markInNs, currentNs);
    const episodeId = nextEpisodeId(slices);
    const ordinal = slices.length + 1;
    const candidate: EditableSlice = {
      episodeId,
      startNs,
      endNs,
      title: `Episode ${String(ordinal).padStart(4, "0")}`,
      taskLabels: recording?.default_task_labels ?? [],
      notes: "",
    };
    const next = [...slices, candidate].sort(
      (left, right) => left.startNs - right.startNs,
    );
    const candidateIssues = validateSlices(next, durationNs, minimumDurationNs);
    if (candidateIssues.length > 0) {
      showToast({
        title: "无法添加 Episode",
        message: candidateIssues[0]?.message ?? "请调整时间边界。",
        tone: "warning",
      });
      return;
    }
    updateSlices(next);
    setSelectedId(episodeId);
    setMarkInNs(null);
  }, [
    clock,
    durationNs,
    markInNs,
    minimumDurationNs,
    readOnly,
    recording?.default_task_labels,
    showToast,
    slices,
    updateSlices,
  ]);

  const applyTimelineRange = useCallback(
    (rawStartNs: string, rawEndNs: string, create = false) => {
      if (readOnly) return;
      const startNs = Math.max(0, Number(rawStartNs));
      const endNs = Math.min(durationNs, Number(rawEndNs));
      if (
        !Number.isSafeInteger(startNs) ||
        !Number.isSafeInteger(endNs) ||
        endNs - startNs < minimumDurationNs
      )
        return;

      const selected = create
        ? undefined
        : slices.find((slice) => slice.episodeId === selectedId);
      const episodeId = selected?.episodeId ?? nextEpisodeId(slices);
      const candidate: EditableSlice = selected
        ? { ...selected, startNs, endNs }
        : {
            episodeId,
            startNs,
            endNs,
            title: `Episode ${String(slices.length + 1).padStart(4, "0")}`,
            taskLabels: recording?.default_task_labels ?? [],
            notes: "",
          };
      const next = selected
        ? slices.map((slice) =>
            slice.episodeId === selected.episodeId ? candidate : slice,
          )
        : [...slices, candidate];
      const ordered = next.toSorted(
        (left, right) => left.startNs - right.startNs,
      );
      const nextIssues = validateSlices(ordered, durationNs, minimumDurationNs);
      if (nextIssues.length > 0) {
        showToast({
          title: "切片边界无效",
          message: nextIssues[0]?.message ?? "请调整时间范围。",
          tone: "warning",
        });
        return;
      }
      updateSlices(ordered);
      setSelectedId(episodeId);
      setMarkInNs(null);
      seek(startNs);
    },
    [
      durationNs,
      minimumDurationNs,
      readOnly,
      recording?.default_task_labels,
      seek,
      selectedId,
      showToast,
      slices,
      updateSlices,
    ],
  );

  const splitSelected = useCallback(() => {
    if (readOnly || !selectedId) return;
    const currentNs = Number(clock.currentNs());
    const selected = slices.find((slice) => slice.episodeId === selectedId);
    if (
      !selected ||
      currentNs - selected.startNs < minimumDurationNs ||
      selected.endNs - currentNs < minimumDurationNs
    ) {
      showToast({
        title: "当前播放头不能拆分",
        message: "请将播放头放在所选 Episode 内，并与两端至少间隔一帧。",
        tone: "warning",
      });
      return;
    }
    const episodeId = nextEpisodeId(slices);
    const next = slices.flatMap((slice) =>
      slice.episodeId === selectedId
        ? [
            { ...slice, endNs: currentNs },
            {
              ...slice,
              episodeId,
              startNs: currentNs,
              title: slice.title ? `${slice.title}（续）` : "",
            },
          ]
        : [slice],
    );
    updateSlices(next);
    setSelectedId(episodeId);
  }, [
    clock,
    minimumDurationNs,
    readOnly,
    selectedId,
    showToast,
    slices,
    updateSlices,
  ]);

  const saveDraft = useMutation({
    mutationFn: () =>
      gateway.saveDraft(
        scope as RecordingScope,
        recordingId,
        { slices: toSliceInputs(slices) },
        recording?.etag ?? "",
      ),
    onSuccess: (result) => {
      initializedEtag.current = result.recording.etag;
      setSlices(fromServerSlices(result.revision.slices));
      setDirty(false);
      queryClient.setQueryData(detailKey, {
        data: result.recording,
        current_slice_revision: result.revision,
      });
      void queryClient.invalidateQueries({
        queryKey: ["continuous-recordings", scopeKey],
      });
      void queryClient.invalidateQueries({
        queryKey: ["continuous-recording-processing", scopeKey, recordingId],
      });
      showToast({
        title: "切片草稿已保存",
        message: `当前为第 ${result.revision.revision} 版。`,
        tone: "success",
      });
    },
    onError: (error) =>
      showToast({
        title: "草稿保存失败",
        message: pageError(error, "请刷新后重试。"),
        tone: "error",
      }),
  });

  const finalize = useMutation({
    mutationFn: async () => {
      if (canReuse) {
        return gateway.finalize(scope as RecordingScope, recordingId, 0, recording!.etag);
      }
      let current = { recording: recording!, revision };
      if (dirty || !revision || slices.length === 0) {
        const submission = slices.length
          ? slices
          : [
              {
                episodeId: nextEpisodeId(slices),
                startNs: 0,
                endNs: durationNs,
                title: "完整录制",
                taskLabels: recording?.default_task_labels ?? [],
                notes: "",
              },
            ];
        const saved = await gateway.saveDraft(
          scope as RecordingScope,
          recordingId,
          { slices: toSliceInputs(submission) },
          recording!.etag,
        );
        // Keep the committed draft/ETag if finalization fails so retry is safe.
        current = saved;
        initializedEtag.current = saved.recording.etag;
        setSlices(fromServerSlices(saved.revision.slices));
        setSelectedId(saved.revision.slices[0]?.episode_id ?? null);
        setDirty(false);
        queryClient.setQueryData(detailKey, {
          data: saved.recording,
          current_slice_revision: saved.revision,
        });
      }
      return gateway.finalize(
        scope as RecordingScope,
        recordingId,
        current.revision!.revision,
        current.recording.etag,
      );
    },
    onSuccess: (result) => {
      initializedEtag.current = result.recording.etag;
      setSlices(fromServerSlices(result.revision.slices));
      setSelectedId(result.revision.slices[0]?.episode_id ?? null);
      setDirty(false);
      queryClient.setQueryData(detailKey, {
        data: result.recording,
        current_slice_revision: result.revision,
      });
      void queryClient.invalidateQueries({
        queryKey: ["continuous-recordings", scopeKey],
      });
      void queryClient.invalidateQueries({
        queryKey: ["continuous-recording-processing", scopeKey, recordingId],
      });
      showToast({
        title: "Episode 已生成",
        message: `已生成 ${result.revision.slices.length} 条 Episode。`,
        tone: "success",
      });
    },
    onError: (error) =>
      showToast({
        title: "提交成片失败",
        message: pageError(error, "请刷新后重试。"),
        tone: "error",
      }),
  });

  const handleKeyboard = (event: ReactKeyboardEvent<HTMLDivElement>) => {
    if (switchingPath) return;
    const target = event.target as HTMLElement;
    if (
      target.matches(
        "button, input, textarea, select, [role=slider], [contenteditable=true]",
      )
    )
      return;
    const frameNs = minimumDurationNs;
    const currentNs = Number(clock.currentNs());
    if (event.key === " ") {
      event.preventDefault();
      if (clock.isPlaying()) clock.pause();
      else clock.play();
    } else if (event.key.toLocaleLowerCase() === "i" && !readOnly) {
      event.preventDefault();
      setMarkInNs(currentNs);
    } else if (event.key.toLocaleLowerCase() === "o" && !readOnly) {
      event.preventDefault();
      addSlice();
    } else if (event.key === "ArrowLeft") {
      event.preventDefault();
      seek(currentNs - (event.shiftKey ? 1_000_000_000 : frameNs));
    } else if (event.key === "ArrowRight") {
      event.preventDefault();
      seek(currentNs + (event.shiftKey ? 1_000_000_000 : frameNs));
    }
  };

  const resetSaveDraft = saveDraft.reset;
  const resetFinalize = finalize.reset;
  useEffect(() => {
    resetSaveDraft();
    resetFinalize();
  }, [recordingId, resetSaveDraft, resetFinalize]);

  const completeNavigation = async (path: string) => {
    const nextId = /^\/recordings\/([^/]+)\/slice(?:\?.*)?$/.exec(path)?.[1];
    if (!nextId || !scope) {
      navigate(path);
      return;
    }
    const nextRecordingId = decodeURIComponent(nextId);
    const generation = ++navigationGeneration.current;
    clock.pause();
    setPendingNavigation(null);
    setSwitchingPath(path);
    try {
      // Keep the current workspace mounted until the next recording's data is
      // ready. A failed video authorization remains a local media-panel error.
      await Promise.all([
        queryClient.fetchQuery({
          queryKey: ["continuous-recording", scopeKey, nextRecordingId],
          queryFn: ({ signal }) => gateway.detail(scope, nextRecordingId, signal),
          staleTime: 5_000,
          retry: false,
        }),
        queryClient.fetchQuery({
          queryKey: ["continuous-recording-video-sources", scopeKey, nextRecordingId],
          queryFn: ({ signal }) => gateway.videoSources(scope, nextRecordingId, signal),
          staleTime: 5 * 60_000,
          retry: false,
        }).catch(() => undefined),
      ]);
      if (navigationGeneration.current === generation) navigate(path);
    } catch (error) {
      if (navigationGeneration.current !== generation) return;
      showToast({
        title: "切换录制失败",
        message: pageError(error, "当前录制和修改已保留，请重试。"),
        tone: "error",
      });
    } finally {
      if (navigationGeneration.current === generation) setSwitchingPath(null);
    }
  };

  const navigateFromRecording = (path: string) => {
    if (saveDraft.isPending || finalize.isPending || switchingPath) return;
    if (!dirty) {
      void completeNavigation(path);
      return;
    }
    setPendingNavigation(path);
  };
  const leaveToList = () => navigateFromRecording("/recordings");

  if (scope === null) {
    return (
      <StandardPageScaffold
        header={{ title: "录制切片" }}
        state={<PageState state="forbidden" title="请先选择项目与区域" />}
      />
    );
  }
  if (detail.isPending) {
    return (
      <StandardPageScaffold
        header={{ title: "录制切片" }}
        state={
          <PageState state="loading" layout="workbench" label="切片工作台" />
        }
      />
    );
  }
  if (detail.isError || !recording) {
    return (
      <StandardPageScaffold
        header={{
          title: "录制切片",
          breadcrumbs: [
            { key: "recordings", label: "录制切片", to: "/recordings" },
            { key: "recording", label: "录制详情" },
          ],
        }}
        state={
          <PageState
            state="error"
            title="录制加载失败"
            description={pageError(detail.error, "无法读取该录制。")}
            onRetry={() => void detail.refetch()}
          />
        }
      />
    );
  }

  if (recording.ingest_mode === "WHOLE_RECORDING" && !previewOnly) {
    return <RecordingSliceTarget recording={recording} gateway={gateway} scope={scope} />;
  }

  const finalizeAllowed =
    !readOnly &&
    durationNs >= minimumDurationNs &&
    (canReuse || issues.length === 0) &&
    revision?.authoring_mode !== "MODEL" &&
    !saveDraft.isPending;
  const needsHumanReview = revision?.authoring_mode === "MODEL";
  const timelineTracks = buildEpisodeTimelineTracks(slices).map((track) => ({
    ...track,
    segments: track.segments?.map((segment) => ({
      ...segment,
      editing: readOnly
        ? undefined
        : {
            selected: selectedId === segment.id,
            onSelect: () => setSelectedId(segment.id),
            onChange: (startNs: string, endNs: string) =>
              updateSlices(
                slices.map((slice) =>
                  slice.episodeId === segment.id
                    ? {
                        ...slice,
                        startNs: Number(startNs),
                        endNs: Number(endNs),
                      }
                    : slice,
                ),
              ),
            onDelete: () => deleteSlice(segment.id),
          },
    })),
  }));

  return (
    <div
      className={styles.recordingWorkspace}
      data-navigator-collapsed={navigatorCollapsed}
      aria-busy={switchingPath !== null}
      tabIndex={0}
      onKeyDown={handleKeyboard}
      aria-label="录制切片工作台"
    >
      <RecordingNavigator
        gateway={gateway}
        scope={scope}
        scopeKey={scopeKey}
        recording={recording}
        collapsed={navigatorCollapsed}
        onToggle={onNavigatorToggle}
        filter={recordingFilter}
        onFilterChange={onRecordingFilterChange}
        disabled={saveDraft.isPending || finalize.isPending || switchingPath !== null}
        onSelect={(id) => {
          if (id !== recordingId)
            navigateFromRecording(
              previewOnly ? recordingPreviewPath(id) : `/recordings/${encodeURIComponent(id)}/slice`,
            );
        }}
      />
      <div className={styles.workbenchPage}>
        {switchingPath && (
          <div className={styles.switchingNotice} role="status">
            正在切换录制…
          </div>
        )}
        <SynchronizedEpisodeWorkbench
          inert={switchingPath !== null}
          jointAngleStream={rawJointStream}
          adapter={{
            mode: "episode-slicing",
            id: `recording-slicing-${recording.recording_id}`,
            title: previewOnly ? "原始数据预览" : "录制切片",
            description: `${recordingFileName(recording)} · ${formatDuration(durationNs)} · ${recording.video_asset_count} 路相机 · ${recordingRobotName(recording)} · 任务 ${recordingTaskNumber(recording)}`,
            readOnly,
            clock,
            cameraStreams: visibleCameraStreams,
            ...(robotScene ? { robotScene } : {}),
            ...(robotSceneUnavailableReason
              ? { robotSceneUnavailableReason }
              : {}),
            collectionItems: [],
            findings: [],
            timelineTracks: [...diagnostic.tracks, ...timelineTracks],
            ...(selectedSlice
              ? {
                  timelineSelection: {
                    startNs: String(selectedSlice.startNs),
                    endNs: String(selectedSlice.endNs),
                    label: selectedSlice.title || selectedSlice.episodeId,
                  },
                }
              : {}),
            actions: [],
            onTimeRangeSelect: readOnly ? undefined : applyTimelineRange,
            onTimeRangeCreate: readOnly
              ? undefined
              : (start, end) => applyTimelineRange(start, end, true),
            ...(sources.isError
              ? {
                  banner: {
                    label: "视频源",
                    title: "原视频暂时无法播放",
                    description: pageError(
                      sources.error,
                      "请检查录制格式，或刷新短期授权地址。",
                    ),
                    tone: "error" as const,
                  },
                }
              : revision?.authoring_mode === "MODEL"
                ? {
                    banner: {
                      label: "待人工检查",
                      title: "当前是大模型切片建议",
                      description: "请逐条核对边界；人工保存后才可提交成片。",
                      tone: "warning" as const,
                    },
                  }
                : undefined),
          }}
          slots={{
            workspaceToolbar: () => (
              <div className={styles.sharedWorkbenchToolbar}>
                {diagnostic.panel}
                <div className={styles.headerIdentity}>
                  <Button
                    type="text"
                    icon={<ArrowLeft size={17} />}
                    onClick={leaveToList}
                    aria-label="返回录制列表"
                  />
                  <div>
                    <nav aria-label="面包屑">
                      <Link
                        to="/recordings"
                        onClick={(event) => {
                          event.preventDefault();
                          leaveToList();
                        }}
                      >
                        录制切片
                      </Link>
                      <span>/</span>
                      <span
                        aria-current="page"
                        title={recordingFileName(recording)}
                      >
                        {recording.source_file_name ?? recordingFileName(recording)}
                      </span>
                    </nav>
                    <p>
                      {cameraStreams.length
                        ? "视频、关节角、时间轴与 URDF 使用同一录制时钟。"
                        : "按声明的关节状态时钟切片；曲线保留缺失区间，原始文件可追溯。"}
                    </p>
                  </div>
                </div>
                <div className={styles.headerActions}>
                  {capabilities.has("upload.read") && (
                    <Button onClick={() => setOriginalFilesOpen(true)}>
                      原始文件
                    </Button>
                  )}
                  {previewOnly && scope && report && code && recording.quality_summary?.report_id !== "recording_qc_" + report && <ProblemProcessingButton key={report} scope={scope}
                    recordingId={recordingId} digest={report} canManage={capabilities.has("upload.manage")}
                    canReadDataset={capabilities.has("dataset.read")} />}
                  {previewOnly ? <Tag>只读预览</Tag> : (
                    <>
                      {dirty ? (
                        <Tag color="warning">有未保存修改</Tag>
                      ) : (
                        <Tag color="default">
                          {recording.current_revision
                            ? `已保存 r${recording.current_revision}`
                            : "尚未保存"}
                        </Tag>
                      )}
                      <Button
                        icon={<Save size={16} />}
                        disabled={
                          readOnly || finalize.isPending || issues.length > 0
                        }
                        loading={saveDraft.isPending}
                        onClick={() => saveDraft.mutate()}
                      >
                        {needsHumanReview ? "确认并保存人工草稿" : "保存草稿"}
                      </Button>
                      <Tooltip
                        title={
                          !finalizeAllowed
                            ? "请先确认模型建议并修复边界问题"
                            : undefined
                        }
                      >
                        <Button
                          type="primary"
                          icon={<CheckCircle2 size={16} />}
                          disabled={!finalizeAllowed}
                          loading={finalize.isPending}
                          onClick={() => {
                            if (canReuse) {
                              finalize.mutate();
                              return;
                            }
                            modal.confirm({
                              title: slices.length
                                ? `生成 ${slices.length} 条 Episode？`
                                : "将完整录制生成为 1 条 Episode？",
                              content:
                                "无需填写任务标签。将保存切片区间并生成 Episode；提交后区间锁定，原始录制保留。",
                              okText: "确认生成",
                              cancelText: "继续编辑",
                              onOk: () => finalize.mutateAsync(),
                            });
                          }}
                        >
                          {canReuse ? "沿用上次切片并继续入库" : "提交成片"}
                        </Button>
                      </Tooltip>
                    </>
                  )}
                </div>
                {recording.status === "QC_FAILED" && recording.quality_summary && detail.data && scope ? (
                  <RecordingQualityReview key={recording.recording_id + recording.quality_summary.report_id} scope={scope} detail={detail.data} />
                ) : qualityLabel ? (
                  <Alert
                    type={recording.status === "QC_FAILED" || recording.status === "QC_ERROR" ? "error" : "info"}
                    showIcon
                    title={qualityLabel}
                    description={
                      <>
                        上传完成后自动检查整段录制，通过后才能切片。
                        {recording.quality_summary?.finding_codes?.length ? (
                          <div>检查结果：{recording.quality_summary.finding_codes.map(
                            (code) => qualityRuleLabels[code] ?? qualityReasonLabels[code] ?? code,
                          ).join("、")}</div>
                        ) : null}
                        {recording.quality_error_code ? <div>执行错误：{
                          qualityReasonLabels[recording.quality_error_code] ?? recording.quality_error_code
                        }</div> : null}
                      </>
                    }
                    action={canManage && gateway.retryQuality &&
                      ["QC_FAILED", "QC_ERROR"].includes(recording.status) ? (
                        <Button size="small" loading={retryQuality.isPending} onClick={() => retryQuality.mutate()}>
                          重新质检
                        </Button>
                      ) : undefined}
                  />
                ) : !previewOnly && recording.status === "SLICED" && !finalizedNoticeClosed ? (
                  <div className={styles.finalizedNotice} role="status">
                    <CheckCircle2 size={15} aria-hidden="true" />
                    <span>{revision?.reused_from ? "已沿用上次确认的切片" : "切片已最终提交"}</span>
                    <span className={styles.finalizedNoticeDetail}>
                      · 已生成 Episode，区间只读
                    </span>
                    <Button
                      type="text"
                      size="small"
                      aria-label="关闭提交提示"
                      icon={<X size={14} />}
                      onClick={() => setFinalizedNoticeClosed(true)}
                    />
                  </div>
                ) : recording.status !== "SLICED" && !canManage ? (
                  <Alert
                    type="info"
                    showIcon
                    message="当前为只读模式"
                    description="需要数据上传管理或标注编辑权限才能修改并提交切片。"
                  />
                ) : null}
              </div>
            ),
            mediaHeader: () => (
              <CameraViewToolbar
                view={cameraView}
                cameras={cameraStreams.map((stream) => ({
                  id: stream.id,
                  label: stream.displayName,
                }))}
                visibleStreams={visibleCameraStreams}
                onViewChange={setCameraView}
              >
                {sources.isFetching ? <span>正在授权视频…</span> : null}
              </CameraViewToolbar>
            ),
            timelineTools: () => previewOnly ? null : (
              <>
                <div className={styles.sharedTimelineTools}>
                  <div className={styles.markControls}>
                    <span className={styles.episodeSummary}>
                      <Scissors size={15} aria-hidden="true" />
                      <strong>Episode</strong>
                      <Tag>{slices.length}</Tag>
                    </span>
                    <Button
                      size="small"
                      disabled={readOnly}
                      onClick={() => {
                        setSelectedId(null);
                        setMarkInNs(null);
                      }}
                    >
                      新增 Episode
                    </Button>
                    <Button
                      size="small"
                      disabled={readOnly}
                      onClick={() => setMarkInNs(Number(clock.currentNs()))}
                    >
                      设为入点 <kbd>I</kbd>
                    </Button>
                    <Button
                      size="small"
                      type="primary"
                      icon={<Plus size={16} />}
                      disabled={readOnly}
                      onClick={addSlice}
                    >
                      {markInNs === null ? "开始标记" : "设为出点并添加"}{" "}
                      <kbd>O</kbd>
                    </Button>
                    {markInNs !== null ? (
                      <span>
                        入点 {formatTimecode(markInNs)}{" "}
                        <Button
                          size="small"
                          type="link"
                          onClick={() => setMarkInNs(null)}
                        >
                          取消
                        </Button>
                      </span>
                    ) : null}
                  </div>

                  <Button
                    size="small"
                    icon={<Split size={14} />}
                    disabled={readOnly || !selectedId}
                    onClick={splitSelected}
                  >
                    播放头拆分
                  </Button>
                  <StatusTag
                    status={
                      issues.length ? "INVALID" : dirty ? "DIRTY" : "VALID"
                    }
                    label={
                      issues.length
                        ? `${issues.length} 个边界问题`
                        : dirty
                          ? "待保存"
                          : "边界有效"
                    }
                    tone={
                      issues.length ? "danger" : dirty ? "warning" : "success"
                    }
                  />
                  <Tooltip title="拖拽创建或调整 Episode；I 设入点，O 设出点并添加，空格播放或暂停">
                    <Button
                      size="small"
                      type="text"
                      aria-label="切片快捷键"
                      icon={<Keyboard size={16} />}
                    />
                  </Tooltip>
                </div>
                <EpisodeSliceList
                  slices={slices}
                  selectedId={selectedId}
                  readOnly={readOnly}
                  durationNs={durationNs}
                  minimumDurationNs={minimumDurationNs}
                  issues={issues}
                  hasVideo={cameraStreams.length > 0}
                  onSelect={(slice) => {
                    setSelectedId(slice.episodeId);
                    seek(slice.startNs);
                  }}
                  onChange={updateSlices}
                  onDelete={deleteSlice}
                  onPreview={(slice) => {
                    clock.pause();
                    if (cameraStreams.length) setPreviewSlice(slice);
                    else seek(slice.startNs);
                  }}
                />
              </>
            ),
          }}
        />
      </div>
      {previewSlice && (
        <EpisodePreview
          slice={previewSlice}
          streams={cameraStreams}
          onClose={() => setPreviewSlice(null)}
        />
      )}
      <Modal
        title="当前录制有未保存的切片修改"
        open={pendingNavigation !== null}
        closable={!saveDraft.isPending}
        keyboard={!saveDraft.isPending}
        mask={{ closable: false }}
        onCancel={() => {
          if (!saveDraft.isPending) setPendingNavigation(null);
        }}
        footer={
          <>
            <Button
              danger
              disabled={saveDraft.isPending}
              onClick={() => {
                if (pendingNavigation) void completeNavigation(pendingNavigation);
              }}
            >
              放弃修改并切换
            </Button>
            <Button
              disabled={saveDraft.isPending}
              onClick={() => setPendingNavigation(null)}
            >
              继续编辑
            </Button>
            <Button
              type="primary"
              loading={saveDraft.isPending}
              disabled={issues.length > 0 || saveDraft.isPending}
              onClick={() =>
                saveDraft.mutate(undefined, {
                  onSuccess: () => {
                    if (pendingNavigation) void completeNavigation(pendingNavigation);
                  },
                })
              }
            >
              保存草稿并切换
            </Button>
          </>
        }
      >
        <p>
          {issues.length > 0
            ? "当前切片边界有问题，请返回修复后保存，或放弃本次修改再切换。"
            : "保存草稿后切换，可以稍后回来继续编辑。"}
        </p>
        {saveDraft.isError && (
          <Alert type="error" title="保存失败，仍停留在当前录制，修改已保留" />
        )}
      </Modal>
      <Drawer
        title="原始文件"
        size="large"
        styles={{ wrapper: { maxWidth: "100vw" } }}
        open={originalFilesOpen}
        onClose={() => setOriginalFilesOpen(false)}
        destroyOnHidden
      >
        {originalFilesOpen && scope && capabilities.has("upload.read") && (
          <div onKeyDown={(event) => event.stopPropagation()}>
            <Suspense fallback={<p>加载原始文件…</p>}>
              <DatasetSourceFiles
                key={scopeKey + recordingId}
                scope={scope}
                recordingId={recordingId}
              />
            </Suspense>
          </div>
        )}
      </Drawer>
    </div>
  );
}

export default function RecordingSegmentationPageEntry({
  gateway = recordingGateway,
  capabilityOverride,
}: Readonly<PageProps>) {
  const { recordingId } = useParams<{ recordingId: string }>();
  const entryScope = useShellStore((state) => state.scope);
  const [navigatorCollapsed, setNavigatorCollapsed] = useState(false);
  const [recordingFilter, setRecordingFilter] = useState<RecordingFilter>({
    search: "",
    sameTask: true,
    stage: "all",
  });
  return recordingId ? (
    <RecordingSegmentationPage
      key={`${entryScope?.organizationId}:${entryScope?.projectId}:${entryScope?.regionCode}`}
      gateway={gateway}
      recordingId={recordingId}
      capabilityOverride={capabilityOverride}
      recordingFilter={recordingFilter}
      onRecordingFilterChange={setRecordingFilter}
      navigatorCollapsed={navigatorCollapsed}
      onNavigatorToggle={() => setNavigatorCollapsed((value) => !value)}
    />
  ) : (
    <RecordingListPage gateway={gateway} capabilityOverride={capabilityOverride} />
  );
}
