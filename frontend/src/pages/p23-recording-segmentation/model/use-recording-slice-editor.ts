import { useCallback, useEffect, useRef, useState } from "react";
import type { QueryClient, QueryKey } from "@tanstack/react-query";
import type { RecordingGateway } from "./api";
import {
  fromServerSlices,
  nextEpisodeId,
  validateSlices,
  type EditableSlice,
} from "./model";

type RecordingDetail = Awaited<ReturnType<RecordingGateway["detail"]>>;
type RecordingItem = RecordingDetail["data"];
type SliceRevision = RecordingDetail["current_slice_revision"];

export interface UseRecordingSliceEditorOptions {
  readonly recordingId: string;
  readonly recording: RecordingItem | undefined;
  readonly revision: SliceRevision | null;
  readonly previousSlices: RecordingDetail["reusable_slices"];
  readonly readOnly: boolean;
  readonly durationNs: number;
  readonly minimumDurationNs: number;
  readonly initialEpisodeId: string | null;
  readonly clock: {
    readonly currentNs: () => string;
    readonly seek: (valueNs: string) => void;
  };
  readonly queryClient: QueryClient;
  readonly detailKey: QueryKey;
  readonly showToast: (toast: {
    readonly title: string;
    readonly message: string;
    readonly tone: "info" | "warning" | "success" | "error";
  }) => void;
  readonly onRecordingChanged: () => void;
}

export function useRecordingSliceEditor({
  recordingId,
  recording,
  revision,
  previousSlices,
  readOnly,
  durationNs,
  minimumDurationNs,
  initialEpisodeId,
  clock,
  queryClient,
  detailKey,
  showToast,
  onRecordingChanged,
}: UseRecordingSliceEditorOptions) {
  const [slices, setSlices] = useState<EditableSlice[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(initialEpisodeId);
  const [markInNs, setMarkInNs] = useState<number | null>(null);
  const [dirty, setDirty] = useState(false);
  const initializedRecordingId = useRef<string | null>(null);
  const initializedEtag = useRef<string | null>(null);
  const initializedEditable = useRef(false);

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
      onRecordingChanged();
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
        : (initial.find((slice) => slice.episodeId === initialEpisodeId)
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
    initialEpisodeId,
    onRecordingChanged,
  ]);

  useEffect(() => () => {
    if (dirty) {
      globalThis.onbeforeunload = null;
    }
  }, [dirty]);

  useEffect(() => {
    if (!dirty) return;
    const warn = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = "";
    };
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

  const applySavedRevision = useCallback(
    (
      nextRecording: NonNullable<RecordingItem>,
      nextRevision: NonNullable<SliceRevision>,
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
    },
    [detailKey, queryClient],
  );

  return {
    slices,
    selectedId,
    setSelectedId,
    markInNs,
    setMarkInNs,
    dirty,
    seek,
    updateSlices,
    deleteSlice,
    addSlice,
    applyTimelineRange,
    splitSelected,
    applySavedRevision,
  };
}
