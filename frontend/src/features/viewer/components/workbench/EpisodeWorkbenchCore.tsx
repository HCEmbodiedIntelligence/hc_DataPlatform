import {
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import type {
  JSX,
  KeyboardEvent as ReactKeyboardEvent,
} from "react";
import {
  Pause,
  Play,
  StepBack,
  StepForward,
} from "lucide-react";
import type { PlaybackClock } from "../../model/playback/PlaybackClock";
import { useClockText } from "../../model/playback/PlaybackClock";
import { resolveViewerComposition } from "../../ViewerCompositionResolver";
import type { RobotSceneCoreProps } from "../scene/RobotSceneCore";
import { RegisteredViewerPanel } from "../registered/RegisteredViewerPanel";
import { defaultViewerRendererCatalog } from "../../renderers/builtin-renderers";
import type { ViewerRendererCatalog } from "../../renderer-catalog";
import type {
  DomainError,
  OverlayRenderer,
  StreamDescriptor,
} from "../../types";
import {
  directSeek,
  formatElapsedNs,
  type ViewerPanelRenderContext,
  type ViewerPanelRenderer,
  type ViewerTimelineSegment,
  type ViewerTimelineSelection,
  type ViewerTimelineTrack,
  type ViewerTimelineVariant,
} from "../../model/playback/viewer-workbench-types";
import { StreamPanel, ViewerRobotPosePanel } from "../timeline/ViewerStreamPanel";
import { ViewerJointAngleCurvePanel } from "../timeline/ViewerJointAngleCurvePanel";
import { SharedSignalTimeline } from "../timeline/SharedSignalTimeline";
import "./EpisodeWorkbenchCore.css";

export interface EpisodeWorkbenchCoreProps {
  episodeId: string;
  datasetId: string;
  versionId: string;
  clock: PlaybackClock;
  mode: "readonly" | "annotate" | "cleaning";
  streams: readonly StreamDescriptor[];
  robotScene?: RobotSceneCoreProps & {
    readonly title?: string;
    readonly canonicalPath?: string;
    readonly sourceDescription?: string;
  };
  overlays?: readonly OverlayRenderer[];
  onTimeRangeSelect?: (startNs: string, endNs: string) => void;
  onTimeRangeCreate?: (startNs: string, endNs: string) => void;
  timelineSelection?: ViewerTimelineSelection;
  timelineTracks?: readonly ViewerTimelineTrack[];
  timelineDisabled?: boolean;
  timelineVariant?: ViewerTimelineVariant;
  timelineLabel?: string;
  renderPanel?: ViewerPanelRenderer;
  rendererCatalog?: ViewerRendererCatalog;
  onResourceError?: (
    e: DomainError,
    scope: "video" | "curve" | "pointcloud" | "scene3d",
  ) => void;
}


function ClockReadout({ clock }: { clock: PlaybackClock }): JSX.Element {
  const current = useClockText(clock);
  return (
    <output
      aria-live="off"
      data-testid="viewer-clock-text"
      title={formatElapsedNs(BigInt(current), BigInt(clock.startNs))}
    >
      {formatElapsedNs(BigInt(current), BigInt(clock.startNs))}
      <span aria-hidden="true">
        {" "}
        / {formatElapsedNs(BigInt(clock.endNs) - BigInt(clock.startNs), 0n)}
      </span>
    </output>
  );
}

export function ViewerPlaybackControls({
  clock,
}: {
  clock: PlaybackClock;
}): JSX.Element {
  const onKeyDown = (event: ReactKeyboardEvent<HTMLDivElement>) => {
    if (
      event.target instanceof HTMLInputElement ||
      event.target instanceof HTMLTextAreaElement
    )
      return;
    const commands: Readonly<Record<string, () => void>> = {
      " ": () => (clock.isPlaying() ? clock.pause() : clock.play()),
      k: () => clock.pause(),
      j: () => directSeek(clock, -1_000_000_000n),
      l: () => directSeek(clock, 1_000_000_000n),
      ArrowLeft: () => directSeek(clock, -100_000_000n),
      ArrowRight: () => directSeek(clock, 100_000_000n),
      Home: () => clock.seek(clock.startNs),
      End: () => clock.seek((BigInt(clock.endNs) - 1n).toString()),
    };
    const command = commands[event.key];
    if (command) {
      event.preventDefault();
      command();
    }
  };
  return (
    <div
      className="viewer-playback-controls"
      aria-label="播放控制；空格播放或暂停，J/L 前后跳转 1.00s"
      onKeyDown={onKeyDown}
      tabIndex={0}
    >
      <button type="button" onClick={() => clock.play()} aria-label="播放">
        <Play aria-hidden="true" size={15} />
      </button>
      <button type="button" onClick={() => clock.pause()} aria-label="暂停">
        <Pause aria-hidden="true" size={15} />
      </button>
      <button
        type="button"
        onClick={() => directSeek(clock, -100_000_000n)}
        aria-label="后退 0.10s"
      >
        <StepBack aria-hidden="true" size={15} />
      </button>
      <button
        type="button"
        onClick={() => directSeek(clock, 100_000_000n)}
        aria-label="前进 0.10s"
      >
        <StepForward aria-hidden="true" size={15} />
      </button>
      <ClockReadout clock={clock} />
      {[0.5, 1, 2].map((rate) => (
        <button type="button" key={rate} onClick={() => clock.setRate(rate)}>
          {rate}x
        </button>
      ))}
    </div>
  );
}


function OverlayHost({
  renderer,
  clock,
}: {
  renderer: OverlayRenderer;
  clock: PlaybackClock;
}): JSX.Element {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!ref.current) return;
    const controller = new AbortController();
    const mounted = renderer.mount({
      container: ref.current,
      clock,
      signal: controller.signal,
    });
    return () => {
      controller.abort();
      if (typeof mounted === "function") mounted();
      else mounted?.dispose();
    };
  }, [clock, renderer]);
  return (
    <div
      ref={ref}
      className="viewer-overlay"
      data-overlay-id={renderer.id}
      aria-label={renderer.label}
    />
  );
}


