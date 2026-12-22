import { create } from "zustand";
import type { IngestScope } from "../../../entities/data-source";
import {
  type UploadPartPlan,
  type UploadProblemCopy,
  uploadProblemCopy,
} from "./upload-contract";
import {
  LeRobotUploadFailure,
  uploadNativeLeRobot,
  type LeRobotTargetBinding,
  type LeRobotUploadProgress,
  type LeRobotUploadResume,
} from "./lerobot-client";
import type { LeRobotFolderSelection } from "./upload-contract";

export type QueueTransferStatus =
  | "waiting"
  | "preparing"
  | "uploading"
  | "pausing"
  | "paused"
  | "offline"
  | "failed"
  | "finalizing"
  | "committed"
  | "cancelled"
  | "needs-file";

export const PART_TRANSFER_TIMEOUT_MS = 120_000;
export const MAX_CONCURRENT_PART_UPLOADS = 4;
export const MAX_IN_FLIGHT_PART_BYTES = 128 * 1024 ** 2;
export const UPLOAD_PROGRESS_PAINT_INTERVAL_MS = 250;
export const SLOW_LINK_BYTES_PER_SECOND = 1024 ** 2;
export const PRESIGNED_URL_SETTLE_MARGIN_MS = 30_000;
const MIN_PART_TRANSFER_TIMEOUT_MS = 15_000;

export interface FailedPartTransfer {
  readonly partNumber: number;
  readonly failureCode: string;
}

export interface UploadQueueItem {
  readonly batchNumber?: number | null;
  readonly id: string;
  readonly scopeKey: string;
  readonly sessionId: string | null;
  readonly sourceType:
    | "BROWSER_MULTIPART"
    | "OBJECT_STORAGE_REFERENCE"
    | "LEROBOT_NATIVE";
  readonly fileName: string;
  readonly dataPackageId: string;
  readonly totalBytes: number;
  readonly uploadedBytes: number;
  readonly completedParts: number;
  readonly totalParts: number;
  readonly speedBytesPerSecond: number | null;
  readonly remainingSeconds: number | null;
  readonly transferStatus: QueueTransferStatus;
  readonly serverStatus: string | null;
  readonly transferMode?: "direct" | "proxy";
  readonly failedParts: readonly number[];
  readonly failedPartTransfers: readonly FailedPartTransfer[];
  readonly failureCode: string | null;
  readonly failureMessage: string | null;
  readonly requestId: string | null;
  readonly createdAt: string;
  readonly robotId?: string;
  readonly collectionTaskId?: string;
}

export function canDiscardRejectedLeRobot(item: UploadQueueItem): boolean {
  return (
    item.sourceType === "LEROBOT_NATIVE" &&
    item.transferStatus === "failed" &&
    item.failureCode === "LEROBOT_IMPORT_MANIFEST_CHANGED" &&
    item.sessionId === null &&
    item.uploadedBytes === 0 &&
    item.completedParts === 0
  );
}

interface LeRobotUploadRuntime {
  readonly scope: IngestScope;
  readonly selection: LeRobotFolderSelection;
  readonly binding: LeRobotTargetBinding;
  readonly batchId?: string;
  controller: AbortController | null;
  intent: "run" | "pause" | "offline";
  resume: LeRobotUploadResume | null;
}

export interface FolderBatchProgress {
  readonly batchId: string;
  readonly total: number;
  readonly completed: number;
  readonly failed: number;
  readonly activeDataPackageId: string | null;
  readonly status: "running" | "offline" | "completed";
}

interface UploadQueueState {
  readonly scopeKey: string | null;
  readonly recovering: boolean;
  readonly recoveryProblem: UploadProblemCopy | null;
  readonly items: readonly UploadQueueItem[];
  readonly folderBatch: FolderBatchProgress | null;
  bindScope: (scope: IngestScope) => void;
  recover: (scope: IngestScope) => Promise<void>;
  startLeRobot: (input: {
    readonly batchId?: string;
    readonly scope: IngestScope;
    readonly selection: LeRobotFolderSelection;
    readonly binding: LeRobotTargetBinding;
  }) => Promise<void>;
  pause: (itemId: string) => Promise<void>;
  resume: (itemId: string) => Promise<void>;
  retryFailedParts: (itemId: string) => Promise<void>;
  reattachAndResume: (itemId: string, file: File) => Promise<void>;
  cancel: (itemId: string) => Promise<void>;
  clearSettled: () => void;
  handleOffline: () => void;
  handleOnline: () => void;
}

