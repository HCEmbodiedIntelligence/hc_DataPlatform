import {
  useEffect,
  useRef,
  useState,
} from "react";
import type { JSX } from "react";
import {
  Bot,
  Maximize2,
  Minimize2,
  RotateCcw,
  VideoOff,
} from "lucide-react";
import type {
  PlaybackClock,
  PlaybackClockUpdate,
} from "../../model/playback/PlaybackClock";
import { RobotSceneCore } from "../scene/RobotSceneCore";
import { formatCameraDisplayName } from "../workbench/SynchronizedEpisodeWorkbench";
import { ViewerResourceRegistry } from "../../runtime/ViewerResourceRegistry";
import { usePanelVisibility } from "../../runtime/use-panel-visibility";
import { attachAuthorizedMedia } from "../../runtime/authorized-media";
import { isSignedResourceExpired } from "../../runtime/signed-resource";
import type {
  DomainError,
  StreamDescriptor,
  ViewerPanelSpec,
  ViewerResourceScope,
  ViewerWindowPayload,
} from "../../types";
import {
  drawViewerWindowCanvas,
  viewerWindowSummary,
} from "../../model/streams/viewer-window-canvas";
import { memo } from "react";
import { asDomainError, type ViewerPanelRenderer } from "../../model/playback/viewer-workbench-types";
import type { EpisodeWorkbenchCoreProps } from "../workbench/EpisodeWorkbenchCore";

function mediaScope(kind: ViewerPanelSpec["kind"]): ViewerResourceScope {
  if (kind === "video" || kind === "depth") return "video";
  if (kind === "pointcloud-preview") return "pointcloud";
  return "curve";
}

