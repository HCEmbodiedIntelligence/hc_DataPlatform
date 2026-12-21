import type { IngestScope } from "../../../entities/data-source";
import type { components } from "../../../shared/api/generated/platform";
import { request } from "../../../shared/api/http-client";
import { isDomainError } from "../../../shared/api/domain-error";
import {
  AUTHORIZATION_BATCH_SIZE,
  MAX_MULTIPART_PARTS,
  type LeRobotFolderSelection,
  type LeRobotSourceFile,
} from "./upload-contract";

export const LEROBOT_MULTIPART_BYTES = 32 * 1024 ** 2;
const MAX_PARALLEL_PARTS = 6;
export const MAX_PARALLEL_FILES = 4;
export const MAX_SAME_ORIGIN_PROXY_PARTS = 4;
const PART_TIMEOUT_MS = 12 * 60 * 1_000;
const INITIAL_AUTHORIZATION_EXPIRY_MARGIN_MS = 60_000;
export const LEROBOT_PROXY_PART_MAX_ATTEMPTS = 4;
export const LEROBOT_PROXY_RETRY_BASE_DELAY_MS = 500;
const LEROBOT_PROXY_RETRY_MAX_DELAY_MS = 30_000;

export interface LeRobotTargetBinding {
  readonly processingMode?: "STORE_ONLY" | "PROCESS";
  readonly processingCapabilityRevision?: string;
  readonly datasetId: string;
  readonly collectionTaskId: string | null;
  readonly robotId: string | null;
}

export type LeRobotImportManifest = Readonly<
  components["schemas"]["CreateLeRobotImportV1"]
>;

interface PartAuthorization {
  readonly part_number: number;
  readonly url: string;
  readonly expires_at: string;
}

interface AssetGrant {
  readonly path: string;
  readonly multipart_upload_id: string | null;
  readonly parts: readonly PartAuthorization[];
  readonly completed: boolean;
}

interface ImportGrant {
  readonly batch_number?: number | null;
  readonly schema_version: "lerobot-web-import-grant/v1";
  readonly import_id: string;
  readonly assets: readonly AssetGrant[];
}

export interface LeRobotImportAccepted {
  readonly schema_version: "lerobot-web-import-accepted/v1";
  readonly import_id: string;
  readonly status: "RAW_COMMITTED" | "EPISODES_QUEUED";
  readonly episode_count: number;
  readonly source_file_count: number;
  readonly episode_task_count: number;
  readonly episode_plan_key: string | null;
}

export interface LeRobotUploadProgress {
  readonly stage: "uploading" | "committing";
  readonly transferMode: "direct" | "proxy";
  readonly currentPath: string | null;
  readonly completedFiles: number;
  readonly totalFiles: number;
  readonly uploadedBytes: number;
  readonly totalBytes: number;
}

export interface LeRobotUploadResume {
  readonly batchNumber?: number | null;
  readonly importId: string;
  readonly assets: readonly AssetGrant[];
  readonly transferMode: "direct" | "proxy";
}

export class LeRobotUploadFailure extends Error {
  readonly resume: LeRobotUploadResume;
  readonly originalError: unknown;

  constructor(
    message: string,
    resume: LeRobotUploadResume,
    originalError: unknown,
  ) {
    super(message, { cause: originalError });
    this.name = "LeRobotUploadFailure";
    this.resume = resume;
    this.originalError = originalError;
  }
}

function resourceRoot(scope: IngestScope): string {
  return `/projects/${encodeURIComponent(scope.projectId)}/regions/${encodeURIComponent(scope.regionCode)}/lerobot-imports`;
}

function partPlan(size: number): { partSize: number; partCount: number } {
  const partSize = Math.max(
    LEROBOT_MULTIPART_BYTES,
    Math.ceil(size / MAX_MULTIPART_PARTS),
  );
  return { partSize, partCount: Math.ceil(size / partSize) };
}

export function buildLeRobotImportManifest(
  selection: LeRobotFolderSelection,
  binding: LeRobotTargetBinding,
): LeRobotImportManifest {
  return {
    schema_version: "lerobot-web-import/v1",
    dataset_id: binding.datasetId,
    collection_task_id: binding.collectionTaskId,
    robot_id: binding.robotId,
    ...(binding.processingCapabilityRevision
      ? { processing_capability_revision: binding.processingCapabilityRevision }
      : {}),
    source_format:
      selection.format === "lerobot"
        ? "LEROBOT_V3"
        : selection.format === "mcap"
          ? "MCAP"
          : "ROSBAG",
    processing_mode:
      binding.processingMode ??
      (binding.collectionTaskId &&
      binding.robotId &&
      selection.format === "lerobot"
        ? "PROCESS"
        : "STORE_ONLY"),
    info: selection.info,
    files: selection.sourceFiles.map(({ file, path }) => ({
      path,
      size: file.size,
      part_count: partPlan(file.size).partCount,
      last_modified_ms: file.lastModified,
    })),
  };
}

