import {
  useEffect,
  useRef,
  useState,
  type Dispatch,
  type KeyboardEvent as ReactKeyboardEvent,
  type MutableRefObject,
  type PointerEvent as ReactPointerEvent,
  type RefObject,
  type SetStateAction,
} from "react";
import type { PlaybackClock } from "../../model/playback/PlaybackClock";
import type {
  ViewerTimelineSegment,
  ViewerTimelineSelection,
  ViewerTimelineTrack,
} from "../../model/playback/viewer-workbench-types";
import {
  clampNs,
  type TimelineDragMode,
  type TimelineDragState,
} from "./timeline-helpers";

export function useTimelineRangeController({
  clock,
  boundsStart,
  boundsEnd,
  duration,
  disabled,
  rangeEditing,
  selection,
  tracks,
  filmstripRef,
  preview,
  previewRef,
  setPreviewState,
  suppressClickRef,
  setContextMenu,
  onRangeSelect,
  onRangeCreate,
  normalizeSelection,
}: {
  clock: PlaybackClock;
  boundsStart: bigint;
  boundsEnd: bigint;
  duration: bigint;
  disabled: boolean;
  rangeEditing: boolean;
  selection?: ViewerTimelineSelection;
  tracks: readonly ViewerTimelineTrack[];
  filmstripRef: RefObject<HTMLDivElement | null>;
  preview: ViewerTimelineSelection | null;
  previewRef: MutableRefObject<ViewerTimelineSelection | null>;
  setPreviewState: Dispatch<SetStateAction<ViewerTimelineSelection | null>>;
  suppressClickRef: MutableRefObject<string | null>;
  setContextMenu: Dispatch<
    SetStateAction<{
      id: string;
      x: number;
      y: number;
      trigger: HTMLButtonElement;
    } | null>
  >;
  onRangeSelect?: (start: string, end: string) => void;
  onRangeCreate?: (start: string, end: string) => void;
  normalizeSelection: (next?: ViewerTimelineSelection) => ViewerTimelineSelection | null;
}) {
  const dragRef = useRef<TimelineDragState | null>(null);
  const scrubRef = useRef<{ pointerId: number; originNs: string } | null>(null);
  const [dragging, setDragging] = useState<TimelineDragMode | null>(null);

  const setPreview = (next: ViewerTimelineSelection | null) => {
    previewRef.current = next;
    setPreviewState(next);
  };

  useEffect(() => {
    if (dragRef.current) return;
    const next = normalizeSelection(selection);
    previewRef.current = next;
    setPreviewState(next);
  }, [normalizeSelection, selection]);

  const nsFromClientX = (clientX: number): bigint => {
    const rect =
      dragRef.current?.rect ?? filmstripRef.current?.getBoundingClientRect();
    if (!rect || rect.width <= 0) return boundsStart;
    const scaled = BigInt(
      Math.max(
        0,
        Math.min(
          1_000_000,
          Math.round(((clientX - rect.left) / rect.width) * 1_000_000),
        ),
      ),
    );
    return boundsStart + (duration * scaled) / 1_000_000n;
  };

  const commitRange = (next: ViewerTimelineSelection | null) => {
    if (!next || !onRangeSelect || disabled) return;
    onRangeSelect(next.startNs, next.endNs);
  };

  const beginDrag = (
    mode: TimelineDragMode,
    event: ReactPointerEvent<HTMLElement>,
    segment?: ViewerTimelineSegment,
  ) => {
    if (
      disabled ||
      event.button !== 0 ||
      (segment ? !segment.editing : !rangeEditing)
    )
      return;
    const active = segment?.endNs
      ? { startNs: segment.startNs, endNs: segment.endNs, label: segment.label }
      : previewRef.current;
    if (mode !== "create" && !active) return;
    event.preventDefault();
    event.stopPropagation();
    event.currentTarget.focus({ preventScroll: true });
    suppressClickRef.current = null;
    setContextMenu(null);
    const originPlayheadNs = clock.currentNs();
    segment?.editing?.onSelect();
    clock.pause();
    event.currentTarget.setPointerCapture(event.pointerId);
    const rect = segment
      ? event.currentTarget.parentElement?.getBoundingClientRect()
      : undefined;
    const point =
      rect && rect.width > 0
        ? clampNs(
            boundsStart +
              (duration *
                BigInt(
                  Math.round(
                    ((event.clientX - rect.left) / rect.width) * 1_000_000,
                  ),
                )) /
                1_000_000n,
            boundsStart,
            boundsEnd,
          )
        : nsFromClientX(event.clientX);
    dragRef.current = {
      pointerId: event.pointerId,
      mode,
      originClientX: event.clientX,
      originNs: point,
      initialStart: BigInt(active?.startNs ?? point),
      initialEnd: BigInt(
        active?.endNs ?? clampNs(point + 1n, boundsStart + 1n, boundsEnd),
      ),
      moved: false,
      originPlayheadNs,
      ...(segment ? { segmentId: segment.id } : {}),
      ...(rect ? { rect: { left: rect.left, width: rect.width } } : {}),
    };
    if (segment && active) setPreview(active);
    setDragging(mode);
  };

  const updateDrag = (event: ReactPointerEvent<HTMLElement>) => {
    if (scrubRef.current?.pointerId === event.pointerId) {
      clock.seek(
        clampNs(
          nsFromClientX(event.clientX),
          boundsStart,
          boundsEnd - 1n,
        ).toString(),
      );
      return;
    }
    const drag = dragRef.current;
    if (!drag || drag.pointerId !== event.pointerId) return;
    if (disabled) return;
    const point = nsFromClientX(event.clientX);
    if (Math.abs(event.clientX - drag.originClientX) >= 3) drag.moved = true;
    let start = drag.initialStart;
    let end = drag.initialEnd;
    if (drag.mode === "create") {
      start = point < drag.originNs ? point : drag.originNs;
      end = point < drag.originNs ? drag.originNs : point;
      if (end <= start) end = clampNs(start + 1n, start + 1n, boundsEnd);
    } else if (drag.mode === "start") {
      start = clampNs(point, boundsStart, drag.initialEnd - 1n);
    } else if (drag.mode === "end") {
      end = clampNs(point, drag.initialStart + 1n, boundsEnd);
    } else {
      const width = drag.initialEnd - drag.initialStart;
      const delta = point - drag.originNs;
      start = drag.initialStart + delta;
      end = drag.initialEnd + delta;
      if (start < boundsStart) {
        start = boundsStart;
        end = boundsStart + width;
      }
      if (end > boundsEnd) {
        end = boundsEnd;
        start = boundsEnd - width;
      }
    }
    setPreview({
      startNs: start.toString(),
      endNs: end.toString(),
      ...(selection?.label ? { label: selection.label } : {}),
    });
    clock.seek(
      clampNs(
        drag.mode === "start" ? start : drag.mode === "end" ? end - 1n : point,
        boundsStart,
        boundsEnd - 1n,
      ).toString(),
    );
  };

  const finishDrag = (event: ReactPointerEvent<HTMLElement>) => {
    if (scrubRef.current?.pointerId === event.pointerId) {
      updateDrag(event);
      scrubRef.current = null;
      return;
    }
    const drag = dragRef.current;
    if (!drag || drag.pointerId !== event.pointerId) return;
    if (disabled) {
      cancelDrag();
      return;
    }
    updateDrag(event);
    if (drag.segmentId) {
      const next = previewRef.current;
      const segment = tracks
        .flatMap((track) => track.segments)
        .find((candidate) => candidate.id === drag.segmentId);
      if (drag.moved && next) {
        suppressClickRef.current = drag.segmentId;
        segment?.editing?.onChange(next.startNs, next.endNs);
      } else setPreview(normalizeSelection(selection));
    } else if (drag.mode === "create" && !drag.moved) {
      const point = clampNs(
        nsFromClientX(event.clientX),
        boundsStart,
        boundsEnd - 1n,
      );
      clock.seek(point.toString());
      setPreview(normalizeSelection(selection));
    } else {
      const next = previewRef.current;
      if (next && drag.mode === "create" && onRangeCreate)
        onRangeCreate(next.startNs, next.endNs);
      else commitRange(next);
      if (next && drag.mode !== "move")
        clock.seek(
          drag.mode === "start"
            ? next.startNs
            : (BigInt(next.endNs) - 1n).toString(),
        );
    }
    dragRef.current = null;
    setDragging(null);
  };

  const cancelDrag = () => {
    if (scrubRef.current) clock.seek(scrubRef.current.originNs);
    scrubRef.current = null;
    if (dragRef.current) clock.seek(dragRef.current.originPlayheadNs);
    dragRef.current = null;
    setDragging(null);
    setPreview(normalizeSelection(selection));
  };

  const adjustBoundary = (
    boundary: "start" | "end",
    event: ReactKeyboardEvent<HTMLButtonElement>,
  ) => {
    if (
      !preview ||
      !rangeEditing ||
      !["ArrowLeft", "ArrowRight"].includes(event.key)
    )
      return;
    event.preventDefault();
    const baseStep = duration / 1000n > 1n ? duration / 1000n : 1n;
    const step = (event.shiftKey ? 10n : 1n) * baseStep;
    const direction = event.key === "ArrowLeft" ? -step : step;
    const start = BigInt(preview.startNs);
    const end = BigInt(preview.endNs);
    const next =
      boundary === "start"
        ? {
            ...preview,
            startNs: clampNs(
              start + direction,
              boundsStart,
              end - 1n,
            ).toString(),
          }
        : {
            ...preview,
            endNs: clampNs(end + direction, start + 1n, boundsEnd).toString(),
          };
    setPreview(next);
    commitRange(next);
    clock.pause();
    clock.seek(
      boundary === "start"
        ? next.startNs
        : (BigInt(next.endNs) - 1n).toString(),
    );
  };

  const setBoundaryAtPlayhead = (boundary: "start" | "end") => {
    if (!rangeEditing) return;
    const currentNs = clock.currentNs();
    const current = BigInt(currentNs);
    const fallbackWidth = duration / 20n > 0n ? duration / 20n : 1n;
    const existingStart = BigInt(preview?.startNs ?? currentNs);
    const existingEnd = BigInt(
      preview?.endNs ??
        clampNs(current + fallbackWidth, boundsStart + 1n, boundsEnd),
    );
    const next =
      boundary === "start"
        ? {
            startNs: clampNs(current, boundsStart, existingEnd - 1n).toString(),
            endNs: existingEnd.toString(),
            ...(selection?.label ? { label: selection.label } : {}),
          }
        : {
            startNs: existingStart.toString(),
            endNs: clampNs(
              current + 1n,
              existingStart + 1n,
              boundsEnd,
            ).toString(),
            ...(selection?.label ? { label: selection.label } : {}),
          };
    setPreview(next);
    commitRange(next);
  };


  return {
    dragRef,
    scrubRef,
    dragging,
    nsFromClientX,
    beginDrag,
    updateDrag,
    finishDrag,
    cancelDrag,
    adjustBoundary,
    setBoundaryAtPlayhead,
  };
}
