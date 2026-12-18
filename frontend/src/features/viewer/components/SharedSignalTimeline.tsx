import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import { createPortal } from "react-dom";
import { HelpCircle } from "lucide-react";
import type {
  CSSProperties,
  JSX,
  KeyboardEvent as ReactKeyboardEvent,
  PointerEvent as ReactPointerEvent,
} from "react";
import type { PlaybackClock } from "../model/PlaybackClock";
import { memo } from "react";
import {
  directSeek,
  formatElapsedNs,
  type ViewerTimelineSegment,
  type ViewerTimelineSelection,
  type ViewerTimelineTrack,
  type ViewerTimelineVariant,
} from "../model/viewer-workbench-types";

type TimelineDragMode = "create" | "start" | "end" | "move";

interface TimelineDragState {
  pointerId: number;
  mode: TimelineDragMode;
  originClientX: number;
  originNs: bigint;
  initialStart: bigint;
  initialEnd: bigint;
  moved: boolean;
  segmentId?: string;
  rect?: { left: number; width: number };
  originPlayheadNs: string;
}

function clampNs(value: bigint, low: bigint, high: bigint): bigint {
  return value < low ? low : value > high ? high : value;
}

function timelinePercent(value: bigint, start: bigint, end: bigint): number {
  const clamped = clampNs(value, start, end);
  return Number(((clamped - start) * 100_000n) / (end - start)) / 1000;
}