function usableInitialAuthorizations(
  asset: AssetGrant,
  partCount: number,
  nowMs: number,
): Map<number, PartAuthorization> | null {
  if (asset.parts.length !== partCount || partCount === 0) return null;
  const map = new Map<number, PartAuthorization>();
  for (const part of asset.parts) {
    const expiresAtMs = Date.parse(part.expires_at);
    if (
      !Number.isNaN(expiresAtMs) &&
      expiresAtMs - nowMs <= INITIAL_AUTHORIZATION_EXPIRY_MARGIN_MS
    ) {
      return null;
    }
    map.set(part.part_number, part);
  }
  for (let partNumber = 1; partNumber <= partCount; partNumber += 1) {
    if (!map.has(partNumber)) return null;
  }
  return map;
}

function putPart(
  authorization: PartAuthorization,
  blob: Blob,
  onProgress: (loaded: number) => void,
  signal?: AbortSignal,
): Promise<void> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    let settled = false;
    const finish = (callback: () => void) => {
      if (settled) return;
      settled = true;
      signal?.removeEventListener("abort", abort);
      callback();
    };
    const abort = () => xhr.abort();
    if (signal?.aborted) {
      reject(new Error("LeRobot 分片传输已暂停。"));
      return;
    }
    signal?.addEventListener("abort", abort, { once: true });
    xhr.open("PUT", authorization.url, true);
    xhr.timeout = PART_TIMEOUT_MS;
    xhr.upload.onprogress = (event) =>
      onProgress(event.lengthComputable ? event.loaded : 0);
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) finish(resolve);
      else
        finish(() =>
          reject(new Error(`LeRobot 分片上传返回 HTTP ${xhr.status}。`)),
        );
    };
    xhr.onerror = () =>
      finish(() => reject(new Error("LeRobot 分片网络传输失败。")));
    xhr.onabort = () =>
      finish(() => reject(new Error("LeRobot 分片传输已暂停。")));
    xhr.ontimeout = () =>
      finish(() => reject(new Error("LeRobot 分片传输超时。")));
    xhr.send(blob);
  });
}

async function putPartThroughPlatform(
  scope: IngestScope,
  root: string,
  importId: string,
  binding: LeRobotTargetBinding,
  sourcePath: string,
  multipartUploadId: string,
  partNumber: number,
  blob: Blob,
  signal?: AbortSignal,
  onProgress?: (loaded: number) => void,
): Promise<void> {
  await request({
    method: "PUT",
    path: `${root}/${encodeURIComponent(importId)}/assets:upload-part`,
    scope,
    query: {
      datasetId: binding.datasetId,
      path: sourcePath,
      multipartUploadId,
      partNumber,
    },
    binaryBody: blob,
    onUploadProgress: onProgress,
    cache: "no-store",
    signal,
  });
}

function retryableProxyPartError(error: unknown): boolean {
  return (
    isDomainError(error) && (error.retryable || error.code === "NETWORK_ERROR")
  );
}

function retryDelayMs(error: unknown, failedAttempt: number): number {
  const exponentialDelay = Math.min(
    LEROBOT_PROXY_RETRY_MAX_DELAY_MS,
    LEROBOT_PROXY_RETRY_BASE_DELAY_MS * 2 ** (failedAttempt - 1),
  );
  if (!isDomainError(error) || error.retryAfterSeconds === null) {
    return exponentialDelay;
  }
  return Math.min(
    LEROBOT_PROXY_RETRY_MAX_DELAY_MS,
    Math.max(exponentialDelay, error.retryAfterSeconds * 1_000),
  );
}

function abortableDelay(
  milliseconds: number,
  signal?: AbortSignal,
): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(new Error("LeRobot 分片传输已暂停。"));
      return;
    }
    const timeout = window.setTimeout(() => {
      signal?.removeEventListener("abort", abort);
      resolve();
    }, milliseconds);
    const abort = () => {
      window.clearTimeout(timeout);
      reject(new Error("LeRobot 分片传输已暂停。"));
    };
    signal?.addEventListener("abort", abort, { once: true });
  });
}