export interface ViewerMediaSurfaceProps {
  readonly clock: PlaybackClock;
  readonly streams: readonly StreamDescriptor[];
  readonly robotScene?: EpisodeWorkbenchCoreProps["robotScene"];
  readonly robotSceneUnavailableReason?: string;
  readonly overlays?: readonly OverlayRenderer[];
  readonly renderPanel?: ViewerPanelRenderer;
  readonly rendererCatalog?: ViewerRendererCatalog;
  readonly onResourceError?: EpisodeWorkbenchCoreProps["onResourceError"];
  readonly emptyMessage?: string;
}

export function ViewerMediaSurface({
  clock,
  emptyMessage = "数据清单中未发现相机。关节、动作与质检轨道仍可独立诊断。",
  onResourceError,
  overlays,
  renderPanel,
  rendererCatalog = defaultViewerRendererCatalog,
  robotScene,
  robotSceneUnavailableReason,
  streams,
}: ViewerMediaSurfaceProps): JSX.Element {
  const composition = useMemo(
    () => resolveViewerComposition(streams, rendererCatalog),
    [streams, rendererCatalog],
  );
  const byId = useMemo(
    () => new Map(streams.map((stream) => [stream.id, stream])),
    [streams],
  );
  const [expandedPanelId, setExpandedPanelId] = useState<string | null>(null);
  const effectiveExpandedPanelId =
    composition.panels.some((panel) => panel.panelId === expandedPanelId)
      ? expandedPanelId
      : null;
  useEffect(() => {
    if (!effectiveExpandedPanelId) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") setExpandedPanelId(null);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [effectiveExpandedPanelId]);
  const hasRobotPanel = Boolean(robotScene || robotSceneUnavailableReason);
  const panelCount =
    composition.panels.length +
    (hasRobotPanel ? 1 : 0) +
    (composition.panels.length === 0 ? 1 : 0);
  const cameraCount = composition.panels.length;
  const cameraLayout =
    cameraCount === 0
      ? "empty"
      : cameraCount === 1
        ? "single"
        : cameraCount === 2
          ? "pair"
          : cameraCount === 3
            ? "triple"
            : cameraCount === 4
              ? "quad"
              : cameraCount <= 6
                ? "hex"
                : "many";

  return (
    <section
      className="viewer-media-surface"
      aria-label="数据清单相机视图"
      data-panel-count={panelCount}
    >
      <div
        className="viewer-media-grid"
        data-camera-count={composition.panels.length}
        data-camera-layout={effectiveExpandedPanelId ? "single" : cameraLayout}
        tabIndex={0}
        onKeyDown={(event) => {
          if (event.key === "Escape" && effectiveExpandedPanelId) {
            event.preventDefault();
            setExpandedPanelId(null);
          }
        }}
      >
        {composition.panels.map((panel) => {
          const streamId = panel.streamIds[0];
          const stream = streamId ? byId.get(streamId) : undefined;
          if (!stream) return null;
          const registration = panel.renderer
            ? rendererCatalog.get(panel.renderer)
            : undefined;
          const defaultPanel =
            registration?.implementation.kind === "lazy" ? (
              <RegisteredViewerPanel
                clock={clock}
                onResourceError={onResourceError}
                panel={panel}
                stream={stream}
                registration={registration}
              />
            ) : (
              <StreamPanel
                clock={clock}
                onResourceError={onResourceError}
                panel={panel}
                stream={stream}
                expanded={effectiveExpandedPanelId === panel.panelId}
                onToggleExpand={() =>
                  setExpandedPanelId((current) =>
                    current === panel.panelId ? null : panel.panelId,
                  )
                }
              />
            );
          return (
            <div
              className="viewer-panel-slot"
              key={panel.panelId}
              data-hidden-by-expand={
                effectiveExpandedPanelId && effectiveExpandedPanelId !== panel.panelId
                  ? "true"
                  : undefined
              }
              data-single-expanded={
                effectiveExpandedPanelId === panel.panelId && composition.panels.length === 1
                  ? "true"
                  : undefined
              }
            >
              {renderPanel
                ? renderPanel({ panel, stream, clock, defaultPanel })
                : defaultPanel}
            </div>
          );
        })}
        {hasRobotPanel ? (
          <ViewerRobotPosePanel
            clock={clock}
            scene={robotScene}
            unavailableReason={robotSceneUnavailableReason}
          />
        ) : null}
        {composition.panels.length === 0 ? (
          <div className="viewer-media-empty" role="status">
            {emptyMessage}
          </div>
        ) : null}
      </div>
      {composition.diagnostics.map((diagnostic) => (
        <div role="alert" key={`${diagnostic.streamId}:${diagnostic.code}`}>
          {diagnostic.message}
        </div>
      ))}
      {overlays?.map((overlay) => (
        <OverlayHost key={overlay.id} renderer={overlay} clock={clock} />
      ))}
    </section>
  );
}

export function EpisodeWorkbenchCore(
  p: EpisodeWorkbenchCoreProps,
): JSX.Element {
  const composition = useMemo(
    () => resolveViewerComposition(p.streams, p.rendererCatalog),
    [p.streams, p.rendererCatalog],
  );
  const byId = useMemo(
    () => new Map(p.streams.map((stream) => [stream.id, stream])),
    [p.streams],
  );
  return (
    <section
      className="episode-workbench-core"
      data-mode={p.mode}
      data-episode-id={p.episodeId}
    >
      <h2 className="sr-only">Episode {p.episodeId} Viewer</h2>
      <ViewerMediaSurface
        clock={p.clock}
        onResourceError={p.onResourceError}
        overlays={p.overlays}
        renderPanel={p.renderPanel}
        rendererCatalog={p.rendererCatalog}
        robotScene={p.robotScene}
        streams={p.streams}
      />
      {composition.jointGroups.map((group) => {
        const stream = byId.get(group.streamId);
        return (
          <section
            key={group.streamId}
            className="viewer-axis-group"
            aria-labelledby={`${group.streamId}-axis-title`}
            data-axis-count={group.axes.length}
          >
            <header className="viewer-axis-group__header">
              <div className="viewer-axis-group__identity">
                <strong
                  id={`${group.streamId}-axis-title`}
                  className="viewer-axis-group__title"
                >
                  {group.title}
                </strong>
                {stream ? (
                  <code
                    className="viewer-axis-group__path"
                    title={stream.canonicalPath}
                  >
                    {stream.canonicalPath}
                  </code>
                ) : null}
              </div>
              <span className="viewer-axis-group__count">
                {group.axes.length} DOF
              </span>
            </header>
            <div
              className="viewer-axis-group__grid"
              role="list"
              aria-label={`${group.title}关节轴`}
            >
              {group.axes.map((axis, index) => (
                <div
                  key={axis.axisId}
                  className="viewer-axis-card"
                  role="listitem"
                  data-axis-id={axis.axisId}
                  data-mapping-status={axis.mappingStatus}
                  aria-label={`${axis.displayName}，单位 ${axis.unit}`}
                  title={[axis.sourceName, axis.mappedJointName]
                    .filter(Boolean)
                    .join(" · ")}
                >
                  <span className="viewer-axis-card__index" aria-hidden="true">
                    J{String(index + 1).padStart(2, "0")}
                  </span>
                  <strong className="viewer-axis-card__name">
                    {axis.displayName}
                  </strong>
                  <span className="viewer-axis-card__unit">{axis.unit}</span>
                </div>
              ))}
            </div>
          </section>
        );
      })}
      <ViewerPlaybackControls clock={p.clock} />
      <SharedSignalTimeline
        clock={p.clock}
        disabled={p.timelineDisabled}
        label={p.timelineLabel}
        selection={p.timelineSelection}
        tracks={p.timelineTracks}
        variant={p.timelineVariant}
        onRangeSelect={p.onTimeRangeSelect}
        onRangeCreate={p.onTimeRangeCreate}
      />
    </section>
  );
}

export type {
  ViewerPanelRenderContext,
  ViewerPanelRenderer,
  ViewerTimelineSegment,
  ViewerTimelineSelection,
  ViewerTimelineTrack,
  ViewerTimelineVariant,
};
export {
  formatElapsedNs,
  SharedSignalTimeline,
  ViewerJointAngleCurvePanel,
  ViewerRobotPosePanel,
};
