import {
  useCallback,
  useId,
  useState,
  type HTMLAttributes,
  type ReactNode,
} from "react";
import { DataVisualizationWorkbench } from "./DataVisualizationWorkbench";
import {
  ViewerJointAngleCurvePanel,
  ViewerRobotPosePanel,
} from "./EpisodeWorkbenchCore";
import type {
  DataVisualizationWorkbenchAdapter,
  DataVisualizationWorkbenchSlots,
} from "../../model/playback/workbench-contract";
import type { DomainError, StreamDescriptor } from "../../types";
import { resolveViewerComposition } from "../../ViewerCompositionResolver";
import styles from "./SynchronizedEpisodeWorkbench.module.css";

/** The same media, pose, curves and timeline surface for viewing and annotation. */
export function SynchronizedEpisodeWorkbench({
  adapter,
  slots,
  jointAngleStream,
  numericStreams = [],
  jointAngleUnavailableReason,
  jointAngleFooter,
  synchronized = true,
  className,
  ...frameProps
}: Omit<HTMLAttributes<HTMLDivElement>, "children"> & {
  readonly adapter: DataVisualizationWorkbenchAdapter;
  readonly slots?: DataVisualizationWorkbenchSlots;
  readonly jointAngleStream: StreamDescriptor | null;
  readonly numericStreams?: readonly StreamDescriptor[];
  readonly jointAngleUnavailableReason?: string;
  readonly jointAngleFooter?: ReactNode;
  readonly synchronized?: boolean;
}) {
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const numericIds = new Set(
    resolveViewerComposition(numericStreams)
      .panels.filter((panel) => panel.kind === "time-series")
      .flatMap((panel) => panel.streamIds),
  );
  const available = [
    ...(jointAngleStream ? [jointAngleStream] : []),
    ...numericStreams.filter((stream) => numericIds.has(stream.id)),
  ].filter(
    (stream, index, all) =>
      stream.windowSource &&
      all.findIndex((other) => other.id === stream.id) === index,
  );
  const selected =
    available.find((stream) => stream.id === selectedId) ??
    jointAngleStream ??
    available[0] ??
    null;
  const onResourceError = adapter.onResourceError;
  const onCurveError = useCallback(
    (error: DomainError) => onResourceError?.(error, "curve"),
    [onResourceError],
  );
  return (
    <div
      {...frameProps}
      className={[styles.workbenchFrame, className].filter(Boolean).join(" ")}
      data-episode-workbench="true"
      data-workspace-layout={synchronized ? "synchronized" : undefined}
    >
      <DataVisualizationWorkbench
        showNavigation={false}
        adapter={
          synchronized
            ? {
                ...adapter,
                robotScene: undefined,
                robotSceneUnavailableReason: undefined,
              }
            : adapter
        }
        slots={{
          inspector: () => (
            <div
              className={styles.robotPoseInspector}
              aria-label="机器人姿态同步视图"
              title="拖动旋转；Ctrl / ⌘ + 滚轮缩放模型"
              onWheelCapture={(event) => {
                if (!event.ctrlKey && !event.metaKey) event.stopPropagation();
              }}
            >
              <ViewerRobotPosePanel
                clock={adapter.clock}
                scene={adapter.robotScene}
                unavailableReason={adapter.robotSceneUnavailableReason}
              />
            </div>
          ),
          actionDock: () => (
            <div className={styles.jointAngleDock}>
              {available.length > 1 ? (
                <label className={styles.numericStreamSelector}>
                  <select
                    aria-label="数值通道"
                    value={selected?.id ?? ""}
                    onChange={(event) => setSelectedId(event.target.value)}
                  >
                    {available.map((stream) => (
                      <option key={stream.id} value={stream.id}>
                        {stream.modality === "joint_state" ? "关节" : stream.modality === "action" ? "动作" : stream.displayName}
                      </option>
                    ))}
                  </select>
                </label>
              ) : null}
              <ViewerJointAngleCurvePanel
                key={`${adapter.id}:${selected?.id ?? "missing"}`}
                clock={adapter.clock}
                stream={selected}
                unavailableReason={
                  selected === jointAngleStream
                    ? jointAngleUnavailableReason
                    : undefined
                }
                onResourceError={onCurveError}
              />
              {jointAngleFooter}
            </div>
          ),
          ...slots,
        }}
      />
    </div>
  );
}

