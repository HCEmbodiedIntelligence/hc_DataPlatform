import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import { HelpCircle } from "lucide-react";
import type {
  CSSProperties,
  JSX,
  KeyboardEvent as ReactKeyboardEvent,
} from "react";
import type { PlaybackClock } from "../../model/playback/PlaybackClock";
import { memo } from "react";
import {
  directSeek,
  formatElapsedNs,
  type ViewerTimelineSegment,
  type ViewerTimelineSelection,
  type ViewerTimelineTrack,
  type ViewerTimelineVariant,
} from "../../model/playback/viewer-workbench-types";
import { clampNs, timelinePercent } from "./timeline-helpers";
import { useTimelineRangeController } from "./useTimelineRangeController";
import {
  TimelineContextMenu,
  TimelineScreenReaderSummary,
  TimelineTrackList,
} from "./SharedSignalTimelineTracks";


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
  const {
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
  } = useTimelineRangeController({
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
  });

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
          <TimelineTrackList
            tracks={tracks}
            tracksRef={tracksRef}
            dragRef={dragRef}
            suppressClickRef={suppressClickRef}
            preview={preview}
            boundsStart={boundsStart}
            boundsEnd={boundsEnd}
            initialCurrent={initialCurrent}
            disabled={disabled}
            clock={clock}
            onBeginDrag={beginDrag}
            onDeleteKey={handleDeleteKey}
            onOpenContextMenu={setContextMenu}
          />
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
          <TimelineScreenReaderSummary
            label={label}
            tracks={tracks}
            boundsStart={boundsStart}
          />
        </div>
      </div>
      <footer className="viewer-timeline__hint">
        {hasEditableSegments
          ? "点击 Tag 从起点同步播放 · 拖动 Tag 色条或两端调整区间 · 右击 / Delete 删除"
          : variant === "signals"
            ? `${hasPlaybackSegments ? "点击 Tag 从起点同步播放 · " : ""}方向键微调 0.10s · Home / End 跳转边界 · 只有一条视频播放时间轴`
            : "拖拽空白处新建区间 · 拖动两侧手柄调整入点/出点 · 拖动选区中部整体移动"}
      </footer>
      <TimelineContextMenu
        contextMenu={contextMenu}
        menuSegment={menuSegment}
        menuRef={menuRef}
        onClose={() => setContextMenu(null)}
        onDeleteSegment={deleteSegment}
        onDeleteKey={handleDeleteKey}
      />
    </section>
  );
}

export const SharedSignalTimeline = memo(SharedSignalTimelineInner);