function SharedSignalTimelineInner({
  clock,
  disabled = false,
  label = "共享视频时间轴与信号轨道",
  onRangeSelect,
  onRangeCreate,
  selection,
  tracks = [],
  variant = "filmstrip",
}: {
  clock: PlaybackClock;
  disabled?: boolean;
  label?: string;
  onRangeSelect?: (start: string, end: string) => void;
  onRangeCreate?: (start: string, end: string) => void;
  selection?: ViewerTimelineSelection;
  tracks?: readonly ViewerTimelineTrack[];
  variant?: ViewerTimelineVariant;
}): JSX.Element {
  const boundsStart = BigInt(clock.startNs);
  const boundsEnd = BigInt(clock.endNs);
  const duration = boundsEnd - boundsStart;
  const initialCurrent = BigInt(clock.currentNs());
  const filmstripRef = useRef<HTMLDivElement>(null);
  const playheadRef = useRef<HTMLDivElement>(null);
  const sharedPlayheadRef = useRef<HTMLDivElement>(null);
  const readoutRef = useRef<HTMLElement>(null);
  const tracksRef = useRef<HTMLDivElement>(null);
  const timelineRef = useRef<HTMLElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const suppressClickRef = useRef<string | null>(null);
  const [contextMenu, setContextMenu] = useState<{
    id: string;
    x: number;
    y: number;
    trigger: HTMLButtonElement;
  } | null>(null);
  const dragRef = useRef<TimelineDragState | null>(null);
  const scrubRef = useRef<{ pointerId: number; originNs: string } | null>(null);
  const [dragging, setDragging] = useState<TimelineDragMode | null>(null);
  const [zoom, setZoom] = useState(1);
  const normalizeSelection = useCallback(
    (next?: ViewerTimelineSelection): ViewerTimelineSelection | null => {
      if (!next) return null;
      const start = clampNs(BigInt(next.startNs), boundsStart, boundsEnd - 1n);
      const end = clampNs(BigInt(next.endNs), start + 1n, boundsEnd);
      return {
        startNs: start.toString(),
        endNs: end.toString(),
        ...(next.label ? { label: next.label } : {}),
      };
    },
    [boundsEnd, boundsStart],
  );
  const [preview, setPreviewState] = useState<ViewerTimelineSelection | null>(
    () => normalizeSelection(selection),
  );
  const previewRef = useRef<ViewerTimelineSelection | null>(preview);
  const rangeEditing = Boolean(onRangeSelect) && !disabled;
  const hasPlaybackSegments = tracks.some((track) =>
    track.segments.some((segment) => segment.activatePlayback),
  );
  const menuSegment =
    contextMenu && !disabled
      ? tracks
          .flatMap((track) => track.segments)
          .find((segment) => segment.id === contextMenu.id && segment.editing)
      : undefined;
  const hasEditableSegments =
    !disabled &&
    tracks.some((track) => track.segments.some((segment) => segment.editing));

  const drawWithinSelection = hasEditableSegments && Boolean(onRangeCreate);

  const deleteSegment = (segment: ViewerTimelineSegment) => {
    if (disabled || !segment.editing) return;
    segment.editing.onDelete();
    setContextMenu(null);
    timelineRef.current?.focus({ preventScroll: true });
  };
  const handleDeleteKey = (
    event: ReactKeyboardEvent,
    segment: ViewerTimelineSegment,
  ) => {
    if (
      event.key !== "Delete" ||
      event.repeat ||
      event.ctrlKey ||
      event.altKey ||
      event.metaKey ||
      disabled ||
      !segment.editing
    )
      return;
    event.preventDefault();
    event.stopPropagation();
    deleteSegment(segment);
  };

  useEffect(() => {
    if (!contextMenu) return;
    menuRef.current?.querySelector("button")?.focus({ preventScroll: true });
    const dismiss = (event: PointerEvent) => {
      if (!menuRef.current?.contains(event.target as Node))
        setContextMenu(null);
    };
    const closeOnScroll = () => setContextMenu(null);
    document.addEventListener("pointerdown", dismiss);
    window.addEventListener("scroll", closeOnScroll, true);
    return () => {
      document.removeEventListener("pointerdown", dismiss);
      window.removeEventListener("scroll", closeOnScroll, true);
    };
  }, [contextMenu]);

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

  useLayoutEffect(() => {
    const syncPlayhead = (ns: string) => {
      const value = BigInt(ns);
      const pct = timelinePercent(value, boundsStart, boundsEnd);
      const formatted = formatElapsedNs(value, boundsStart);
      if (readoutRef.current) readoutRef.current.textContent = formatted;
      if (playheadRef.current) playheadRef.current.style.left = `${pct}%`;
      if (sharedPlayheadRef.current)
        sharedPlayheadRef.current.style.left = `${pct}%`;
      if (filmstripRef.current) {
        filmstripRef.current.setAttribute("aria-valuenow", String(pct));
        filmstripRef.current.setAttribute("aria-valuetext", formatted);
      }
      if (tracksRef.current) {
        for (const el of tracksRef.current.querySelectorAll<HTMLElement>("[data-start-ns][data-end-ns]")) {
          const segStart = BigInt(el.dataset.startNs!);
          const segEnd = BigInt(el.dataset.endNs!);
          if (value >= segStart && value < segEnd)
            el.setAttribute("aria-current", "time");
          else el.removeAttribute("aria-current");
        }
      }
    };
    return clock.subscribe(syncPlayhead);
  }, [boundsEnd, boundsStart, clock]);

  const selectionStyle: CSSProperties | undefined = preview
    ? {
        left: `${timelinePercent(BigInt(preview.startNs), boundsStart, boundsEnd)}%`,
        width: `${Math.max(0.15, timelinePercent(BigInt(preview.endNs), boundsStart, boundsEnd) - timelinePercent(BigInt(preview.startNs), boundsStart, boundsEnd))}%`,
      }
    : undefined;
  const playheadStyle: CSSProperties = {
    left: `${timelinePercent(initialCurrent, boundsStart, boundsEnd)}%`,
  };

  return (
    <section
      ref={timelineRef}
      tabIndex={-1}
      className="viewer-timeline"
      aria-label={label}
      data-dragging={dragging ?? undefined}
      data-variant={variant}
      onPointerMove={updateDrag}
      onPointerUp={finishDrag}
      onPointerCancel={cancelDrag}
      onLostPointerCapture={() => {
        if (dragRef.current || scrubRef.current) cancelDrag();
      }}
      onKeyDown={(event) => {
        if (event.key === "Escape" && (dragRef.current || scrubRef.current)) {
          event.preventDefault();
          event.stopPropagation();
          cancelDrag();
        }
      }}
    >
      <header className="viewer-timeline__toolbar">
        <div className="viewer-timeline__readout">
          <strong ref={readoutRef}>{formatElapsedNs(initialCurrent, boundsStart)}</strong>
          <span>
            {preview
              ? `选区 ${formatElapsedNs(BigInt(preview.endNs) - BigInt(preview.startNs), 0n)}`
              : variant === "signals"
                ? "全部相机、关节、动作与质检共享此光标"
                : rangeEditing
                  ? "拖拽画面条创建标注区间"
                  : "拖动时间轴调整播放位置"}
          </span>
        </div>
        <div className="viewer-timeline__tools" aria-label="时间轴工具">
          {onRangeSelect && (
            <>
              <button
                type="button"
                disabled={!rangeEditing}
                onClick={() => setBoundaryAtPlayhead("start")}
              >
                设为入点
              </button>
              <button
                type="button"
                disabled={!rangeEditing}
                onClick={() => setBoundaryAtPlayhead("end")}
              >
                设为出点
              </button>
              <span className="viewer-timeline__divider" aria-hidden="true" />
            </>
          )}
          <button
            type="button"
            aria-label="缩小时间轴"
            disabled={zoom === 1}
            onClick={() => setZoom((value) => Math.max(1, value / 2))}
          >
            −
          </button>
          <output aria-label="时间轴缩放">{zoom}x</output>
          <button
            type="button"
            aria-label="放大时间轴"
            disabled={zoom === 8}
            onClick={() => setZoom((value) => Math.min(8, value * 2))}
          >
            ＋
          </button>
          <button
            type="button"
            className="viewer-timeline__help"
            aria-label="时间轴快捷键说明"
            title={
              hasEditableSegments
                ? "快捷键：空格 播放/暂停 · J/L ±1.00s · ←/→ ±0.10s · Home/End 首尾 · 右击或 Delete 删除选中 Tag"
                : variant === "signals"
                  ? "快捷键：空格 播放/暂停 · J/L ±1.00s · ←/→ ±0.10s · Home/End 跳转边界 · 只有一条共享播放时间轴"
                  : "快捷键：空格 播放/暂停 · ←/→ ±0.10s · 拖拽空白新建区间，拖动两端手柄调边界"
            }
          >
            <HelpCircle aria-hidden="true" size={14} />
          </button>
        </div>
      </header>
      <div className="viewer-timeline__viewport">
        <div
          className="viewer-timeline__surface"
          style={{ width: `${zoom * 100}%` }}
        >
          <div className="viewer-timeline__ruler" aria-hidden="true">
            {Array.from({ length: 11 }, (_, index) => {
              const at = boundsStart + (duration * BigInt(index)) / 10n;
              return (
                <span key={index} style={{ left: `${index * 10}%` }}>
                  {formatElapsedNs(at, boundsStart)}
                </span>
              );
            })}
          </div>
          <div
            ref={filmstripRef}
            className={
              variant === "signals"
                ? "viewer-timeline__filmstrip viewer-timeline__filmstrip--signals"
                : "viewer-timeline__filmstrip"
            }
            role="slider"
            tabIndex={0}
            aria-label={
              variant === "signals"
                ? "共享播放位置"
                : rangeEditing
                  ? "播放位置；拖拽可创建标注区间"
                  : "播放位置"
            }
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={timelinePercent(initialCurrent, boundsStart, boundsEnd)}
            aria-valuetext={formatElapsedNs(initialCurrent, boundsStart)}
            onKeyDown={(event) => {
              if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
                event.preventDefault();
                directSeek(
                  clock,
                  event.key === "ArrowLeft" ? -100_000_000n : 100_000_000n,
                );
              } else if (event.key === "Home" || event.key === "End") {
                event.preventDefault();
                clock.seek(
                  event.key === "Home"
                    ? clock.startNs
                    : (boundsEnd - 1n).toString(),
                );
              }
            }}
            onPointerDown={(event) => {
              if (rangeEditing) beginDrag("create", event);
              else if (event.button === 0) {
                event.preventDefault();
                event.currentTarget.focus({ preventScroll: true });
                scrubRef.current = {
                  pointerId: event.pointerId,
                  originNs: clock.currentNs(),
                };
                clock.pause();
                event.currentTarget.setPointerCapture(event.pointerId);
                clock.seek(
                  clampNs(
                    nsFromClientX(event.clientX),
                    boundsStart,
                    boundsEnd - 1n,
                  ).toString(),
                );
              }
            }}
          >
            {variant === "filmstrip" ? (
              <div className="viewer-timeline__frames" aria-hidden="true">
                {Array.from({ length: 16 }, (_, index) => (
                  <span key={index} />
                ))}
              </div>
            ) : (
              <span
                className="viewer-timeline__scrub-line"
                aria-hidden="true"
              />
            )}
            {preview && selectionStyle ? (
              <div
                className="viewer-timeline__selection"
                style={selectionStyle}
              >
                <button
                  type="button"
                  className="viewer-timeline__handle viewer-timeline__handle--start"
                  aria-label={`标注开始 ${formatElapsedNs(BigInt(preview.startNs), boundsStart)}`}
                  aria-valuetext={formatElapsedNs(
                    BigInt(preview.startNs),
                    boundsStart,
                  )}
                  disabled={!rangeEditing}
                  onKeyDown={(event) => adjustBoundary("start", event)}
                  onPointerDown={(event) => beginDrag("start", event)}
                >
                  <span aria-hidden="true" />
                </button>
                <button
                  type="button"
                  className="viewer-timeline__selection-body"
                  disabled={!rangeEditing}
                  data-draw-range={drawWithinSelection || undefined}
                  aria-label={drawWithinSelection ? "拖选新 Tag 区间" : "拖动整个标注区间"}
                  onPointerDown={(event) =>
                    beginDrag(drawWithinSelection ? "create" : "move", event)
                  }
                >
                  {preview.label || "当前标注"}
                </button>
                <button
                  type="button"
                  className="viewer-timeline__handle viewer-timeline__handle--end"
                  aria-label={`标注结束 ${formatElapsedNs(BigInt(preview.endNs), boundsStart)}`}
                  aria-valuetext={formatElapsedNs(
                    BigInt(preview.endNs),
                    boundsStart,
                  )}
                  disabled={!rangeEditing}
                  onKeyDown={(event) => adjustBoundary("end", event)}
                  onPointerDown={(event) => beginDrag("end", event)}
                >
                  <span aria-hidden="true" />
                </button>
              </div>
            ) : null}
            <div
              ref={playheadRef}
              className="viewer-timeline__playhead"
              style={playheadStyle}
              aria-hidden="true"
            >
              <span />
            </div>
          </div>
          {tracks.length ? (
            <div ref={tracksRef} className="viewer-timeline__tracks" aria-label="同步信号轨道">
              {tracks.map((track) => (
                <div
                  className="viewer-timeline__track"
                  data-level={track.level}
                  key={track.id}
                >
                  <strong
                    title={track.label}
                    style={{
                      paddingLeft: `${10 + Math.min(track.level ?? 0, 3) * 8}px`,
                    }}
                  >
                    <span>{track.label}</span>
                  </strong>
                  <div>
                    {track.segments.length ? (
                      track.segments.map((segment) => {
                        const displayed =
                          dragRef.current?.segmentId === segment.id && preview
                            ? preview
                            : segment;
                        const segmentStart = BigInt(displayed.startNs);
                        const segmentEnd = displayed.endNs
                          ? BigInt(displayed.endNs)
                          : segmentStart + 1n;
                        const left = timelinePercent(
                          segmentStart,
                          boundsStart,
                          boundsEnd,
                        );
                        const isPoint = !segment.endNs;
                        const isCurrent =
                          initialCurrent >= segmentStart &&
                          initialCurrent < segmentEnd;
                        const width = isPoint
                          ? 0
                          : Math.max(
                              0.25,
                              timelinePercent(
                                segmentEnd,
                                boundsStart,
                                boundsEnd,
                              ) - left,
                            );
                        const className = isPoint
                          ? "viewer-timeline__segment viewer-timeline__segment--point"
                          : "viewer-timeline__segment";
                        const style = {
                          left: `${left}%`,
                          ...(isPoint ? {} : { width: `${width}%` }),
                        };
                        const content = (
                          <>
                            {isPoint ? <i aria-hidden="true" /> : null}
                            {segment.label}
                          </>
                        );
                        return segment.activatePlayback ? (
                          <button
                            aria-current={isCurrent ? "time" : undefined}
                            aria-pressed={segment.editing?.selected}
                            aria-label={`从“${segment.label}”起点同步播放全部视频和关节数据`}
                            key={segment.id}
                            className={className}
                            data-tone={segment.tone}
                            data-editable={
                              Boolean(segment.editing && !disabled) || undefined
                            }
                            data-segment-id={segment.id}
                            data-start-ns={segmentStart.toString()}
                            data-end-ns={segmentEnd.toString()}
                            aria-keyshortcuts={
                              segment.editing && !disabled ? "Delete" : undefined
                            }
                            style={style}
                            title={
                              segment.editing && !disabled
                                ? `${segment.label}：拖动移动区间，拖动两端调整边界，右击或按 Delete 删除`
                                : `从“${segment.label}”起点同步播放全部视频和关节数据`
                            }
                            type="button"
                            onClick={() => {
                              if (suppressClickRef.current === segment.id) {
                                suppressClickRef.current = null;
                                return;
                              }
                              if (!disabled) segment.editing?.onSelect();
                              clock.seek(segment.startNs);
                              clock.play();
                            }}
                            onPointerDown={(event) => {
                              if (!segment.editing || disabled) return;
                              const edge = (
                                event.target as HTMLElement
                              ).closest<HTMLElement>("[data-tag-edge]")?.dataset
                                .tagEdge;
                              beginDrag(
                                edge === "start" || edge === "end"
                                  ? edge
                                  : "move",
                                event,
                                segment,
                              );
                            }}
                            onKeyDown={(event) => handleDeleteKey(event, segment)}
                            onContextMenu={(event) => {
                              if (!segment.editing || disabled) return;
                              event.preventDefault();
                              segment.editing.onSelect();
                              const box =
                                event.currentTarget.getBoundingClientRect();
                              setContextMenu({
                                id: segment.id,
                                x: event.clientX || box.left,
                                y: event.clientY || box.bottom,
                                trigger: event.currentTarget,
                              });
                            }}
                          >
                            {content}
                            {segment.editing && !disabled ? (
                              <>
                                <span
                                  className="viewer-timeline__segment-grip"
                                  data-tag-edge="start"
                                  aria-hidden="true"
                                />
                                <span
                                  className="viewer-timeline__segment-grip"
                                  data-tag-edge="end"
                                  aria-hidden="true"
                                />
                              </>
                            ) : null}
                          </button>
                        ) : (
                          <span
                            key={segment.id}
                            className={className}
                            data-tone={segment.tone}
                            style={style}
                            title={segment.label}
                          >
                            {content}
                          </span>
                        );
                      })
                    ) : (
                      <em>当前时间范围无可用信号</em>
                    )}
                  </div>
                </div>
              ))}
            </div>
          ) : null}
          {variant === "signals" ? (
            <div className="viewer-timeline__cursor-layer" aria-hidden="true">
              <div
                ref={sharedPlayheadRef}
                className="viewer-timeline__shared-playhead"
                style={playheadStyle}
              >
                <span />
              </div>
            </div>
          ) : null}
          <table className="sr-only">
            <caption>{label}文字摘要</caption>
            <thead>
              <tr>
                <th scope="col">轨道</th>
                <th scope="col">区间与事件</th>
              </tr>
            </thead>
            <tbody>
              {tracks.map((track) => (
                <tr key={track.id}>
                  <th scope="row">{track.label}</th>
                  <td>
                    {track.segments.length
                      ? track.segments
                          .map(
                            (segment) =>
                              `${segment.label} ${formatElapsedNs(BigInt(segment.startNs), boundsStart)}${segment.endNs ? `–${formatElapsedNs(BigInt(segment.endNs), boundsStart)}` : ""}`,
                          )
                          .join("；")
                      : "当前时间范围无可用信号"}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
      <footer className="viewer-timeline__hint">
        {hasEditableSegments
          ? "点击 Tag 从起点同步播放 · 拖动 Tag 色条或两端调整区间 · 右击 / Delete 删除"
          : variant === "signals"
            ? `${hasPlaybackSegments ? "点击 Tag 从起点同步播放 · " : ""}方向键微调 0.10s · Home / End 跳转边界 · 只有一条视频播放时间轴`
            : "拖拽空白处新建区间 · 拖动两侧手柄调整入点/出点 · 拖动选区中部整体移动"}
      </footer>
      {contextMenu && menuSegment?.editing
        ? createPortal(
            <div
              ref={menuRef}
              className="viewer-tag-menu"
              role="menu"
              aria-label="Tag 操作"
              style={{
                left: Math.max(
                  8,
                  Math.min(contextMenu.x, window.innerWidth - 184),
                ),
                top: Math.max(
                  8,
                  Math.min(contextMenu.y, window.innerHeight - 56),
                ),
              }}
              onKeyDown={(event) => {
                if (event.key === "Escape") {
                  event.preventDefault();
                  event.stopPropagation();
                  setContextMenu(null);
                  contextMenu.trigger.focus({ preventScroll: true });
                } else handleDeleteKey(event, menuSegment);
              }}
            >
              <button
                type="button"
                role="menuitem"
                onClick={() => deleteSegment(menuSegment)}
              >
                删除 Tag <kbd>Del</kbd>
              </button>
            </div>,
            document.body,
          )
        : null}
    </section>
  );
}

export const SharedSignalTimeline = memo(SharedSignalTimelineInner);