function StreamPanelInner({
  panel,
  stream,
  clock,
  onResourceError,
  expanded = false,
  onToggleExpand,
}: {
  panel: ViewerPanelSpec;
  stream: StreamDescriptor;
  clock: PlaybackClock;
  onResourceError?: EpisodeWorkbenchCoreProps["onResourceError"];
  expanded?: boolean;
  onToggleExpand?: () => void;
}): JSX.Element {
  const hostRef = useRef<HTMLElement>(null);
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const videoRef = useRef<HTMLVideoElement>(null);
  const visible = usePanelVisibility(hostRef);
  const isVideo = panel.kind === "video" || panel.kind === "depth";
  const [mediaActivated, setMediaActivated] = useState(false);
  useEffect(() => {
    if (visible && isVideo) setMediaActivated(true);
  }, [visible, isVideo]);
  // Scrolling to the timeline must not discard decoded frames or detach the
  // video's clock. Source changes and unmount still release the media resource.
  const resourcesActive = visible || (isVideo && mediaActivated);
  const [buffering, setBuffering] = useState(false);
  const [error, setError] = useState<DomainError | null>(null);
  const [windowSummary, setWindowSummary] = useState<string | null>(null);
  const [retryKey, setRetryKey] = useState(0);
  const onResourceErrorRef = useRef(onResourceError);

  useEffect(() => {
    onResourceErrorRef.current = onResourceError;
  }, [onResourceError]);

  useEffect(() => {
    if (!resourcesActive || panel.state === "missing" || panel.state === "unsupported")
      return;
    setError(null);
    setBuffering(false);
    setWindowSummary(null);
    const controller = new AbortController();
    const resources = new ViewerResourceRegistry();
    let generation = 0;
    let latestPayloadDispose: (() => void) | undefined;
    let latestPayload: ViewerWindowPayload | null = null;
    let drawCanvas: ((ns: string) => void) | undefined;
    const fail = (cause: unknown) => {
      if (controller.signal.aborted) return;
      const domainError = asDomainError(cause, "VIEWER_RESOURCE_ERROR");
      setError(domainError);
      onResourceErrorRef.current?.(domainError, mediaScope(panel.kind));
    };

    if (videoRef.current && stream.mediaSource) {
      const video = videoRef.current;
      resources.trackMedia(video);
      let mediaErrorRefreshUsed = false;
      let mediaAttached = false;
      let playRequested = false;
      let latestClockNs = clock.currentNs();
      let detachMedia: (() => void) | undefined;
      let revokeDescriptor: (() => void) | undefined;
      let expiryRefreshTimer: number | undefined;
      let initialPositionPending = true;
      let lastHardSeekAt = Number.NEGATIVE_INFINITY;
      let lastPlayAttemptAt = Number.NEGATIVE_INFINITY;
      let waiting = false;
      let primed = false;
      let mediaFailed = false;
      let reportedBuffering = false;
      let sourceStartSeconds = stream.mediaStartSeconds ?? 0;
      let sourceEndSeconds = stream.mediaEndSeconds ?? Number.POSITIVE_INFINITY;
      const readyToPlay = () => {
        if (!mediaAttached || video.readyState < 2 || video.seeking) return false;
        if (primed) return true;
        // Keep a short cushion for a cold first play (or an unbuffered seek).
        // Respect browsers that deliberately stop preloading before that point.
        if (video.networkState === 1 && video.readyState >= 3) {
          primed = true;
          return true;
        }
        const remaining = Math.max(
          0,
          Math.min(
            Number.isFinite(video.duration) ? video.duration : Infinity,
            sourceEndSeconds,
            sourceStartSeconds +
              Number(BigInt(clock.endNs) - BigInt(clock.startNs)) / 1e9,
          ) - video.currentTime,
        );
        const needed = Math.min(3 * clock.playbackRate(), remaining);
        for (let i = 0; i < video.buffered.length; i += 1) {
          if (
            video.buffered.start(i) <= video.currentTime + 0.05 &&
            video.buffered.end(i) >= video.currentTime + needed - 0.05
          ) {
            primed = true;
            return true;
          }
        }
        return false;
      };
      const detachClock = clock.attachMediaClock?.(() => {
        if (!mediaAttached || video.readyState < 2 || video.seeking || waiting)
          return null;
        const elapsed = Math.max(0, video.currentTime - sourceStartSeconds);
        return (
          BigInt(clock.startNs) + BigInt(Math.round(elapsed * 1_000_000_000))
        ).toString();
      }, readyToPlay);
      if (detachClock) resources.add(detachClock);
      const failMedia = (cause: unknown) => {
        if (controller.signal.aborted) return;
        mediaFailed = true;
        detachClock?.();
        if (!video.paused) video.pause();
        setBuffering(false);
        fail(cause);
      };
      const onWaiting = () => {
        waiting = true;
        if (video.readyState < 3) primed = false;
      };
      const onPlaying = () => {
        waiting = false;
      };
      const onStalled = () => {
        // A stalled download can still have playable buffered frames.
        if (video.readyState < 3) onWaiting();
      };
      video.addEventListener("waiting", onWaiting);
      video.addEventListener("stalled", onStalled);
      video.addEventListener("playing", onPlaying);
      resources.add(() => {
        video.removeEventListener("waiting", onWaiting);
        video.removeEventListener("stalled", onStalled);
        video.removeEventListener("playing", onPlaying);
      });
      const streamRateHz = Math.max(stream.rateHz ?? 30, 1);
      const playbackDriftToleranceSeconds = Math.max(0.25, 4 / streamRateHz);
      const pausedDriftToleranceSeconds = 0.5 / streamRateHz;
      const clockUpdate = () => ({
        reason: "tick" as const,
        playing: clock.isPlaying(),
        rate: clock.playbackRate(),
      });
      const requestPlayback = () => {
        if (
          playRequested ||
          !video.paused ||
          performance.now() - lastPlayAttemptAt < 500
        )
          return;
        lastPlayAttemptAt = performance.now();
        playRequested = true;
        try {
          void video.play().catch(() => {
            playRequested = false;
            // Refreshing an expiring direct MP4 URL can interrupt play(). The
            // next media-ready event retries without surfacing a false failure.
          });
        } catch {
          playRequested = false;
          // Media implementations may throw synchronously. A later
          // loadedmetadata/canplay event is the safe retry boundary.
        }
      };
      const synchronizeVideo = (
        ns: string,
        update: PlaybackClockUpdate,
        forceSeek = false,
      ) => {
        const restarted =
          update.reason === "play" && BigInt(ns) < BigInt(latestClockNs);
        latestClockNs = ns;
        if (!mediaAttached || mediaFailed) return;
        const clockSeconds =
          sourceStartSeconds +
          Number(BigInt(ns) - BigInt(clock.startNs)) / 1_000_000_000;
        if (!Number.isFinite(clockSeconds)) return;
        const duration = Math.min(video.duration, sourceEndSeconds);
        const seconds =
          Number.isFinite(duration) &&
          clockSeconds >= duration - 0.5 / streamRateHz
            ? Math.max(0, duration - 1 / streamRateHz)
            : clockSeconds;

        if (Math.abs(video.playbackRate - update.rate) > 0.001)
          video.playbackRate = update.rate;

        const currentTime = video.currentTime;
        const drift = Number.isFinite(currentTime)
          ? Math.abs(currentTime - seconds)
          : Number.POSITIVE_INFINITY;
        const directClockMove =
          forceSeek ||
          restarted ||
          update.reason === "subscribe" ||
          update.reason === "seek";
        const driftTolerance = update.playing
          ? playbackDriftToleranceSeconds
          : pausedDriftToleranceSeconds;
        const mayCorrect =
          directClockMove ||
          (!video.seeking && !waiting && video.readyState >= 2);
        const hardDrift = update.playing
          ? Math.max(0.75, driftTolerance)
          : driftTolerance;
        if (
          mayCorrect &&
          drift > (directClockMove ? 0.001 : hardDrift) &&
          (directClockMove || performance.now() - lastHardSeekAt >= 1_000)
        ) {
          try {
            primed = false;
            video.currentTime = seconds;
            lastHardSeekAt = performance.now();
          } catch {
            // Metadata may not be available yet; the media-ready event retries.
          }
        } else if (
          mayCorrect &&
          update.playing &&
          drift > driftTolerance &&
          !directClockMove
        ) {
          video.playbackRate = Math.max(
            0.1,
            update.rate * (currentTime < seconds ? 1.05 : 0.95),
          );
        }

        const bufferingNow =
          update.playing && !(clock.canPlayMedia?.() ?? readyToPlay());
        if (reportedBuffering !== bufferingNow) {
          reportedBuffering = bufferingNow;
          video.dataset.buffering = String(bufferingNow);
          setBuffering(bufferingNow);
        }
        if (update.playing && !bufferingNow) requestPlayback();
        else {
          playRequested = false;
          lastPlayAttemptAt = Number.NEGATIVE_INFINITY;
          if (!video.paused) video.pause();
        }
      };
      const synchronizeWhenReady = () => {
        playRequested = false;
        waiting = false;
        synchronizeVideo(latestClockNs, clockUpdate(), initialPositionPending);
        if (mediaAttached) initialPositionPending = false;
      };
      video.addEventListener("loadedmetadata", synchronizeWhenReady);
      video.addEventListener("canplay", synchronizeWhenReady);
      resources.add(() => {
        video.removeEventListener("loadedmetadata", synchronizeWhenReady);
        video.removeEventListener("canplay", synchronizeWhenReady);
      });
      const installMedia = async (
        refresh: boolean,
        reason: "initial" | "expiry" | "error" = "initial",
      ): Promise<void> => {
        if (expiryRefreshTimer !== undefined) {
          window.clearTimeout(expiryRefreshTimer);
          expiryRefreshTimer = undefined;
        }
        let descriptor;
        try {
          descriptor = await (refresh
            ? stream.mediaSource!.refresh(controller.signal)
            : stream.mediaSource!.authorize(controller.signal));
        } catch (cause) {
          if (
            !refresh &&
            !mediaErrorRefreshUsed &&
            isSignedResourceExpired(cause)
          ) {
            mediaErrorRefreshUsed = true;
            return installMedia(true, "error");
          }
          throw cause;
        }
        if (controller.signal.aborted) {
          descriptor.revoke?.();
          return;
        }
        mediaAttached = false;
        sourceStartSeconds =
          descriptor.mediaStartSeconds ?? stream.mediaStartSeconds ?? 0;
        sourceEndSeconds =
          descriptor.mediaEndSeconds ??
          stream.mediaEndSeconds ??
          Number.POSITIVE_INFINITY;
        initialPositionPending = true;
        primed = false;
        playRequested = false;
        detachMedia?.();
        revokeDescriptor?.();
        revokeDescriptor = descriptor.revoke;
        detachMedia = await attachAuthorizedMedia(
          video,
          resources.trackObjectUrl(descriptor.url),
          (cause) => {
            if (controller.signal.aborted) return;
            if (!mediaErrorRefreshUsed) {
              mediaErrorRefreshUsed = true;
              void installMedia(true, "error").catch(failMedia);
              return;
            }
            failMedia(cause);
          },
        );
        if (controller.signal.aborted) {
          detachMedia();
          detachMedia = undefined;
          revokeDescriptor?.();
          revokeDescriptor = undefined;
          return;
        }
        mediaAttached = true;
        if (reason !== "error") mediaErrorRefreshUsed = false;
        synchronizeVideo(latestClockNs, clockUpdate(), true);
        const expiresAt = Date.parse(descriptor.expiresAt);
        if (Number.isFinite(expiresAt)) {
          const refreshDelay = Math.max(0, expiresAt - Date.now() - 30_000);
          expiryRefreshTimer = window.setTimeout(
            () => {
              expiryRefreshTimer = undefined;
              if (!controller.signal.aborted)
                void installMedia(true, "expiry").catch(failMedia);
            },
            Math.min(refreshDelay, 2_147_483_647),
          );
        }
      };
      // Defer the first authorization past React StrictMode's synchronous
      // mount/cleanup probe. The discarded effect is aborted before it can
      // launch a duplicate authorization request.
      queueMicrotask(() => {
        if (!controller.signal.aborted) void installMedia(false).catch(failMedia);
      });
      resources.add(() => {
        if (expiryRefreshTimer !== undefined)
          window.clearTimeout(expiryRefreshTimer);
        detachMedia?.();
        revokeDescriptor?.();
      });
      resources.add(
        clock.subscribe((ns, update) => synchronizeVideo(ns, update)),
      );
    }

    if (canvasRef.current) {
      const canvas = canvasRef.current;
      const context = canvas.getContext("2d");
      drawCanvas = (ns) => {
        if (!context) return;
        drawViewerWindowCanvas({
          canvas,
          context,
          payload: latestPayload,
          currentNs: ns,
          startNs: clock.startNs,
          endNs: clock.endNs,
        });
      };
      resources.add(
        clock.subscribe((ns) => {
          drawCanvas?.(ns);
        }),
      );
    }

    if (stream.windowSource) {
      const fiveSeconds = 5_000_000_000n;
      const guardBand = 2_000_000_000n;
      let loadedStart: bigint | null = null;
      let loadedEnd: bigint | null = null;
      let retryAfter = 0;
      let failures = 0;
      let inFlight: AbortController | null = null;
      const loadAround = (ns: string) => {
        if (performance.now() < retryAfter) return;
        const current = BigInt(ns);
        if (loadedStart !== null && loadedEnd !== null) {
          const safeStart =
            loadedStart === BigInt(clock.startNs)
              ? loadedStart
              : loadedStart + guardBand;
          const safeEnd =
            loadedEnd === BigInt(clock.endNs)
              ? loadedEnd
              : loadedEnd - guardBand;
          if (current >= safeStart && current < safeEnd) return;
        }
        const start =
          current > BigInt(clock.startNs) + fiveSeconds
            ? current - fiveSeconds
            : BigInt(clock.startNs);
        const end =
          current + fiveSeconds < BigInt(clock.endNs)
            ? current + fiveSeconds
            : BigInt(clock.endNs);
        inFlight?.abort();
        const windowController = new AbortController();
        inFlight = windowController;
        const stop = () => windowController.abort();
        controller.signal.addEventListener("abort", stop, { once: true });
        const requestGeneration = ++generation;
        loadedStart = start;
        loadedEnd = end;
        stream
          .windowSource!.loadWindow(
            { startNs: start.toString(), endNs: end.toString(), lod: 1 },
            windowController.signal,
          )
          .then((payload) => {
            if (controller.signal.aborted || requestGeneration !== generation) {
              payload.dispose?.();
              return;
            }
            failures = 0;
            retryAfter = 0;
            latestPayloadDispose?.();
            latestPayloadDispose = payload.dispose;
            latestPayload = payload;
            setWindowSummary(viewerWindowSummary(payload));
            drawCanvas?.(clock.currentNs());
          })
          .catch((cause) => {
            if (requestGeneration === generation) {
              loadedStart = null;
              loadedEnd = null;
              failures += 1;
              retryAfter =
                performance.now() +
                Math.min(30_000, 500 * 2 ** Math.min(failures - 1, 6));
            }
            if (!controller.signal.aborted && !windowController.signal.aborted)
              fail(cause);
          })
          .finally(() => controller.signal.removeEventListener("abort", stop));
      };
      resources.add(clock.subscribe(loadAround));
      resources.add(() => inFlight?.abort());
    }

    return () => {
      generation += 1;
      controller.abort();
      latestPayload = null;
      latestPayloadDispose?.();
      resources.dispose();
    };
  }, [clock, panel.kind, panel.state, retryKey, stream, resourcesActive]);

  const pending = panel.state === "pending";
  const unavailable =
    panel.state === "missing" || panel.state === "unsupported";
  const cameraSlotPlaceholder =
    stream.semanticRole === "camera-slot-placeholder";
  const mediaUnauthorized =
    (panel.kind === "video" || panel.kind === "depth") && !stream.mediaSource;
  const showStatePill =
    !isVideo ||
    cameraSlotPlaceholder ||
    buffering ||
    panel.kind === "depth" ||
    panel.state !== "ready";
  return (
    <article
      ref={hostRef}
      className="viewer-panel"
      data-panel-kind={panel.kind}
      data-panel-state={panel.state}
      data-resource-error={error ? true : undefined}
      data-panel-visible={visible || undefined}
      data-zoomable={isVideo && onToggleExpand ? "true" : undefined}
      data-expanded={isVideo && expanded ? "true" : undefined}
      title={
        isVideo && onToggleExpand
          ? expanded
            ? "双击还原多路视图"
            : "双击放大此路画面"
          : undefined
      }
      onDoubleClick={isVideo && onToggleExpand ? onToggleExpand : undefined}
      aria-labelledby={`${panel.panelId}-title`}
    >
      <header>
        <div className="viewer-panel-title-group">
          {isVideo ? (
            <i
              className="viewer-panel-dot"
              data-state={cameraSlotPlaceholder ? "missing" : panel.state}
              aria-hidden="true"
            />
          ) : null}
          <h3 id={`${panel.panelId}-title`} title={panel.title}>
            {isVideo ? formatCameraDisplayName(stream) : panel.title}
          </h3>
        </div>
        <div className="viewer-panel-header-actions">
          {showStatePill ? (
            <span>
              {cameraSlotPlaceholder
                ? "未接入"
                : buffering
                  ? "视频缓冲中…"
                  : panel.kind === "depth" && panel.state === "ready"
                    ? "深度"
                    : panelStateLabel(panel.state)}
            </span>
          ) : null}
          {isVideo && onToggleExpand ? (
            <button
              type="button"
              className="viewer-panel-expand"
              aria-label={expanded ? "还原多路视图" : "放大此路视频"}
              aria-pressed={expanded}
              title={expanded ? "双击或点击还原多路视图" : "双击画面或点击放大此路视频"}
              onDoubleClick={(event) => event.stopPropagation()}
              onClick={onToggleExpand}
            >
              {expanded ? <Minimize2 size={13} aria-hidden="true" /> : <Maximize2 size={13} aria-hidden="true" />}
            </button>
          ) : null}
        </div>
      </header>
      {error ? (
        <div className="viewer-panel__error" role="alert">
          <span>资源加载失败：{error.message}。其他面板仍可使用。</span>
          {error.retryable ? (
            <button
              type="button"
              onClick={() => setRetryKey((current) => current + 1)}
            >
              <RotateCcw aria-hidden="true" size={14} />
              重试此面板
            </button>
          ) : null}
        </div>
      ) : null}
      {pending ? (
        <div role="status">Preview 生成中，其他面板可继续使用。</div>
      ) : null}
      {unavailable ? (
        cameraSlotPlaceholder ? (
          <div className="viewer-camera-slot-placeholder" role="note">
            <VideoOff aria-hidden="true" size={22} />
            <strong>等待摄像头接入</strong>
            <small>接入后将在此处同步显示</small>
          </div>
        ) : (
          <div className="viewer-panel__unavailable" role="note">
            {panel.state === "missing"
              ? (stream.accessibleSummary ??
                "数据清单已声明此相机，但当前媒体流缺失。")
              : "此 Stream 当前不支持。"}
            <code>
              {stream.schema.id}@{stream.schema.version}
            </code>
          </div>
        )
      ) : null}
      {mediaUnauthorized && !unavailable ? (
        <div className="viewer-resource-unavailable" role="status">
          <span aria-hidden="true">!</span>
          <strong>媒体资源不可用</strong>
          <small>未返回授权媒体 descriptor</small>
        </div>
      ) : null}
      {(panel.kind === "video" || panel.kind === "depth") &&
      !unavailable &&
      !mediaUnauthorized ? (
        <video
          ref={videoRef}
          muted
          playsInline
          preload="auto"
          aria-label={`${panel.title} 媒体`}
        />
      ) : null}
      {panel.kind !== "video" && panel.kind !== "depth" && !unavailable ? (
        <>
          <canvas
            ref={canvasRef}
            aria-describedby={`${panel.panelId}-summary`}
            aria-label={`${panel.title} 可视化`}
          />
          <p className="sr-only" id={`${panel.panelId}-summary`}>
            {windowSummary ??
              stream.accessibleSummary ??
              `${panel.title} 与共享时间光标同步；精确值请查看时间轴文字摘要。`}
          </p>
        </>
      ) : null}
    </article>
  );
}

