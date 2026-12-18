import type { ReactNode } from "react";
import type { PlaybackClock } from "./PlaybackClock";
import {
  createDomainError,
  isDomainError,
} from "../../../../shared/api/domain-error";
import type {
  DomainError,
  StreamDescriptor,
  ViewerPanelSpec,
} from "../../types";

export type ViewerTimelineVariant = "filmstrip" | "signals";

export interface ViewerPanelRenderContext {
  readonly panel: ViewerPanelSpec;
  readonly stream: StreamDescriptor;
  readonly clock: PlaybackClock;
  readonly defaultPanel: ReactNode;
}

export type ViewerPanelRenderer = (
  context: ViewerPanelRenderContext,
) => ReactNode;

export interface ViewerTimelineSelection {
  readonly startNs: string;
  readonly endNs: string;
  readonly label?: string;
}

export interface ViewerTimelineSegment {
  readonly id: string;
  readonly label: string;
  readonly startNs: string;
  readonly endNs?: string;
  /** Makes this segment start every shared-clock consumer from its first frame. */
  readonly activatePlayback?: boolean;
  /** Present only for mutable annotation intervals. */
  readonly editing?: {
    readonly selected: boolean;
    readonly onSelect: () => void;
    readonly onChange: (startNs: string, endNs: string) => void;
    readonly onDelete: () => void;
  };
  readonly tone?:
    | "phase"
    | "action"
    | "object"
    | "event"
    | "issue"
    | "signal"
    | "quality-pass"
    | "tag-level-1"
    | "tag-level-2"
    | "tag-level-3"
    | "tag-level-4";
}

export interface ViewerTimelineTrack {
  readonly id: string;
  readonly label: string;
  readonly level?: number;
  readonly segments: readonly ViewerTimelineSegment[];
}

export function asDomainError(error: unknown, fallback: string): DomainError {
  if (isDomainError(error)) return error;
  return createDomainError({
    code: "SERVER_ERROR",
    message: error instanceof Error ? error.message : "Viewer resource failed",
    fieldErrors: [],
    operationErrors: [{ code: fallback, message: "Viewer resource failed" }],
    blockedReasons: [],
    requestId: null,
    retryable: true,
    httpStatus: null,
  });
}


export function formatElapsedNs(value: bigint, origin: bigint): string {
  const elapsed = value > origin ? value - origin : 0n;
  const centiseconds = (elapsed + 5_000_000n) / 10_000_000n;
  const seconds = centiseconds / 100n;
  const fraction = centiseconds % 100n;
  return `${seconds}.${fraction.toString().padStart(2, "0")}s`;
}


export function directSeek(clock: PlaybackClock, deltaNs: bigint): void {
  clock.seek((BigInt(clock.currentNs()) + deltaNs).toString());
}
