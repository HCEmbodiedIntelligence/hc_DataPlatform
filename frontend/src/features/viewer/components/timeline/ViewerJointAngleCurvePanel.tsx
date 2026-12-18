import {
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import type { JSX } from "react";
import {
  Activity,
  RotateCcw,
} from "lucide-react";
import type { PlaybackClock } from "../../model/playback/PlaybackClock";
import { useClockText } from "../../model/playback/PlaybackClock";
import {
  JOINT_CURVE_PREFETCH_NS,
  jointCurveBuffer,
  jointCurveViewport,
  nearestJointSample,
} from "../../model/streams/joint-curve-window";
import {
  createDomainError,
  isDomainError,
} from "../../../../shared/api/domain-error";
import type {
  DomainError,
  StreamDescriptor,
  ViewerWindowPayload,
} from "../../types";
import { memo } from "react";
import { formatElapsedNs } from "../../model/playback/viewer-workbench-types";

const jointCurveColors = [
  "#2f6fed",
  "#8b5cf6",
  "#d97706",
  "#0891b2",
  "#db2777",
  "#4f46e5",
  "#0f766e",
  "#b45309",
  "#9333ea",
  "#0369a1",
  "#c2417b",
  "#475569",
  "#6d5bd0",
  "#0e7490",
] as const;

interface JointCurveWindowState {
  readonly status: "idle" | "loading" | "ready" | "error";
  readonly payload: ViewerWindowPayload | null;
  readonly startNs: string;
  readonly endNs: string;
  readonly error: DomainError | null;
  readonly valueRange?: { readonly low: number; readonly high: number };
}

export const CURVE_DOWNSAMPLE_THRESHOLD = 1_200;
export const CURVE_DOWNSAMPLE_TARGET_POINTS = 1_100;

/** Compress long point sequences with a peak-preserving min-max bucket envelope. */
export function downsampleCurveSegment<
  T extends { readonly x: number; readonly y: number },
>(
  points: readonly T[],
  maxPoints = CURVE_DOWNSAMPLE_TARGET_POINTS,
): readonly T[] {
  const limit = Math.max(2, Math.floor(maxPoints));
  if (points.length <= limit) return points;
  if (limit === 2) return [points[0]!, points[points.length - 1]!];
  if (limit === 3) {
    const midY = (points[0]!.y + points[points.length - 1]!.y) / 2;
    let peakIdx = 1;
    let maxDev = Math.abs(points[1]!.y - midY);
    for (let idx = 2; idx < points.length - 1; idx += 1) {
      const dev = Math.abs(points[idx]!.y - midY);
      if (dev > maxDev) {
        maxDev = dev;
        peakIdx = idx;
      }
    }
    return [points[0]!, points[peakIdx]!, points[points.length - 1]!];
  }
  const interiorCount = points.length - 2;
  const bucketCount = Math.max(1, Math.floor((limit - 2) / 2));
  const result: T[] = [points[0]!];
  for (let bucket = 0; bucket < bucketCount; bucket += 1) {
    const start = 1 + Math.floor((bucket * interiorCount) / bucketCount);
    const end = 1 + Math.floor(((bucket + 1) * interiorCount) / bucketCount);
    if (start >= end) continue;
    let minIdx = start;
    let maxIdx = start;
    for (let idx = start + 1; idx < end; idx += 1) {
      const y = points[idx]!.y;
      if (y < points[minIdx]!.y) minIdx = idx;
      if (y > points[maxIdx]!.y) maxIdx = idx;
    }
    if (minIdx === maxIdx) {
      result.push(points[minIdx]!);
    } else if (minIdx < maxIdx) {
      result.push(points[minIdx]!, points[maxIdx]!);
    } else {
      result.push(points[maxIdx]!, points[minIdx]!);
    }
  }
  result.push(points[points.length - 1]!);
  return result;
}

function smoothJointPath(points: readonly { x: number; y: number }[]): string {
  if (!points.length) return "";
  if (points.length === 1) return `M ${points[0]!.x} ${points[0]!.y}`;
  let path = `M ${points[0]!.x} ${points[0]!.y}`;
  for (let index = 1; index < points.length; index += 1) {
    const previous = points[index - 1]!;
    const point = points[index]!;
    const middleX = (previous.x + point.x) / 2;
    path += ` C ${middleX} ${previous.y}, ${middleX} ${point.y}, ${point.x} ${point.y}`;
  }
  return path;
}

function ViewerJointAngleCurvePanelInner({
  clock,
  stream,
  unavailableReason,
  onResourceError,
}: {
  readonly clock: PlaybackClock;
  readonly stream?: StreamDescriptor | null;
  readonly unavailableReason?: string;
  readonly onResourceError?: (error: DomainError) => void;
}): JSX.Element {
  const isJoint = !stream || stream.modality === "joint_state";
  const title = isJoint
    ? "关节位置变化"
    : stream.modality === "action"
      ? "动作指令变化"
      : "数值变化";
  const subject = isJoint ? "关节角" : "数值";
  const defaultUnit = stream?.schema.unit ?? "";
  const elapsed = (ns: string) =>
    formatElapsedNs(BigInt(ns), BigInt(clock.startNs));
  const [retryKey, setRetryKey] = useState(0);
  const clipId = useId();
  const chartRef = useRef<SVGSVGElement>(null);
  const pathsRef = useRef<SVGGElement>(null);
  const cursorRef = useRef<SVGLineElement>(null);
  const pointsRef = useRef<SVGGElement>(null);
  const startLabelRef = useRef<SVGTextElement>(null);
  const endLabelRef = useRef<SVGTextElement>(null);
  const [windowState, setWindowState] = useState<JointCurveWindowState>({
    status: "idle",
    payload: null,
    startNs: clock.startNs,
    endNs: clock.endNs,
    error: null,
  });

  useEffect(() => {
    const source = stream?.windowSource;
    if (!source) {
      setWindowState({
        status: "idle",
        payload: null,
        startNs: clock.startNs,
        endNs: clock.endNs,
        error: null,
      });
      return;
    }
    const controller = new AbortController();
    const timelineStart = BigInt(clock.startNs);
    const timelineEnd = BigInt(clock.endNs);
    let loadedStart: bigint | null = null;
    let loadedEnd: bigint | null = null;
    let loadGeneration = 0;
    let payloadDispose: (() => void) | undefined;
    let inFlight: AbortController | null = null;
    let pendingStart: bigint | null = null;
    let pendingEnd: bigint | null = null;
    let retryTimer: ReturnType<typeof setTimeout> | null = null;
    let valueRange: JointCurveWindowState["valueRange"];

    const insideSafeWindow = (current: bigint, start: bigint, end: bigint) => {
      const view = jointCurveViewport(current, timelineStart, timelineEnd);
      const safeStart =
        start === timelineStart ? start : start + JOINT_CURVE_PREFETCH_NS;
      const safeEnd = end === timelineEnd ? end : end - JOINT_CURVE_PREFETCH_NS;
      return view.start >= safeStart && view.end <= safeEnd;
    };

    const clearRetryTimer = () => {
      if (retryTimer === null) return;
      clearTimeout(retryTimer);
      retryTimer = null;
    };

    const loadWindow = (start: bigint, end: bigint, attempt: number) => {
      clearRetryTimer();
      inFlight?.abort();
      const loadController = new AbortController();
      inFlight = loadController;
      pendingStart = start;
      pendingEnd = end;
      const stop = () => loadController.abort();
      controller.signal.addEventListener("abort", stop, { once: true });
      const generation = ++loadGeneration;
      setWindowState((currentState) => ({
        ...currentState,
        status: currentState.payload ? "ready" : "loading",
        error: null,
      }));
      source
        .loadWindow(
          { startNs: start.toString(), endNs: end.toString(), lod: 1 },
          loadController.signal,
        )
        .then((payload) => {
          if (controller.signal.aborted || generation !== loadGeneration) {
            payload.dispose?.();
            return;
          }
          payloadDispose?.();
          payloadDispose = payload.dispose;
          loadedStart = start;
          loadedEnd = end;
          pendingStart = null;
          pendingEnd = null;
          // Keep the vertical scale from shrinking at every buffer handoff.
          let low = valueRange?.low ?? Infinity;
          let high = valueRange?.high ?? -Infinity;
          for (const row of payload.values ?? []) {
            for (const value of row.slice(0, 64)) {
              if (!Number.isFinite(value)) continue;
              low = Math.min(low, value);
              high = Math.max(high, value);
            }
          }
          if (Number.isFinite(low) && Number.isFinite(high))
            valueRange = { low, high };
          setWindowState({
            status: "ready",
            payload,
            startNs: start.toString(),
            endNs: end.toString(),
            error: null,
            valueRange,
          });
        })
        .catch((cause) => {
          if (
            controller.signal.aborted ||
            loadController.signal.aborted ||
            generation !== loadGeneration
          )
            return;
          pendingStart = null;
          pendingEnd = null;
          const error = isDomainError(cause)
            ? cause
            : createDomainError({
                code: "SERVER_ERROR",
                message:
                  cause instanceof Error
                    ? cause.message
                    : "关节角窗口读取失败。",
                fieldErrors: [],
                operationErrors: [],
                blockedReasons: [],
                requestId: null,
                retryable: true,
                httpStatus: null,
              });
          if (error.retryable && attempt < 2) {
            const delayMs = attempt === 0 ? 400 : 1_200;
            pendingStart = start;
            pendingEnd = end;
            setWindowState((currentState) => ({
              ...currentState,
              status: currentState.payload ? "ready" : "loading",
              error,
            }));
            retryTimer = setTimeout(() => {
              retryTimer = null;
              if (!controller.signal.aborted)
                loadWindow(start, end, attempt + 1);
            }, delayMs);
            return;
          }
          // Block clock ticks in the failed window from creating a request
          // storm. A manual retry or a seek outside this window can try again.
          pendingStart = start;
          pendingEnd = end;
          setWindowState((currentState) =>
            currentState.payload
              ? { ...currentState, status: "ready", error }
              : {
                  status: "error",
                  payload: null,
                  startNs: start.toString(),
                  endNs: end.toString(),
                  error,
                },
          );
          onResourceError?.(error);
        })
        .finally(() => {
          controller.signal.removeEventListener("abort", stop);
          if (inFlight === loadController) inFlight = null;
        });
    };

    const loadAround = (ns: string) => {
      const current = BigInt(ns);
      const view = jointCurveViewport(current, timelineStart, timelineEnd);
      if (
        loadedStart !== null &&
        loadedEnd !== null &&
        insideSafeWindow(current, loadedStart, loadedEnd)
      )
        return;
      if (
        pendingStart !== null &&
        pendingEnd !== null &&
        view.start >= pendingStart &&
        view.end <= pendingEnd
      )
        return;
      const { start, end } = jointCurveBuffer(
        current,
        timelineStart,
        timelineEnd,
      );
      if (end <= start) return;
      loadWindow(start, end, 0);
    };
    const unsubscribe = clock.subscribe(loadAround);
    return () => {
      loadGeneration += 1;
      clearRetryTimer();
      controller.abort();
      inFlight?.abort();
      unsubscribe();
      payloadDispose?.();
    };
  }, [clock, onResourceError, retryKey, stream]);

  const chart = useMemo(() => {
    const payload = windowState.payload;
    const values = payload?.values ?? [];
    if (!values.length) return null;
    const dimension = Math.min(
      64,
      values.reduce((largest, sample) => Math.max(largest, sample.length), 0),
    );
    const finiteValues = values.flatMap((sample) =>
      sample
        .slice(0, dimension)
        .filter((value) => typeof value === "number" && Number.isFinite(value)),
    );
    if (!dimension || !finiteValues.length) return null;
    const rawLow =
      windowState.valueRange?.low ??
      finiteValues.reduce((low, value) => Math.min(low, value), Infinity);
    const rawHigh =
      windowState.valueRange?.high ??
      finiteValues.reduce((high, value) => Math.max(high, value), -Infinity);
    const padding = Math.max(0.08, (rawHigh - rawLow) * 0.08);
    const low = rawLow - padding;
    const high = rawHigh + padding;
    const span = high - low || 1;
    const plot = { left: 52, right: 592, top: 14, bottom: 188 };
    const view = jointCurveViewport(
      BigInt(clock.startNs),
      BigInt(clock.startNs),
      BigInt(clock.endNs),
    );
    const viewSpan = Number(view.end - view.start);
    const downsample = values.length > CURVE_DOWNSAMPLE_THRESHOLD;
    const paths = Array.from({ length: dimension }, (_, seriesIndex) => {
      const segments: { x: number; y: number }[][] = [[]];
      let totalFinite = 0;
      values.forEach((sample, sampleIndex) => {
        const value = sample[seriesIndex];
        if (typeof value !== "number" || !Number.isFinite(value)) {
          if (segments[segments.length - 1]?.length) segments.push([]);
          return;
        }
        const timestamp =
          payload?.timestampsNs[sampleIndex] ?? windowState.startNs;
        const position =
          Number(BigInt(timestamp) - BigInt(windowState.startNs)) / viewSpan;
        segments[segments.length - 1]?.push({
          x: plot.left + position * (plot.right - plot.left),
          y: plot.bottom - ((value - low) / span) * (plot.bottom - plot.top),
        });
        totalFinite += 1;
      });
      if (!downsample || totalFinite <= CURVE_DOWNSAMPLE_THRESHOLD) {
        return segments.map(smoothJointPath).join(" ");
      }
      return segments
        .map((segment) => {
          if (segment.length <= 2) return smoothJointPath(segment);
          const budget = Math.max(
            2,
            Math.round(
              (segment.length / totalFinite) * CURVE_DOWNSAMPLE_TARGET_POINTS,
            ),
          );
          return smoothJointPath(downsampleCurveSegment(segment, budget));
        })
        .join(" ");
    });
    return { dimension, high, low, paths, plot };
  }, [
    clock,
    windowState.endNs,
    windowState.payload,
    windowState.startNs,
    windowState.valueRange,
  ]);

  const sampleTimes = useMemo(
    () =>
      (windowState.payload?.timestampsNs ?? []).map((value) => BigInt(value)),
    [windowState.payload],
  );

  // The clock already ticks with animation frames. Move the cached paths and
  // playhead directly; React text updates and network reads stay off this path.
  useLayoutEffect(() => {
    if (!chart || !chartRef.current) return;
    const svg = chartRef.current;
    const points = pointsRef.current?.querySelectorAll("circle");
    const timelineStart = BigInt(clock.startNs);
    const timelineEnd = BigInt(clock.endNs);
    const bufferStart = BigInt(windowState.startNs);
    const width = chart.plot.right - chart.plot.left;
    return clock.subscribe((ns) => {
      const current = BigInt(ns);
      const view = jointCurveViewport(current, timelineStart, timelineEnd);
      const span = Number(view.end - view.start);
      const offset = (Number(bufferStart - view.start) / span) * width;
      const x = chart.plot.left + (Number(current - view.start) / span) * width;
      pathsRef.current?.setAttribute("transform", `translate(${offset} 0)`);
      cursorRef.current?.setAttribute("x1", String(x));
      cursorRef.current?.setAttribute("x2", String(x));
      if (startLabelRef.current)
        startLabelRef.current.textContent = formatElapsedNs(
          view.start,
          timelineStart,
        );
      if (endLabelRef.current)
        endLabelRef.current.textContent = formatElapsedNs(
          view.end,
          timelineStart,
        );
      svg.dataset.startNs = view.start.toString();
      svg.dataset.endNs = view.end.toString();
      svg.dataset.currentNs = ns;
      svg.setAttribute(
        "aria-label",
        `${subject}时间序列，共 ${chart.dimension} 个${isJoint ? "关节" : "维度"}，当前时间 ${formatElapsedNs(current, timelineStart)}`,
      );
      const index = nearestJointSample(sampleTimes, current);
      const values = windowState.payload?.values?.[index] ?? [];
      points?.forEach((point, seriesIndex) => {
        const value = values[seriesIndex];
        const present = typeof value === "number" && Number.isFinite(value);
        point.setAttribute("visibility", present ? "visible" : "hidden");
        if (!present) return;
        point.setAttribute("cx", String(x));
        point.setAttribute(
          "cy",
          String(
            chart.plot.bottom -
              ((value - chart.low) / (chart.high - chart.low)) *
                (chart.plot.bottom - chart.plot.top),
          ),
        );
      });
    });
  }, [chart, clock, isJoint, sampleTimes, subject, windowState.payload, windowState.startNs]);

  const series = windowState.payload?.series ?? [];
  const unavailable =
    !stream || stream.availability === "missing" || !stream.windowSource;

  return (
    <article
      className="viewer-joint-curves"
      data-state={unavailable ? "unavailable" : windowState.status}
      aria-label={title}
    >
      <header>
        <span>
          <Activity aria-hidden="true" size={15} />
          <strong id="joint-angle-curves-title">
            {isJoint ? "关节" : stream?.modality === "action" ? "动作" : "曲线"}
          </strong>
        </span>
        <JointCurveHeaderClock clock={clock} />
      </header>
      {unavailable ? (
        <div className="viewer-joint-curves__empty" role="status">
          <Activity aria-hidden="true" size={24} />
          <strong>{isJoint ? "关节曲线暂不可用" : "数值曲线暂不可用"}</strong>
          <span>
            {unavailableReason ??
              stream?.accessibleSummary ??
              "当前任务未发现可读取的数值流。"}
          </span>
        </div>
      ) : windowState.status === "loading" ? (
        <div className="viewer-joint-curves__empty" role="status">
          <span className="viewer-joint-curves__loading" aria-hidden="true" />
          <strong>正在读取{subject}</strong>
          <span>从固定数据快照加载当前光标附近的真实样本。</span>
        </div>
      ) : windowState.status === "error" ? (
        <div className="viewer-joint-curves__empty" role="alert">
          <Activity aria-hidden="true" size={24} />
          <strong>{subject}读取失败</strong>
          <span>{windowState.error?.message ?? "请稍后重试。"}</span>
          {windowState.error?.retryable ? (
            <button type="button" onClick={() => setRetryKey((key) => key + 1)}>
              <RotateCcw aria-hidden="true" size={13} />
              重试
            </button>
          ) : null}
        </div>
      ) : chart ? (
        <div className="viewer-joint-curves__body">
          <svg
            ref={chartRef}
            aria-label={`${subject}时间序列，共 ${chart.dimension} 个${isJoint ? "关节" : "维度"}，当前时间 ${elapsed(clock.currentNs())}`}
            className="viewer-joint-curves__chart"
            role="img"
            viewBox="0 0 606 216"
          >
            <defs>
              <clipPath id={clipId}>
                <rect
                  x={chart.plot.left}
                  y={chart.plot.top}
                  width={chart.plot.right - chart.plot.left}
                  height={chart.plot.bottom - chart.plot.top}
                />
              </clipPath>
            </defs>
            <g className="viewer-joint-curves__grid">
              {Array.from({ length: 5 }, (_, index) => {
                const x =
                  chart.plot.left +
                  (index / 4) * (chart.plot.right - chart.plot.left);
                return (
                  <line
                    key={`x-${index}`}
                    x1={x}
                    x2={x}
                    y1={chart.plot.top}
                    y2={chart.plot.bottom}
                  />
                );
              })}
              {Array.from({ length: 5 }, (_, index) => {
                const y =
                  chart.plot.top +
                  (index / 4) * (chart.plot.bottom - chart.plot.top);
                return (
                  <line
                    key={`y-${index}`}
                    x1={chart.plot.left}
                    x2={chart.plot.right}
                    y1={y}
                    y2={y}
                  />
                );
              })}
            </g>
            <text x="6" y={chart.plot.top + 4}>
              {chart.high.toFixed(2)}
            </text>
            <text x="6" y={(chart.plot.top + chart.plot.bottom) / 2 + 4}>
              {Array.from(
                new Set(series.map((item) => item.unit ?? defaultUnit)),
              ).join(" / ") || "单位未声明"}
            </text>
            <text x="6" y={chart.plot.bottom + 4}>
              {chart.low.toFixed(2)}
            </text>
            <text ref={startLabelRef} x={chart.plot.left} y="207" />
            <text
              ref={endLabelRef}
              x={chart.plot.right}
              y="207"
              textAnchor="end"
            />
            <g clipPath={`url(#${clipId})`}>
              <g ref={pathsRef} className="viewer-joint-curves__paths">
                {chart.paths.map((path, index) => (
                  <path
                    d={path}
                    fill="none"
                    key={`joint-path-${index}`}
                    stroke={jointCurveColors[index % jointCurveColors.length]}
                    strokeDasharray={
                      index % 4 === 1
                        ? "5 3"
                        : index % 4 === 2
                          ? "2 3"
                          : index % 4 === 3
                            ? "7 2 2 2"
                            : undefined
                    }
                    strokeLinecap="round"
                    strokeLinejoin="round"
                    strokeWidth="1.6"
                    vectorEffect="non-scaling-stroke"
                  />
                ))}
              </g>
              <line
                ref={cursorRef}
                className="viewer-joint-curves__cursor"
                y1={chart.plot.top}
                y2={chart.plot.bottom}
              />
              <g ref={pointsRef}>
                {Array.from({ length: chart.dimension }, (_, index) => (
                  <circle
                    key={`joint-current-${index}`}
                    r="2.5"
                    fill={jointCurveColors[index % jointCurveColors.length]}
                    stroke="white"
                    strokeWidth="0.8"
                  />
                ))}
              </g>
            </g>
          </svg>
          <JointCurveLegend
            clock={clock}
            dimension={chart.dimension}
            isJoint={isJoint}
            subject={subject}
            defaultUnit={defaultUnit}
            series={series}
            sampleTimes={sampleTimes}
            values={windowState.payload?.values}
          />
          <p className="viewer-joint-curves__summary">
            {windowState.payload?.values?.length.toLocaleString("zh-CN")}{" "}
            个真实样本 · 居中跟随播放 · 橙色竖线为当前位置
            {windowState.error ? " · 最近一次刷新失败，已保留上一窗口" : ""}
          </p>
        </div>
      ) : (
        <div className="viewer-joint-curves__empty" role="status">
          <Activity aria-hidden="true" size={24} />
          <strong>当前窗口没有数值样本</strong>
          <span>拖动共享光标后将重新读取附近的数值窗口。</span>
        </div>
      )}
    </article>
  );
}

const JointCurveHeaderClock = memo(function JointCurveHeaderClock({
  clock,
}: {
  readonly clock: PlaybackClock;
}): JSX.Element {
  const cursorNs = useClockText(clock, 10);
  return <small>{formatElapsedNs(BigInt(cursorNs), BigInt(clock.startNs))}</small>;
});

const JointCurveLegend = memo(function JointCurveLegend({
  clock,
  dimension,
  isJoint,
  subject,
  defaultUnit,
  series,
  sampleTimes,
  values,
}: {
  readonly clock: PlaybackClock;
  readonly dimension: number;
  readonly isJoint: boolean;
  readonly subject: string;
  readonly defaultUnit: string;
  readonly series: readonly NonNullable<ViewerWindowPayload["series"]>[number][];
  readonly sampleTimes: readonly bigint[];
  readonly values: ViewerWindowPayload["values"] | undefined;
}): JSX.Element {
  const cursorNs = useClockText(clock, 10);
  const nearestSampleIndex = useMemo(
    () => nearestJointSample(sampleTimes, BigInt(cursorNs)),
    [cursorNs, sampleTimes],
  );
  const currentValues =
    nearestSampleIndex >= 0 ? (values?.[nearestSampleIndex] ?? []) : [];
  return (
    <div
      className="viewer-joint-curves__legend"
      aria-label={`${subject}图例和当前值`}
    >
      {Array.from({ length: dimension }, (_, index) => (
        <span key={series[index]?.id ?? `joint-${index + 1}`}>
          <i
            aria-hidden="true"
            data-line-style={index % 4}
            style={{
              backgroundColor: jointCurveColors[index % jointCurveColors.length],
            }}
          />
          <b
            title={
              series[index]?.displayName ?? `${isJoint ? "J" : "D"}${index + 1}`
            }
          >
            {series[index]?.displayName ?? `${isJoint ? "J" : "D"}${index + 1}`}
          </b>
          <code>
            {typeof currentValues[index] === "number"
              ? `${currentValues[index]!.toFixed(2)} ${series[index]?.unit ?? defaultUnit}`
              : "—"}
          </code>
        </span>
      ))}
    </div>
  );
});

export const ViewerJointAngleCurvePanel = memo(ViewerJointAngleCurvePanelInner);
