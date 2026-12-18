import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { App } from "antd";
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent as ReactKeyboardEvent,
} from "react";
import { useNavigate, useParams, useSearchParams } from "react-router-dom";
import { useProblemLocations } from "../../features/quality/ProblemLocations";
import {
  CameraViewToolbar,
  formatCameraDisplayName,
  isDepthStream,
  selectCameraStreams,
  SynchronizedEpisodeWorkbench,
} from "../../features/viewer";
import { selectRobotActionTopic } from "../../features/viewer/model/robot-action-stream";
import { useEpisodeRobotScene } from "../../features/viewer/model/use-episode-robot-scene";
import { usePlaybackClock } from "../../features/viewer/model/use-playback-clock";
import { useCapabilities } from "../../shared/auth/use-capabilities";
import { recordingPreviewPath } from "../../shared/routing/navigation-routes";
import { useShellStore } from "../../shared/scope/shell-store";
import { StandardPageScaffold } from "../../shared/ui/layout/StandardPageScaffold";
import { PageState } from "../../shared/ui/state/PageState";
import { useToast } from "../../shared/ui/ToastProvider";
import {
  recordingGateway,
  type RecordingGateway,
  type RecordingScope,
} from "./api";
import { EpisodeSliceList } from "./EpisodeSliceList";
import {
  formatDuration,
  fromServerSlices,
  nextEpisodeId,
  toSliceInputs,
  validateSlices,
  type EditableSlice,
} from "./model";
import {
  recordingFileName,
  recordingRobotName,
  recordingTaskNumber,
} from "./presentation";
import { recordingQualityLabel } from "./quality";
import { buildRecordingJointAngleStream } from "./raw-joint-angle-stream";
import { RecordingSliceTarget } from "./RecordingIngestProgress";
import { RecordingListPage } from "./RecordingListPage";
import { RecordingNavigator, type RecordingFilter } from "./RecordingNavigator";
import {
  durationOf,
  pageError,
  type RecordingPageProps,
  useRecordingScope,
} from "./recording-helpers";
import { SegmentationModals } from "./SegmentationModals";
import {
  SegmentationHeaderToolbar,
  SegmentationTimelineControls,
} from "./SegmentationToolbar";
import styles from "./styles.module.css";
import {
  buildEpisodeTimelineTracks,
  buildRecordingCameraStreams,
} from "./workbench-adapter";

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
      ["PENDING_QC", "QC_RUNNING"].includes(query.state.data?.data.status ?? "")
        ? 3_000
        : false,
    staleTime: 5_000,
  });

  const [episodeSearch] = useSearchParams();
  const previewOnly = episodeSearch.get("view") === "preview";
  const loadRawRecording =
    detail.data?.data.schema_version === "continuous-recording/v2" &&
    (previewOnly || detail.data.data.ingest_mode !== "WHOLE_RECORDING");
  const uploadId = detail.data?.data.recording_upload_id;

  const actionTopic = useQuery({
    queryKey: ["recording-action-topic", scopeKey, uploadId],
    enabled: Boolean(scope && loadRawRecording && uploadId),
    queryFn: async ({ signal }) =>
      selectRobotActionTopic(
        await gateway.sensorTopics(scope!, uploadId!, signal),
      ),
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
  const [cameraView, setCameraView] = useState("__all__");
  const [showDepth, setShowDepth] = useState(false);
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
    mutationFn: () =>
      gateway.retryQuality!(
        scope as RecordingScope,
        recordingId,
        crypto.randomUUID(),
      ),
    onSuccess: (result) => {
      queryClient.setQueryData(detailKey, result);
      void queryClient.invalidateQueries({
        queryKey: ["continuous-recordings", scopeKey],
      });
    },
    onError: (error) =>
      showToast({
        tone: "error",
        title: "重新质检失败",
        message: pageError(error, "请刷新后重试。"),
      }),
  });

  const revision = detail.data?.current_slice_revision ?? null;
  const previousSlices = detail.data?.reusable_slices;
  const canReuse = !!previousSlices && !revision && !dirty;
  const durationNs = recording ? durationOf(recording) : 0;
  const clock = usePlaybackClock(
    "0",
    String(Math.max(1, durationNs)),
    recordingId,
  );
  const currentReport =
    recording?.status === "QC_FAILED"
      ? recording.quality_summary?.report_id.match(
          /^recording_qc_([0-9a-f]{64})$/,
        )?.[1]
      : undefined;
  const requestedReport = episodeSearch.get("report");
  const report = requestedReport ?? currentReport;
  const code = requestedReport
    ? episodeSearch.get("finding")
    : recording?.quality_summary?.finding_codes?.includes(
          "MCAP_INTERIOR_ACTION_MISSING",
        )
      ? "MCAP_INTERIOR_ACTION_MISSING"
      : detail.data?.quality_evidence?.findings?.[0]?.code;
  const diagnostic = useProblemLocations(
    scope,
    previewOnly && report && code ? { report, code, recordingId } : undefined,
    clock,
  );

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
    () =>
      loadRawRecording && rawDurationNs && scope
        ? { gateway, scope, recordingId, durationNs: rawDurationNs }
        : null,
    [gateway, loadRawRecording, rawDurationNs, recordingId, scope],
  );
  const rawJointStream = useMemo(
    () => rawInput && buildRecordingJointAngleStream(rawInput),
    [rawInput],
  );
  const rawActionStream = useMemo(
    () =>
      rawInput && actionTopic.data
        ? buildRecordingJointAngleStream({
            ...rawInput,
            actionTopic: actionTopic.data,
          })
        : null,
    [rawInput, actionTopic.data],
  );
  const { robotScene, robotSceneUnavailableReason: sceneReason } =
    useEpisodeRobotScene(recording?.robot_id ?? null, rawActionStream, scope);
  const robotSceneUnavailableReason =
    loadRawRecording && actionTopic.isError
      ? "录制动作通道配置读取失败。"
      : loadRawRecording && actionTopic.isPending
        ? "正在读取录制动作通道…"
        : sceneReason;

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
  const hasDepthCameras = useMemo(
    () => cameraStreams.some(isDepthStream),
    [cameraStreams],
  );
  const visibleCameraStreams = useMemo(
    () => selectCameraStreams(cameraStreams, cameraView, clock, { showDepth }),
    [cameraStreams, cameraView, clock, showDepth],
  );
  const selectedSlice = slices.find((slice) => slice.episodeId === selectedId);

  useEffect(() => {
    const changedRecording = initializedRecordingId.current !== recordingId;
    if (
      !recording ||
      (!changedRecording &&
        initializedEtag.current === recording.etag &&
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
    const initial = fromServerSlices(
      revision?.slices ?? previousSlices?.slices ?? [],
      previousSlices ? [] : defaults,
    );
    if (
      !revision &&
      !previousSlices &&
      !readOnly &&
      defaults.length &&
      durationNs > 0
    ) {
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
        : (initial.find((slice) => slice.episodeId === episodeSearch.get("episode"))
            ?.episodeId ??
          initial[0]?.episodeId ??
          null),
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
  }, [
    recording,
    recordingId,
    revision,
    previousSlices,
    readOnly,
    durationNs,
    episodeSearch,
  ]);

  useEffect(() => () => {
    navigationGeneration.current += 1;
  }, [recordingId]);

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
      const ordered = next.toSorted((left, right) => left.startNs - right.startNs);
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

  const applySavedRevision = (
    nextRecording: NonNullable<typeof recording>,
    nextRevision: NonNullable<typeof revision>,
    selectFirst: boolean,
  ) => {
    initializedEtag.current = nextRecording.etag;
    setSlices(fromServerSlices(nextRevision.slices));
    if (selectFirst) {
      setSelectedId(nextRevision.slices[0]?.episode_id ?? null);
    }
    setDirty(false);
    queryClient.setQueryData(detailKey, {
      data: nextRecording,
      current_slice_revision: nextRevision,
    });
  };

  const invalidateRecordingQueries = () => {
    void queryClient.invalidateQueries({
      queryKey: ["continuous-recordings", scopeKey],
    });
    void queryClient.invalidateQueries({
      queryKey: ["continuous-recording-processing", scopeKey, recordingId],
    });
  };

  const saveDraft = useMutation({
    mutationFn: () =>
      gateway.saveDraft(
        scope as RecordingScope,
        recordingId,
        { slices: toSliceInputs(slices) },
        recording?.etag ?? "",
      ),
    onSuccess: (result) => {
      applySavedRevision(result.recording, result.revision, false);
      invalidateRecordingQueries();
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
        return gateway.finalize(
          scope as RecordingScope,
          recordingId,
          0,
          recording!.etag,
        );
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
        current = saved;
        applySavedRevision(saved.recording, saved.revision, true);
      }
      return gateway.finalize(
        scope as RecordingScope,
        recordingId,
        current.revision!.revision,
        current.recording.etag,
      );
    },
    onSuccess: (result) => {
      applySavedRevision(result.recording, result.revision, true);
      invalidateRecordingQueries();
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
      await Promise.all([
        queryClient.fetchQuery({
          queryKey: ["continuous-recording", scopeKey, nextRecordingId],
          queryFn: ({ signal }) => gateway.detail(scope, nextRecordingId, signal),
          staleTime: 5_000,
          retry: false,
        }),
        queryClient
          .fetchQuery({
            queryKey: [
              "continuous-recording-video-sources",
              scopeKey,
              nextRecordingId,
            ],
            queryFn: ({ signal }) =>
              gateway.videoSources(scope, nextRecordingId, signal),
            staleTime: 5 * 60_000,
            retry: false,
          })
          .catch(() => undefined),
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
    return (
      <RecordingSliceTarget
        recording={recording}
        gateway={gateway}
        scope={scope}
      />
    );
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
              previewOnly
                ? recordingPreviewPath(id)
                : `/recordings/${encodeURIComponent(id)}/slice`,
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
              <SegmentationHeaderToolbar
                scope={scope}
                recordingId={recordingId}
                recording={recording}
                detailData={detail.data}
                revision={revision}
                previewOnly={previewOnly}
                hasCameraStreams={cameraStreams.length > 0}
                canReadUpload={capabilities.has("upload.read")}
                canManage={canManage}
                canReadDataset={capabilities.has("dataset.read")}
                dirty={dirty}
                readOnly={readOnly}
                issuesCount={issues.length}
                needsHumanReview={needsHumanReview}
                finalizeAllowed={finalizeAllowed}
                canReuse={canReuse}
                slicesCount={slices.length}
                qualityLabel={qualityLabel}
                report={report}
                code={code}
                finalizedNoticeClosed={finalizedNoticeClosed}
                savePending={saveDraft.isPending}
                finalizePending={finalize.isPending}
                retryPending={retryQuality.isPending}
                hasRetryQuality={Boolean(gateway.retryQuality)}
                diagnosticPanel={diagnostic.panel}
                onLeaveToList={leaveToList}
                onOpenOriginalFiles={() => setOriginalFilesOpen(true)}
                onSaveDraft={() => saveDraft.mutate()}
                onFinalizeConfirm={(slicesCount) => {
                  if (canReuse) {
                    finalize.mutate();
                    return;
                  }
                  modal.confirm({
                    title: slicesCount
                      ? `生成 ${slicesCount} 条 Episode？`
                      : "将完整录制生成为 1 条 Episode？",
                    content:
                      "无需填写任务标签。将保存切片区间并生成 Episode；提交后区间锁定，原始录制保留。",
                    okText: "确认生成",
                    cancelText: "继续编辑",
                    onOk: () => finalize.mutateAsync(),
                  });
                }}
                onRetryQuality={() => retryQuality.mutate()}
                onCloseFinalizedNotice={() => setFinalizedNoticeClosed(true)}
              />
            ),
            mediaHeader: () => (
              <CameraViewToolbar
                view={cameraView}
                cameras={cameraStreams.map((stream) => ({
                  id: stream.id,
                  label: formatCameraDisplayName(stream),
                }))}
                visibleStreams={visibleCameraStreams}
                onViewChange={setCameraView}
                hasDepthCameras={hasDepthCameras}
                showDepth={showDepth}
                onShowDepthChange={setShowDepth}
              >
                {sources.isFetching ? <span>正在授权视频…</span> : null}
              </CameraViewToolbar>
            ),
            timelineTools: () =>
              previewOnly ? null : (
                <>
                  <SegmentationTimelineControls
                    slicesCount={slices.length}
                    selectedId={selectedId}
                    readOnly={readOnly}
                    dirty={dirty}
                    issuesCount={issues.length}
                    markInNs={markInNs}
                    onNewSliceMode={() => {
                      setSelectedId(null);
                      setMarkInNs(null);
                    }}
                    onSetMarkIn={() => setMarkInNs(Number(clock.currentNs()))}
                    onAddSlice={addSlice}
                    onClearMarkIn={() => setMarkInNs(null)}
                    onSplitSelected={splitSelected}
                  />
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

      <SegmentationModals
        previewSlice={previewSlice}
        cameraStreams={cameraStreams}
        onClosePreview={() => setPreviewSlice(null)}
        pendingNavigation={pendingNavigation}
        savePending={saveDraft.isPending}
        saveError={saveDraft.isError}
        issuesCount={issues.length}
        onDiscardAndNavigate={(path) => void completeNavigation(path)}
        onCancelNavigation={() => setPendingNavigation(null)}
        onSaveAndNavigate={(path) =>
          saveDraft.mutate(undefined, {
            onSuccess: () => void completeNavigation(path),
          })
        }
        originalFilesOpen={originalFilesOpen}
        onCloseOriginalFiles={() => setOriginalFilesOpen(false)}
        canReadUpload={capabilities.has("upload.read")}
        scope={scope}
        scopeKey={scopeKey}
        recordingId={recordingId}
      />
    </div>
  );
}

export default function RecordingSegmentationPageEntry({
  gateway = recordingGateway,
  capabilityOverride,
}: Readonly<RecordingPageProps>) {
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
    <RecordingListPage
      gateway={gateway}
      capabilityOverride={capabilityOverride}
    />
  );
}