const CAMERA_NAME_STEMS: readonly (readonly [RegExp, string])[] = [
  [/head|front|main|cam_high/iu, "头部"],
  [/left[_-]?wrist|wrist[_-]?left|cam_left/iu, "左手腕"],
  [/right[_-]?wrist|wrist[_-]?right|cam_right/iu, "右手腕"],
  [/wrist/iu, "手腕"],
  [/chest|torso|body/iu, "胸部"],
  [/top|overhead/iu, "顶部"],
];

export function isDepthStream(
  stream: Pick<StreamDescriptor, "id" | "canonicalPath" | "displayName" | "modality">,
): boolean {
  if (stream.modality === "depth") return true;
  const probe = `${stream.id} ${stream.canonicalPath} ${stream.displayName}`;
  return /(?:^|[_/.-])depth(?:$|[_/.-])/iu.test(probe);
}

export function formatCameraDisplayName(
  stream: Pick<StreamDescriptor, "id" | "canonicalPath" | "displayName" | "modality">,
): string {
  const raw = (stream.displayName || stream.canonicalPath || stream.id).trim();
  const isTopicOrKey =
    raw.includes("/") ||
    raw.startsWith("observation.images.") ||
    raw.startsWith("camera_");
  const normalizedProbe = `${raw} ${stream.canonicalPath} ${stream.id}`;
  const depth = isDepthStream(stream);
  if (isTopicOrKey) {
    for (const [pattern, zhBase] of CAMERA_NAME_STEMS) {
      if (pattern.test(normalizedProbe)) {
        return depth ? `${zhBase}深度` : zhBase === "左手腕" || zhBase === "右手腕" ? zhBase : `${zhBase}画面`;
      }
    }
    const stripped = raw
      .replace(/^observation\.images\./iu, "")
      .replace(/^\/?camera\//iu, "")
      .replace(/\/image(?:_raw)?$/iu, "")
      .replace(/^\/+/u, "");
    if (stripped) return depth && !stripped.includes("深度") ? `${stripped}（深度）` : stripped;
  }
  return raw;
}

function cameraPositionStem(stream: Pick<StreamDescriptor, "id" | "canonicalPath" | "displayName">): string {
  return (stream.canonicalPath || stream.displayName || stream.id)
    .toLowerCase()
    .replace(/^observation\.images\./u, "")
    .replace(/\/?image(?:_raw)?$/u, "")
    .replace(/[_/.-]?depth/gu, "")
    .replace(/[_/.-]?rgb/gu, "")
    .trim();
}

function orderCameraStreams(
  streams: readonly StreamDescriptor[],
): readonly StreamDescriptor[] {
  const rgb: StreamDescriptor[] = [];
  const depth: StreamDescriptor[] = [];
  for (const s of streams) {
    if (isDepthStream(s)) depth.push(s);
    else rgb.push(s);
  }
  if (!rgb.length || !depth.length) return [...rgb, ...depth];
  const rgbOrder = new Map<string, number>();
  rgb.forEach((s, index) => {
    const stem = cameraPositionStem(s);
    if (!rgbOrder.has(stem)) rgbOrder.set(stem, index);
  });
  const sortedDepth = [...depth].sort((a, b) => {
    const ia = rgbOrder.get(cameraPositionStem(a)) ?? Number.MAX_SAFE_INTEGER;
    const ib = rgbOrder.get(cameraPositionStem(b)) ?? Number.MAX_SAFE_INTEGER;
    return ia - ib;
  });
  return [...rgb, ...sortedDepth];
}

export function CameraViewToolbar({
  view,
  cameras,
  visibleStreams,
  onViewChange,
  hasDepthCameras = false,
  showDepth = false,
  onShowDepthChange,
  children,
}: {
  readonly view: string;
  readonly cameras: readonly { readonly id: string; readonly label: string }[];
  readonly visibleStreams: readonly StreamDescriptor[];
  readonly onViewChange: (view: string) => void;
  readonly hasDepthCameras?: boolean;
  readonly showDepth?: boolean;
  readonly onShowDepthChange?: (show: boolean) => void;
  readonly children?: ReactNode;
}) {
  const id = useId();
  const depthToggleId = useId();
  const connectedCount = visibleStreams.filter(
    (stream) => stream.semanticRole !== "camera-slot-placeholder",
  ).length;
  const isAllView = view === "__all__" || view === "__quad__" || view === "__multi__";
  const selectValue = isAllView
    ? "__all__"
    : cameras.some((c) => c.id === view)
      ? view
      : "__all__";
  return (
    <div className={styles.cameraToolbar} data-camera-toolbar="true">
      <div className={styles.cameraToolbarSummary}>
        <span>
          {!cameras.length
            ? "无相机数据 · 使用关节曲线与时间切片"
            : isAllView
              ? `多路视图 · 当前 ${connectedCount} 路`
              : `单路视图 · 当前 ${connectedCount} / ${cameras.length} 路`}
        </span>
        <small>保持原始画面比例；双击画面可放大，视频、机器人姿态和信号共用时间轴。</small>
      </div>
      <div className={styles.cameraToolbarTools}>
        {hasDepthCameras && onShowDepthChange ? (
          (() => {
            const colorCount = cameras.filter(
              (camera) =>
                !camera.label.includes("深度") &&
                !/(?:^|[_/.-])depth(?:$|[_/.-])/iu.test(camera.id),
            ).length;
            return (
              <div className={styles.depthSegmented} role="group" aria-label="相机通道模式" id={depthToggleId}>
                <button
                  type="button"
                  className={styles.depthSegmentBtn}
                  data-active={!showDepth ? "true" : undefined}
                  onClick={() => onShowDepthChange(false)}
                >
                  彩色 {colorCount} 路
                </button>
                <button
                  type="button"
                  role="switch"
                  aria-label="显示深度图"
                  aria-checked={showDepth}
                  className={styles.depthSegmentBtn}
                  data-active={showDepth ? "true" : undefined}
                  onClick={() => onShowDepthChange(!showDepth)}
                >
                  含深度 {cameras.length} 路
                </button>
              </div>
            );
          })()
        ) : null}
        {cameras.length ? (
          <label htmlFor={id}>
            <span>显示视频</span>
            <select
              id={id}
              aria-label="显示视频"
              name="camera-view-select"
              value={selectValue}
              onChange={(event) => onViewChange(event.target.value)}
            >
              <option value="__all__">
                {(() => {
                  if (!hasDepthCameras || showDepth) {
                    return `全部视图（${cameras.length}）`;
                  }
                  const colorCount = cameras.filter(
                    (camera) =>
                      !camera.label.includes("深度") &&
                      !/(?:^|[_/.-])depth(?:$|[_/.-])/iu.test(camera.id),
                  ).length;
                  return colorCount > 0 && colorCount < cameras.length
                    ? `当前彩色视图（${colorCount}）`
                    : `全部视图（${cameras.length}）`;
                })()}
              </option>
              {cameras.map((camera) => (
                <option key={camera.id} value={camera.id}>
                  {camera.label}
                </option>
              ))}
            </select>
          </label>
        ) : null}
        {children}
      </div>
    </div>
  );
}

export function selectCameraStreams(
  cameras: readonly StreamDescriptor[],
  view: string,
  _range: { readonly startNs: string; readonly endNs: string },
  options?: { readonly showDepth?: boolean },
): readonly StreamDescriptor[] {
  if (!cameras.length) return [];
  const showDepth = options?.showDepth ?? false;
  const nonDepth = cameras.filter((camera) => !isDepthStream(camera));
  const pool =
    showDepth || nonDepth.length === 0 ? cameras : nonDepth;
  const ordered = orderCameraStreams(pool);
  if (view === "__all__" || view === "__quad__" || view === "__multi__") {
    return ordered;
  }
  const matched = cameras.filter((camera) => camera.id === view);
  return matched.length > 0 ? matched : ordered;
}