async function putPartThroughPlatformWithRetry(
  scope: IngestScope,
  root: string,
  importId: string,
  binding: LeRobotTargetBinding,
  sourcePath: string,
  multipartUploadId: string,
  partNumber: number,
  blob: Blob,
  signal?: AbortSignal,
  onProgress?: (loaded: number) => void,
): Promise<void> {
  for (
    let attempt = 1;
    attempt <= LEROBOT_PROXY_PART_MAX_ATTEMPTS;
    attempt += 1
  ) {
    if (attempt > 1) onProgress?.(0);
    try {
      await putPartThroughPlatform(
        scope,
        root,
        importId,
        binding,
        sourcePath,
        multipartUploadId,
        partNumber,
        blob,
        signal,
        onProgress,
      );
      return;
    } catch (error) {
      if (
        signal?.aborted ||
        attempt === LEROBOT_PROXY_PART_MAX_ATTEMPTS ||
        !retryableProxyPartError(error)
      ) {
        throw error;
      }
      await abortableDelay(retryDelayMs(error, attempt), signal);
    }
  }
}

async function inParallel<T>(
  values: readonly T[],
  limit: number,
  worker: (value: T) => Promise<void>,
  onFailure?: () => void,
): Promise<void> {
  let cursor = 0;
  let firstFailure: unknown;
  await Promise.all(
    Array.from({ length: Math.min(limit, values.length) }, async () => {
      while (cursor < values.length && firstFailure === undefined) {
        const index = cursor++;
        const value = values[index];
        if (value === undefined) continue;
        try {
          await worker(value);
        } catch (error) {
          if (firstFailure === undefined) {
            firstFailure = error;
            onFailure?.();
          }
        }
      }
    }),
  );
  if (firstFailure !== undefined) throw firstFailure;
}

function concurrencyGate(limit: number) {
  let active = 0;
  const waiting: Array<() => void> = [];

  const acquire = async () => {
    if (active < limit) {
      active += 1;
      return;
    }
    await new Promise<void>((resolve) => {
      waiting.push(() => {
        active += 1;
        resolve();
      });
    });
  };

  return async <T>(operation: () => Promise<T>): Promise<T> => {
    await acquire();
    try {
      return await operation();
    } finally {
      active -= 1;
      waiting.shift()?.();
    }
  };
}

