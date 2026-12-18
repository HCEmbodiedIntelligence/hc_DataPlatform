export type TimelineDragMode = "create" | "start" | "end" | "move";

export interface TimelineDragState {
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

export function clampNs(value: bigint, low: bigint, high: bigint): bigint {
  return value < low ? low : value > high ? high : value;
}

export function timelinePercent(value: bigint, start: bigint, end: bigint): number {
  const clamped = clampNs(value, start, end);
  return Number(((clamped - start) * 100_000n) / (end - start)) / 1000;
}