function panelStateLabel(state: ViewerPanelSpec["state"]): string {
  const labels: Readonly<Record<ViewerPanelSpec["state"], string>> = {
    ready: "流已就绪",
    pending: "慢流加载中",
    partial: "存在缺帧",
    unsupported: "格式不支持",
    missing: "流缺失",
  };
  return labels[state];
}

function ViewerRobotPosePanelInner({
  scene,
  clock,
  unavailableReason,
}: {
  readonly scene?: EpisodeWorkbenchCoreProps["robotScene"];
  readonly clock: PlaybackClock;
  readonly unavailableReason?: string;
}): JSX.Element {
  if (!scene)
    return (
      <article
        className="viewer-panel viewer-robot-panel"
        data-panel-kind="robot-scene"
        data-panel-state="unavailable"
        aria-labelledby="robot-scene-panel-title"
      >
        <header>
          <h3 id="robot-scene-panel-title">机器人姿态</h3>
          <span>共享时间轴</span>
        </header>
        <div className="viewer-robot-placeholder" role="status">
          <span aria-hidden="true">
            <Bot size={26} />
          </span>
          <strong>3D 姿态暂不可用</strong>
          <small>
            {unavailableReason ?? "当前任务没有可用的机器人姿态数据。"}
          </small>
        </div>
      </article>
    );
  const {
    title = "机器人 URDF",
    canonicalPath: _canonicalPath,
    sourceDescription: _sourceDescription,
    ...sceneProps
  } = scene;
  return (
    <article
      className="viewer-panel viewer-robot-panel"
      data-panel-kind="robot-scene"
      aria-labelledby="robot-scene-panel-title"
    >
      <header>
        <h3 id="robot-scene-panel-title" title={title}>机器人</h3>
      </header>
      <RobotSceneCore {...sceneProps} clock={clock} />
    </article>
  );
}

export const StreamPanel = memo(StreamPanelInner);
export const ViewerRobotPosePanel = memo(ViewerRobotPosePanelInner);