const leRobotRuntimeByItem = new Map<string, LeRobotUploadRuntime>();

export function partUploadConcurrency(
  plan: UploadPartPlan,
  authorizationCount: number,
): number {
  const memoryBound = Math.max(
    1,
    Math.floor(MAX_IN_FLIGHT_PART_BYTES / plan.partSize),
  );
  return Math.max(
    1,
    Math.min(MAX_CONCURRENT_PART_UPLOADS, memoryBound, authorizationCount),
  );
}

export function partTransferTimeoutMs(
  partBytes: number,
  authorization: { readonly expires_at: string },
  nowMs = Date.now(),
): number {
  const transferMs = Math.ceil(
    (partBytes / SLOW_LINK_BYTES_PER_SECOND) * 1_000,
  );
  const desiredMs = Math.max(
    PART_TRANSFER_TIMEOUT_MS,
    transferMs + PRESIGNED_URL_SETTLE_MARGIN_MS,
  );
  const expiresAtMs = Date.parse(authorization.expires_at);
  const authorizedWindowMs =
    expiresAtMs - nowMs - PRESIGNED_URL_SETTLE_MARGIN_MS;
  if (!Number.isFinite(authorizedWindowMs) || authorizedWindowMs <= 0) {
    throw new RangeError("part authorization is invalid or expired");
  }
  return Math.max(
    MIN_PART_TRANSFER_TIMEOUT_MS,
    Math.min(desiredMs, authorizedWindowMs),
  );
}

function scopeKey(scope: IngestScope): string {
  return `${scope.organizationId}/${scope.projectId}/${scope.regionCode}`;
}

function newId(): string {
  return (
    globalThis.crypto?.randomUUID?.() ??
    `upload-${Date.now()}-${Math.random().toString(16).slice(2)}`
  );
}

function updateItem(
  set: (
    updater: (state: UploadQueueState) => Partial<UploadQueueState>,
  ) => void,
  itemId: string,
  updater: (item: UploadQueueItem) => UploadQueueItem,
) {
  set((state) => ({
    items: state.items.map((item) =>
      item.id === itemId ? updater(item) : item,
    ),
  }));
}

function leRobotQueueItem(input: {
  readonly id: string;
  readonly scope: IngestScope;
  readonly selection: LeRobotFolderSelection;
  readonly binding: LeRobotTargetBinding;
}): UploadQueueItem {
  return {
    id: input.id,
    scopeKey: scopeKey(input.scope),
    sessionId: null,
    sourceType: "LEROBOT_NATIVE",
    fileName: input.selection.rootDirectory,
    dataPackageId: input.binding.datasetId,
    totalBytes: input.selection.sourceBytes,
    uploadedBytes: 0,
    completedParts: 0,
    totalParts: input.selection.sourceFiles.length,
    speedBytesPerSecond: null,
    remainingSeconds: null,
    transferStatus: "waiting",
    serverStatus: null,
    failedParts: [],
    failedPartTransfers: [],
    failureCode: null,
    failureMessage: null,
    requestId: null,
    createdAt: new Date().toISOString(),
    robotId: input.binding.robotId ?? undefined,
    collectionTaskId: input.binding.collectionTaskId ?? undefined,
  };
}

