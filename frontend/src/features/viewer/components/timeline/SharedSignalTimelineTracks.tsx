import { createPortal } from "react-dom";
import type {
  KeyboardEvent as ReactKeyboardEvent,
  MutableRefObject,
  PointerEvent as ReactPointerEvent,
  RefObject,
} from "react";
import type { PlaybackClock } from "../../model/playback/PlaybackClock";
import {
  formatElapsedNs,
  type ViewerTimelineSegment,
  type ViewerTimelineSelection,
  type ViewerTimelineTrack,
} from "../../model/playback/viewer-workbench-types";
import {
  timelinePercent,
  type TimelineDragState,
} from "./timeline-helpers";

interface TimelineTrackListProps {
  tracks: readonly ViewerTimelineTrack[];
  tracksRef: RefObject<HTMLDivElement | null>;
  dragRef: MutableRefObject<TimelineDragState | null>;
  suppressClickRef: MutableRefObject<string | null>;
  preview: ViewerTimelineSelection | null;
  boundsStart: bigint;
  boundsEnd: bigint;
  initialCurrent: bigint;
  disabled: boolean;
  clock: PlaybackClock;
  onBeginDrag: (
    mode: "create" | "start" | "end" | "move",
    event: ReactPointerEvent<HTMLElement>,
    segment?: ViewerTimelineSegment,
  ) => void;
  onDeleteKey: (
    event: ReactKeyboardEvent<HTMLElement>,
    segment: ViewerTimelineSegment,
  ) => void;
  onOpenContextMenu: (menu: {
    id: string;
    x: number;
    y: number;
    trigger: HTMLButtonElement;
  }) => void;
}

export function TimelineTrackList({
  tracks,
  tracksRef,
  dragRef,
  suppressClickRef,
  preview,
  boundsStart,
  boundsEnd,
  initialCurrent,
  disabled,
  clock,
  onBeginDrag,
  onDeleteKey,
  onOpenContextMenu,
}: TimelineTrackListProps) {
  if (!tracks.length) return null;
  return (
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
                const left = timelinePercent(segmentStart, boundsStart, boundsEnd);
                const isPoint = !segment.endNs;
                const isCurrent =
                  initialCurrent >= segmentStart && initialCurrent < segmentEnd;
                const width = isPoint
                  ? 0
                  : Math.max(
                      0.25,
                      timelinePercent(segmentEnd, boundsStart, boundsEnd) - left,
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
                      onBeginDrag(
                        edge === "start" || edge === "end" ? edge : "move",
                        event,
                        segment,
                      );
                    }}
                    onKeyDown={(event) => onDeleteKey(event, segment)}
                    onContextMenu={(event) => {
                      if (!segment.editing || disabled) return;
                      event.preventDefault();
                      segment.editing.onSelect();
                      const box = event.currentTarget.getBoundingClientRect();
                      onOpenContextMenu({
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
  );
}

export function TimelineScreenReaderSummary({
  label,
  tracks,
  boundsStart,
}: {
  label: string;
  tracks: readonly ViewerTimelineTrack[];
  boundsStart: bigint;
}) {
  return (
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
  );
}

export function TimelineContextMenu({
  contextMenu,
  menuSegment,
  menuRef,
  onClose,
  onDeleteSegment,
  onDeleteKey,
}: {
  contextMenu: { id: string; x: number; y: number; trigger: HTMLButtonElement } | null;
  menuSegment?: ViewerTimelineSegment;
  menuRef: RefObject<HTMLDivElement | null>;
  onClose: () => void;
  onDeleteSegment: (segment: ViewerTimelineSegment) => void;
  onDeleteKey: (
    event: ReactKeyboardEvent<HTMLElement>,
    segment: ViewerTimelineSegment,
  ) => void;
}) {
  if (!contextMenu || !menuSegment?.editing) return null;
  return createPortal(
    <div
      ref={menuRef}
      className="viewer-tag-menu"
      role="menu"
      aria-label="Tag 操作"
      style={{
        left: Math.max(8, Math.min(contextMenu.x, window.innerWidth - 184)),
        top: Math.max(8, Math.min(contextMenu.y, window.innerHeight - 56)),
      }}
      onKeyDown={(event) => {
        if (event.key === "Escape") {
          event.preventDefault();
          event.stopPropagation();
          onClose();
          contextMenu.trigger.focus({ preventScroll: true });
        } else onDeleteKey(event, menuSegment);
      }}
    >
      <button
        type="button"
        role="menuitem"
        onClick={() => onDeleteSegment(menuSegment)}
      >
        删除 Tag <kbd>Del</kbd>
      </button>
    </div>,
    document.body,
  );
}