export async function uploadNativeLeRobot(
  scope: IngestScope,
  selection: LeRobotFolderSelection,
  binding: LeRobotTargetBinding,
  onProgress: (progress: LeRobotUploadProgress) => void,
  resume: LeRobotUploadResume | null = null,
  options: {
    readonly signal?: AbortSignal;
    readonly batchId?: string;
    readonly onSession?: (resume: LeRobotUploadResume) => void;
  } = {},
): Promise<LeRobotImportAccepted> {
  const manifest = buildLeRobotImportManifest(selection, binding);
  const root = resourceRoot(scope);
  const grant = resume
    ? {
        schema_version: "lerobot-web-import-grant/v1" as const,
        import_id: resume.importId,
        batch_number: resume.batchNumber,
        assets: resume.assets,
      }
    : await request<ImportGrant>({
        method: "POST",
        path: root,
        scope,
        query: options.batchId ? { upload_batch_id: options.batchId } : undefined,
        body: manifest,
        cache: "no-store",
        signal: options.signal,
      });
  let transferMode: "direct" | "proxy" =
    import.meta.env.VITE_LEROBOT_UPLOAD_TRANSPORT === "proxy"
      ? "proxy"
      : (resume?.transferMode ?? "direct");
  const uploadResume = (): LeRobotUploadResume => ({
    importId: grant.import_id,
    batchNumber: grant.batch_number,
    assets: grant.assets,
    transferMode,
  });
  options.onSession?.(uploadResume());
  const grants = new Map(grant.assets.map((asset) => [asset.path, asset]));
  const isFreshServerGrant =
    !resume && grant.assets.some((asset) => asset.parts.length > 0);
  const grantReceivedAtMs = Date.now();

  const orderedFiles = [...selection.sourceFiles].sort((left, right) => {
    if (left.path === "meta/info.json") return 1;
    if (right.path === "meta/info.json") return -1;
    return left.path.localeCompare(right.path);
  });
  const primaryFiles = orderedFiles.filter(
    (source) => source.path !== "meta/info.json",
  );
  const trailingFiles = orderedFiles.filter(
    (source) => source.path === "meta/info.json",
  );

  const bytesByFile = new Map<string, number>();
  const activePaths = new Set<string>();
  let completedFiles = 0;
  let lastFailedPath: string | null = null;

  const totalUploadedBytes = () => {
    let total = 0;
    for (const value of bytesByFile.values()) total += value;
    return total;
  };
  const currentActivePath = () => {
    for (const path of activePaths) return path;
    return null;
  };
  const emitProgress = (stage: LeRobotUploadProgress["stage"]) => {
    onProgress({
      stage,
      transferMode,
      currentPath: stage === "committing" ? null : currentActivePath(),
      completedFiles,
      totalFiles: orderedFiles.length,
      uploadedBytes: totalUploadedBytes(),
      totalBytes: selection.sourceBytes,
    });
  };

  const runDirectPart = concurrencyGate(MAX_PARALLEL_PARTS);
  const runProxyPart = concurrencyGate(MAX_SAME_ORIGIN_PROXY_PARTS);
  let directVerified = false;
  let directProbe: Promise<boolean> | null = null;

  const transferController = new AbortController();
  const abortAll = () => transferController.abort();
  if (options.signal?.aborted) abortAll();
  else options.signal?.addEventListener("abort", abortAll, { once: true });

  const uploadFile = async (source: LeRobotSourceFile): Promise<void> => {
    const asset = grants.get(source.path);
    if (!asset?.multipart_upload_id) {
      lastFailedPath = source.path;
      throw new Error(`服务端没有为原始文件 ${source.path} 创建上传授权。`);
    }
    if (asset.completed) {
      bytesByFile.set(source.path, source.file.size);
      completedFiles += 1;
      emitProgress("uploading");
      return;
    }
    activePaths.add(source.path);
    try {
      const multipartUploadId = asset.multipart_upload_id;
      const plan = partPlan(source.file.size);
      const preauthorized = !resume
        ? usableInitialAuthorizations(asset, plan.partCount, grantReceivedAtMs)
        : null;
      const authorizations = preauthorized ?? new Map<number, PartAuthorization>();
      const uploadedPartNumbers = new Set<number>();
      let alreadyCompleted = false;

      if (
        preauthorized === null &&
        !(transferMode === "proxy" && isFreshServerGrant)
      ) {
        // Renew URLs just in time (and inspect resume progress on retries).
        for (
          let start = 1;
          start <= plan.partCount;
          start += AUTHORIZATION_BATCH_SIZE
        ) {
          const partNumbers = Array.from(
            {
              length: Math.min(
                AUTHORIZATION_BATCH_SIZE,
                plan.partCount - start + 1,
              ),
            },
            (_, index) => start + index,
          );
          const renewed = await request<{
            readonly path: string;
            readonly parts: readonly PartAuthorization[];
            readonly uploaded_part_numbers?: readonly number[];
            readonly completed: boolean;
          }>({
            method: "POST",
            path: `${root}/${encodeURIComponent(grant.import_id)}/assets:authorize-parts`,
            scope,
            body: {
              dataset_id: binding.datasetId,
              path: source.path,
              multipart_upload_id: multipartUploadId,
              part_numbers: partNumbers,
            },
            cache: "no-store",
            signal: transferController.signal,
          });
          if (renewed.completed) {
            alreadyCompleted = true;
            break;
          }
          renewed.parts.forEach((part) =>
            authorizations.set(part.part_number, part),
          );
          renewed.uploaded_part_numbers?.forEach((partNumber) =>
            uploadedPartNumbers.add(partNumber),
          );
        }
      }

      if (alreadyCompleted) {
        bytesByFile.set(source.path, source.file.size);
        completedFiles += 1;
        emitProgress("uploading");
        return;
      }

      const loadedByPart = new Map<number, number>(
        [...uploadedPartNumbers].map((partNumber) => {
          const start = (partNumber - 1) * plan.partSize;
          return [
            partNumber,
            Math.min(source.file.size, start + plan.partSize) - start,
          ];
        }),
      );
      const syncFileBytes = () => {
        let sum = 0;
        for (const value of loadedByPart.values()) sum += value;
        bytesByFile.set(source.path, sum);
      };
      syncFileBytes();
      emitProgress("uploading");

      const pendingPartNumbers = Array.from(
        { length: plan.partCount },
        (_, index) => index + 1,
      ).filter((partNumber) => !uploadedPartNumbers.has(partNumber));

      await inParallel(
        pendingPartNumbers,
        MAX_PARALLEL_PARTS,
        async (partNumber) => {
          const start = (partNumber - 1) * plan.partSize;
          const blob = source.file.slice(
            start,
            Math.min(source.file.size, start + plan.partSize),
          );
          const reportPartProgress = (loaded: number) => {
            if (transferController.signal.aborted) return;
            loadedByPart.set(partNumber, loaded);
            syncFileBytes();
            emitProgress("uploading");
          };

          if (transferMode === "direct" && !directVerified) {
            if (directProbe === null) {
              const probeAuth = authorizations.get(partNumber);
              if (!probeAuth) {
                throw new Error(
                  `原始文件 ${source.path} 缺少分片 ${partNumber} 授权。`,
                );
              }
              directProbe = (async () => {
                try {
                  await runDirectPart(() =>
                    putPart(
                      probeAuth,
                      blob,
                      reportPartProgress,
                      transferController.signal,
                    ),
                  );
                  directVerified = true;
                  reportPartProgress(blob.size);
                  return true;
                } catch {
                  if (transferController.signal.aborted) {
                    throw new Error("LeRobot 分片传输已暂停。");
                  }
                  transferMode = "proxy";
                  options.onSession?.(uploadResume());
                  loadedByPart.set(partNumber, 0);
                  syncFileBytes();
                  emitProgress("uploading");
                  return false;
                }
              })();
              const probeSucceeded = await directProbe;
              if (probeSucceeded) return;
            } else {
              await directProbe;
            }
          }

          if (transferMode === "direct") {
            let authorization = authorizations.get(partNumber);
            if (!authorization) {
              const renewed = await request<{
                readonly path: string;
                readonly parts: readonly PartAuthorization[];
                readonly uploaded_part_numbers?: readonly number[];
                readonly completed: boolean;
              }>({
                method: "POST",
                path: `${root}/${encodeURIComponent(grant.import_id)}/assets:authorize-parts`,
                scope,
                body: {
                  dataset_id: binding.datasetId,
                  path: source.path,
                  multipart_upload_id: multipartUploadId,
                  part_numbers: [partNumber],
                },
                cache: "no-store",
                signal: transferController.signal,
              });
              if (
                renewed.completed ||
                renewed.uploaded_part_numbers?.includes(partNumber)
              ) {
                reportPartProgress(blob.size);
                return;
              }
              authorization = renewed.parts.find(
                (item) => item.part_number === partNumber,
              );
              if (!authorization) {
                throw new Error(
                  `原始文件 ${source.path} 缺少分片 ${partNumber} 授权。`,
                );
              }
            }
            try {
              await runDirectPart(() =>
                putPart(
                  authorization!,
                  blob,
                  reportPartProgress,
                  transferController.signal,
                ),
              );
              reportPartProgress(blob.size);
              return;
            } catch {
              if (transferController.signal.aborted) {
                throw new Error("LeRobot 分片传输已暂停。");
              }
              transferMode = "proxy";
              options.onSession?.(uploadResume());
              loadedByPart.set(partNumber, 0);
              syncFileBytes();
              emitProgress("uploading");
            }
          }

          await runProxyPart(() =>
            putPartThroughPlatformWithRetry(
              scope,
              root,
              grant.import_id,
              binding,
              source.path,
              multipartUploadId,
              partNumber,
              blob,
              transferController.signal,
              reportPartProgress,
            ),
          );
          reportPartProgress(blob.size);
        },
        abortAll,
      );

      await request({
        method: "POST",
        path: `${root}/${encodeURIComponent(grant.import_id)}/assets:complete`,
        scope,
        body: {
          dataset_id: binding.datasetId,
          path: source.path,
          multipart_upload_id: multipartUploadId,
          size: source.file.size,
          part_count: plan.partCount,
        },
        signal: transferController.signal,
      });
      bytesByFile.set(source.path, source.file.size);
      completedFiles += 1;
      emitProgress("uploading");
    } catch (error) {
      if (lastFailedPath === null) lastFailedPath = source.path;
      throw error;
    } finally {
      activePaths.delete(source.path);
    }
  };

  try {
    if (primaryFiles.length > 0) {
      await inParallel(primaryFiles, MAX_PARALLEL_FILES, uploadFile, abortAll);
    }
    for (const source of trailingFiles) {
      await uploadFile(source);
    }
    emitProgress("committing");
    return await request<LeRobotImportAccepted>({
      method: "POST",
      path: `${root}/${encodeURIComponent(grant.import_id)}:commit`,
      scope,
      body: { manifest },
      signal: transferController.signal,
    });
  } catch (error) {
    const detail = error instanceof Error ? error.message : "未知上传错误";
    const failingPath = lastFailedPath ?? currentActivePath();
    throw new LeRobotUploadFailure(
      `${failingPath ? `文件 ${failingPath}` : "LeRobot 数据"}上传中断：${detail}`,
      uploadResume(),
      error,
    );
  } finally {
    options.signal?.removeEventListener("abort", abortAll);
  }
}