async function runLeRobotUpload(
  itemId: string,
  set: (
    updater: (state: UploadQueueState) => Partial<UploadQueueState>,
  ) => void,
  get: () => UploadQueueState,
): Promise<void> {
  const runtime = leRobotRuntimeByItem.get(itemId);
  const item = get().items.find((candidate) => candidate.id === itemId);
  if (!runtime || !item || item.sourceType !== "LEROBOT_NATIVE") return;

  const controller = new AbortController();
  runtime.controller = controller;
  runtime.intent = "run";
  let acceptingProgress = true;
  let lastProgressPaint = Number.NEGATIVE_INFINITY;
  const startedAt = performance.now();
  const startingBytes = item.uploadedBytes;
  updateItem(set, itemId, (current) => ({
    ...current,
    transferStatus: "uploading",
    failureCode: null,
    failureMessage: null,
    requestId: null,
  }));

  try {
    await uploadNativeLeRobot(
      runtime.scope,
      runtime.selection,
      runtime.binding,
      (progress: LeRobotUploadProgress) => {
        if (
          !acceptingProgress ||
          runtime.controller !== controller ||
          runtime.intent !== "run" ||
          controller.signal.aborted
        )
          return;
        const now = performance.now();
        if (
          progress.stage === "uploading" &&
          now - lastProgressPaint < UPLOAD_PROGRESS_PAINT_INTERVAL_MS
        )
          return;
        lastProgressPaint = now;
        const transferredThisRun = Math.max(
          0,
          progress.uploadedBytes - startingBytes,
        );
        const elapsed = Math.max(0.25, (now - startedAt) / 1000);
        const speed =
          transferredThisRun > 0 ? transferredThisRun / elapsed : null;
        updateItem(set, itemId, (current) => ({
          ...current,
          transferStatus:
            progress.stage === "committing" ? "finalizing" : "uploading",
          transferMode: progress.transferMode,
          uploadedBytes: progress.uploadedBytes,
          completedParts: progress.completedFiles,
          totalParts: progress.totalFiles,
          speedBytesPerSecond: speed,
          remainingSeconds:
            progress.stage === "committing"
              ? 0
              : speed && speed > 0
                ? Math.max(0, (current.totalBytes - progress.uploadedBytes) / speed)
                : current.remainingSeconds,
        }));
      },
      runtime.resume,
      {
        batchId: runtime.batchId ?? itemId,
        signal: controller.signal,
        onSession: (resume) => {
          runtime.resume = resume;
          updateItem(set, itemId, (current) => ({
            ...current,
            sessionId: resume.importId,
            batchNumber: resume.batchNumber,
            transferMode: resume.transferMode,
          }));
        },
      },
    );
    acceptingProgress = false;
    updateItem(set, itemId, (current) => ({
      ...current,
      transferStatus: "committed",
      uploadedBytes: current.totalBytes,
      completedParts: current.totalParts,
      speedBytesPerSecond: null,
      remainingSeconds: 0,
    }));
  } catch (error) {
    acceptingProgress = false;
    if (runtime.controller !== controller) return;
    const failure = error instanceof LeRobotUploadFailure ? error : null;
    if (failure) runtime.resume = failure.resume;
    const interruptedIntent = leRobotRuntimeByItem.get(itemId)?.intent ?? "run";
    controller.abort();
    const interruptedStatus =
      interruptedIntent === "pause"
        ? "paused"
        : interruptedIntent === "offline"
          ? "offline"
          : "failed";
    const copy = uploadProblemCopy(failure?.originalError ?? error);
    updateItem(set, itemId, (current) => ({
      ...current,
      sessionId: runtime.resume?.importId ?? current.sessionId,
      transferStatus: interruptedStatus,
      failureCode:
        interruptedStatus === "failed"
          ? (copy.problemCode ?? "LEROBOT_UPLOAD_INTERRUPTED")
          : interruptedStatus === "offline"
            ? "NETWORK_OFFLINE"
            : null,
      failureMessage:
        interruptedStatus === "paused"
          ? null
          : interruptedStatus === "offline"
            ? "网络已断开；已停止发送新分片。联网后会继续上传。"
            : error instanceof Error
              ? error.message
              : copy.detail,
      requestId: interruptedStatus === "failed" ? copy.requestId : null,
      speedBytesPerSecond: null,
      remainingSeconds: null,
    }));
  } finally {
    if (runtime.controller === controller) runtime.controller = null;
  }
}

function pauseLeRobotUpload(
  itemId: string,
  set: (
    updater: (state: UploadQueueState) => Partial<UploadQueueState>,
  ) => void,
): void {
  const runtime = leRobotRuntimeByItem.get(itemId);
  if (!runtime?.controller || runtime.resume === null) return;
  runtime.intent = "pause";
  updateItem(set, itemId, (current) => ({
    ...current,
    transferStatus: "pausing",
    speedBytesPerSecond: null,
    remainingSeconds: null,
  }));
  runtime.controller.abort();
}

export const useUploadQueueStore = create<UploadQueueState>((set, get) => ({
  scopeKey: null,
  recovering: false,
  recoveryProblem: null,
  items: [],
  folderBatch: null,
  bindScope: (scope) => {
    const nextKey = scopeKey(scope);
    if (get().scopeKey === nextKey) return;
    for (const runtime of leRobotRuntimeByItem.values()) {
      runtime.intent = "pause";
      runtime.controller?.abort();
    }
    leRobotRuntimeByItem.clear();
    set({
      scopeKey: nextKey,
      items: [],
      recovering: false,
      recoveryProblem: null,
      folderBatch: null,
    });
  },
  recover: async (scope) => {
    get().bindScope(scope);
  },
  startLeRobot: async ({ scope, selection, binding, batchId }) => {
    get().bindScope(scope);
    const duplicate = get().items.find(
      (item) =>
        item.sourceType === "LEROBOT_NATIVE" &&
        (!batchId || item.id === batchId) &&
        item.robotId === binding.robotId &&
        item.collectionTaskId === binding.collectionTaskId &&
        item.dataPackageId === binding.datasetId &&
        !["committed", "cancelled"].includes(item.transferStatus),
    );
    if (duplicate) {
      if (["paused", "offline", "failed"].includes(duplicate.transferStatus))
        await get().resume(duplicate.id);
      return;
    }
    const id = batchId ?? newId();
    const item = leRobotQueueItem({ id, scope, selection, binding });
    leRobotRuntimeByItem.set(id, {
      scope,
      selection,
      binding,
      batchId,
      controller: null,
      intent: "run",
      resume: null,
    });
    set((state) => ({ items: [item, ...state.items] }));
    await runLeRobotUpload(id, set, get);
  },
  pause: async (itemId) => {
    const item = get().items.find((candidate) => candidate.id === itemId);
    if (item?.sourceType === "LEROBOT_NATIVE") {
      pauseLeRobotUpload(itemId, set);
    }
  },
  resume: async (itemId) => {
    const item = get().items.find((candidate) => candidate.id === itemId);
    if (item?.sourceType === "LEROBOT_NATIVE") {
      await runLeRobotUpload(itemId, set, get);
    }
  },
  retryFailedParts: async (itemId) => {
    const item = get().items.find((candidate) => candidate.id === itemId);
    if (item?.sourceType === "LEROBOT_NATIVE") {
      await runLeRobotUpload(itemId, set, get);
    }
  },
  reattachAndResume: async () => {},
  cancel: async (itemId) => {
    const item = get().items.find((candidate) => candidate.id === itemId);
    if (item?.sourceType !== "LEROBOT_NATIVE") return;
    const native = leRobotRuntimeByItem.get(itemId);
    if (
      canDiscardRejectedLeRobot(item) &&
      !native?.resume &&
      !native?.controller
    ) {
      leRobotRuntimeByItem.delete(itemId);
      set((state) => ({
        items: state.items.filter((current) => current.id !== itemId),
      }));
    }
  },
  clearSettled: () => {
    const settledIds = get()
      .items.filter((item) =>
        ["committed", "cancelled"].includes(item.transferStatus),
      )
      .map((item) => item.id);
    settledIds.forEach((itemId) => {
      leRobotRuntimeByItem.delete(itemId);
    });
    set((state) => ({
      items: state.items.filter((item) => !settledIds.includes(item.id)),
    }));
  },
  handleOffline: () => {
    for (const item of get().items) {
      if (item.transferStatus !== "uploading" || item.sourceType !== "LEROBOT_NATIVE") continue;
      const runtime = leRobotRuntimeByItem.get(item.id);
      if (!runtime) continue;
      runtime.intent = "offline";
      runtime.controller?.abort();
      updateItem(set, item.id, (current) => ({
        ...current,
        transferStatus: "offline",
        speedBytesPerSecond: null,
        remainingSeconds: null,
        failureCode: "NETWORK_OFFLINE",
        failureMessage: "网络已断开；已停止发送新分片。联网后会继续上传。",
      }));
    }
  },
  handleOnline: () => {
    for (const item of get().items) {
      if (item.transferStatus === "offline") void get().resume(item.id);
    }
  },
}));

if (typeof window !== "undefined") {
  window.addEventListener("offline", () =>
    useUploadQueueStore.getState().handleOffline(),
  );
  window.addEventListener("online", () =>
    useUploadQueueStore.getState().handleOnline(),
  );
}

export function resetUploadQueueStoreForTests() {
  for (const runtime of leRobotRuntimeByItem.values())
    runtime.controller?.abort();
  leRobotRuntimeByItem.clear();
  useUploadQueueStore.setState({
    scopeKey: null,
    recovering: false,
    recoveryProblem: null,
    items: [],
    folderBatch: null,
  });
}
