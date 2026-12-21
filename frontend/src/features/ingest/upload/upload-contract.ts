import { isDomainError } from "../../../shared/api/domain-error";
import { friendlyErrorMessage } from "../../../shared/lib/error-copy";

export const MAX_MANIFEST_BYTES = 1024 * 1024;
export const MAX_PACKAGE_BYTES = 5 * 1024 ** 4;
export const MIN_MULTIPART_BYTES = 5 * 1024 ** 2;
export const MAX_MULTIPART_PARTS = 10_000;
export const AUTHORIZATION_BATCH_SIZE = 256;
export const MAX_LEROBOT_EPISODES = 10_000;

const GENERIC_CAPTURE_FILE =
  /^(?:raw|robot|recording|source|data)\.(?:mcap|bag)$/iu;

export interface UploadPartPlan {
  readonly partSize: number;
  readonly partCount: number;
  readonly partNumbers: readonly number[];
}

export interface LeRobotSourceFile {
  readonly file: File;
  /** Original path below the selected LeRobot root; this becomes the Raw object suffix. */
  readonly path: string;
}

export interface LeRobotFolderSelection {
  readonly format: "lerobot" | "mcap" | "rosbag";
  readonly version: string;
  readonly robotType: string;
  readonly rootDirectory: string;
  readonly info: Readonly<Record<string, unknown>>;
  readonly episodeCount: number;
  readonly sourceFiles: readonly LeRobotSourceFile[];
  readonly sourceBytes: number;
}

export class LocalLeRobotError extends Error {
  constructor(
    readonly code:
      | "LEROBOT_ROOT_AMBIGUOUS"
      | "LEROBOT_INFO_INVALID"
      | "LEROBOT_PROFILE_UNSUPPORTED"
      | "LEROBOT_LAYOUT_INCOMPLETE"
      | "LEROBOT_SOURCE_INCOMPLETE"
      | "LEROBOT_SOURCE_INVALID",
    message: string,
  ) {
    super(message);
    this.name = "LocalLeRobotError";
  }
}

export interface UploadProblemCopy {
  readonly title: string;
  readonly detail: string;
  readonly requestId: string | null;
  readonly retryable: boolean;
  readonly status: number | null;
  readonly problemCode: string | null;
}

export function planUploadParts(size: number): UploadPartPlan {
  if (!Number.isSafeInteger(size) || size <= 0 || size > MAX_PACKAGE_BYTES) {
    throw new RangeError("数据包不能为空，且大小不得超过 5 TiB。");
  }
  const partSize = Math.max(
    MIN_MULTIPART_BYTES,
    Math.ceil(size / MAX_MULTIPART_PARTS),
  );
  const partCount = Math.ceil(size / partSize);
  return {
    partSize,
    partCount,
    partNumbers: Array.from({ length: partCount }, (_, index) => index + 1),
  };
}

export function partBounds(
  partNumber: number,
  plan: UploadPartPlan,
  totalBytes: number,
) {
  const start = (partNumber - 1) * plan.partSize;
  return { start, end: Math.min(totalBytes, start + plan.partSize) };
}

export function findManifestFiles(files: readonly File[]): readonly File[] {
  return files.filter(
    (file) =>
      file.name.toLowerCase().endsWith(".json") &&
      /(?:^|[_-])(?:rollout[_-]?)?manifest(?:[_-]|\.|$)/iu.test(file.name),
  );
}

/** A topic-video manifest inventories sidecars for raw.mcap in the same directory. */
export async function findTopicVideoManifests(
  files: readonly File[],
  candidates: readonly File[],
): Promise<readonly File[]> {
  const byPath = new Map(files.map((file) => [selectedRelativePath(file), file]));
  const manifests: File[] = [];
  for (const file of candidates) {
    const path = selectedRelativePath(file);
    if (file.name !== "manifest.json" || !path) continue;
    const prefix = path.slice(0, -"manifest.json".length);
    const session = byPath.get(prefix + "session.json");
    if (!session || session.size > MAX_MANIFEST_BYTES || !byPath.has(prefix + "raw.mcap")) continue;
    try {
      if (JSON.parse(await readBrowserText(session))?.schema_version === "hc-topic-video/v1")
        manifests.push(file);
    } catch {
      // Other capture layouts can also have a session.json beside a rollout manifest.
    }
  }
  return manifests;
}

function normalizeRelativePath(value: string): string | null {
  const normalized = value.replaceAll("\\", "/").replace(/^\/+|\/+$/gu, "");
  if (!normalized || normalized.includes("\0")) return null;
  const segments = normalized.split("/");
  if (
    segments.some((segment) => !segment || segment === "." || segment === "..")
  )
    return null;
  return segments.join("/");
}


export function selectedRelativePath(file: File): string | null {
  const candidate = (file as File & { readonly webkitRelativePath?: string })
    .webkitRelativePath;
  return normalizeRelativePath(
    candidate && candidate.length > 0 ? candidate : file.name,
  );
}

const LEROBOT_DATA_PATH = /^data\/chunk-\d{3}\/file-\d{3}\.parquet$/u;
const LEROBOT_EPISODE_PATH =
  /^meta\/episodes\/chunk-\d{3}\/file-\d{3}\.parquet$/u;
const LEROBOT_VIDEO_PATH = /^videos\/([^/]+)\/chunk-\d{3}\/file-\d{3}\.mp4$/u;
const LEROBOT_HUGGING_FACE_TREE_PATH =
  /^\.cache\/huggingface\/trees\/([^/]+)\.json$/u;
const LEROBOT_TRANSIENT_SUFFIXES = [
  ".part",
  ".lock",
  ".incomplete",
  ".oss-download",
] as const;

function isLeRobotLocalCachePath(path: string): boolean {
  return path === ".cache" || path.startsWith(".cache/");
}

function isLeRobotTransientPath(path: string): boolean {
  return LEROBOT_TRANSIENT_SUFFIXES.some((suffix) => path.endsWith(suffix));
}

function completedPathForTransient(path: string): string | null {
  const suffix = LEROBOT_TRANSIENT_SUFFIXES.find((item) => path.endsWith(item));
  return suffix ? path.slice(0, -suffix.length) : null;
}

async function inspectHuggingFaceTree(
  entries: readonly { file: File; path: string }[],
  rootDirectory: string,
): Promise<{
  expectedCount: number;
  incompletePaths: readonly string[];
} | null> {
  const treeEntries = entries.filter(({ path }) =>
    LEROBOT_HUGGING_FACE_TREE_PATH.test(path),
  );
  const revision = rootDirectory.split("/").at(-1);
  const exactPath = revision
    ? `.cache/huggingface/trees/${revision}.json`
    : null;
  const treeEntry =
    treeEntries.find(({ path }) => path === exactPath) ??
    (treeEntries.length === 1 ? treeEntries[0] : undefined);
  if (!treeEntry || treeEntry.file.size > MAX_MANIFEST_BYTES) return null;

  let decoded: unknown;
  try {
    decoded = JSON.parse(await readBrowserText(treeEntry.file)) as unknown;
  } catch {
    return null;
  }
  if (typeof decoded !== "object" || decoded === null || Array.isArray(decoded))
    return null;
  const expectedFiles = (decoded as Record<string, unknown>).files;
  if (
    typeof expectedFiles !== "object" ||
    expectedFiles === null ||
    Array.isArray(expectedFiles)
  )
    return null;

  const actualSizes = new Map(
    entries
      .filter(
        ({ path }) =>
          !isLeRobotLocalCachePath(path) && !isLeRobotTransientPath(path),
      )
      .map(({ file, path }) => [path, file.size] as const),
  );
  const expected = Object.entries(expectedFiles as Record<string, unknown>);
  const incompletePaths: string[] = [];
  for (const [path, descriptor] of expected) {
    const normalized = normalizeRelativePath(path);
    if (
      normalized !== path ||
      typeof descriptor !== "object" ||
      descriptor === null ||
      Array.isArray(descriptor)
    )
      return null;
    const size = (descriptor as Record<string, unknown>).size;
    if (typeof size !== "number" || !Number.isSafeInteger(size) || size <= 0)
      return null;
    if (actualSizes.get(path) !== size) incompletePaths.push(path);
  }
  return { expectedCount: expected.length, incompletePaths };
}

async function readBrowserText(file: File): Promise<string> {
  if (typeof file.text === "function") return file.text();
  return new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () =>
      reject(reader.error ?? new Error("LEROBOT_FILE_READ_FAILED"));
    reader.onload = () =>
      resolve(typeof reader.result === "string" ? reader.result : "");
    reader.readAsText(file, "utf-8");
  });
}

/** Detect one native LeRobot v3 tree without rewriting any source file. */
export async function detectLeRobotFolder(
  files: readonly File[],
): Promise<LeRobotFolderSelection | null> {
  const entries = files
    .map((file) => ({ file, selectedPath: selectedRelativePath(file) }))
    .filter(
      (entry): entry is { file: File; selectedPath: string } =>
        entry.selectedPath !== null,
    );
  const infoEntries = entries.filter(({ selectedPath }) =>
    /(?:^|\/)meta\/info\.json$/u.test(selectedPath),
  );
  if (infoEntries.length === 0) return null;
  if (infoEntries.length !== 1) {
    throw new LocalLeRobotError(
      "LEROBOT_ROOT_AMBIGUOUS",
      `所选目录包含 ${infoEntries.length} 个 LeRobot meta/info.json；一次请选择一个原始数据集。`,
    );
  }
  const infoEntry = infoEntries[0];
  if (!infoEntry) return null;
  const marker = "meta/info.json";
  const rootDirectory = infoEntry.selectedPath
    .slice(0, -marker.length)
    .replace(/\/$/u, "");
  const sourcePrefix = rootDirectory ? `${rootDirectory}/` : "";
  const sourceEntries = entries
    .filter(({ selectedPath }) =>
      sourcePrefix ? selectedPath.startsWith(sourcePrefix) : true,
    )
    .map(({ file, selectedPath }) => ({
      file,
      path: sourcePrefix
        ? selectedPath.slice(sourcePrefix.length)
        : selectedPath,
    }));
  const sourcePathSet = new Set(sourceEntries.map(({ path }) => path));
  const incompletePaths = sourceEntries
    .filter(
      ({ path }) =>
        !isLeRobotLocalCachePath(path) &&
        isLeRobotTransientPath(path) &&
        !sourcePathSet.has(completedPathForTransient(path) ?? ""),
    )
    .map(({ path }) => path);
  if (incompletePaths.length > 0) {
    throw new LocalLeRobotError(
      "LEROBOT_SOURCE_INCOMPLETE",
      `检测到 ${incompletePaths.length} 个未完成的 LeRobot 下载文件（例如 ${incompletePaths[0]}）；请先完成或恢复下载，再重新选择目录。`,
    );
  }
  const huggingFaceTree = await inspectHuggingFaceTree(
    sourceEntries,
    rootDirectory,
  );
  if (huggingFaceTree && huggingFaceTree.incompletePaths.length > 0) {
    throw new LocalLeRobotError(
      "LEROBOT_SOURCE_INCOMPLETE",
      `Hugging Face revision 应有 ${huggingFaceTree.expectedCount} 个文件，当前缺少或大小不符 ${huggingFaceTree.incompletePaths.length} 个（例如 ${huggingFaceTree.incompletePaths[0]}）；请先完成或恢复下载。`,
    );
  }
  const sourceFiles = sourceEntries
    .filter(
      ({ path }) =>
        !isLeRobotLocalCachePath(path) && !isLeRobotTransientPath(path),
    )
    .sort((left, right) => left.path.localeCompare(right.path));
  if (
    sourceFiles.length === 0 ||
    sourceFiles.length > 10_000 ||
    sourceFiles.some(
      ({ file, path }) =>
        !path ||
        file.size <= 0 ||
        !Number.isSafeInteger(file.size) ||
        file.size > MAX_PACKAGE_BYTES,
    )
  ) {
    throw new LocalLeRobotError(
      "LEROBOT_SOURCE_INVALID",
      "LeRobot Raw 源文件必须非空、单文件不超过 5 TiB，且总文件数不超过 10000。",
    );
  }
  if (infoEntry.file.size > MAX_MANIFEST_BYTES) {
    throw new LocalLeRobotError(
      "LEROBOT_INFO_INVALID",
      "LeRobot meta/info.json 超过 1 MiB 上限。",
    );
  }
  let info: unknown;
  try {
    info = JSON.parse(await readBrowserText(infoEntry.file)) as unknown;
  } catch {
    throw new LocalLeRobotError(
      "LEROBOT_INFO_INVALID",
      "LeRobot meta/info.json 必须是有效的 UTF-8 JSON 对象。",
    );
  }
  if (typeof info !== "object" || info === null || Array.isArray(info)) {
    throw new LocalLeRobotError(
      "LEROBOT_INFO_INVALID",
      "LeRobot meta/info.json 根节点必须是 JSON 对象。",
    );
  }
  const metadata = info as Record<string, unknown>;
  const features = metadata.features;
  const episodeCount = metadata.total_episodes;
  if (
    metadata.codebase_version !== "v3.0" ||
    typeof metadata.fps !== "number" ||
    !Number.isFinite(metadata.fps) ||
    metadata.fps <= 0 ||
    metadata.fps > 240 ||
    typeof metadata.data_path !== "string" ||
    typeof features !== "object" ||
    features === null ||
    Array.isArray(features) ||
    !Number.isInteger(episodeCount) ||
    typeof episodeCount !== "number" ||
    episodeCount < 1 ||
    episodeCount > MAX_LEROBOT_EPISODES
  ) {
    throw new LocalLeRobotError(
      "LEROBOT_PROFILE_UNSUPPORTED",
      `请选择包含有效 fps、features 和 episode 数量的 LeRobot v3.0 原始目录（1–${MAX_LEROBOT_EPISODES} 个 episode）。`,
    );
  }
  const paths = new Set(sourceFiles.map(({ path }) => path));
  const cameraFeatures = new Set(
    sourceFiles.flatMap(({ path }) => {
      const match = LEROBOT_VIDEO_PATH.exec(path);
      return match?.[1] ? [match[1]] : [];
    }),
  );
  const declaredCameras = Object.entries(features as Record<string, unknown>)
    .filter(
      ([, value]) =>
        typeof value === "object" &&
        value !== null &&
        "dtype" in value &&
        value.dtype === "video",
    )
    .map(([key]) => key);
  if (
    (declaredCameras.length > 0 && typeof metadata.video_path !== "string") ||
    !paths.has("meta/info.json") ||
    !sourceFiles.some(({ path }) => LEROBOT_EPISODE_PATH.test(path)) ||
    !sourceFiles.some(({ path }) => LEROBOT_DATA_PATH.test(path)) ||
    declaredCameras.some((camera) => !cameraFeatures.has(camera))
  ) {
    throw new LocalLeRobotError(
      "LEROBOT_LAYOUT_INCOMPLETE",
      "LeRobot 原始目录缺少 episode 元数据、数据 Parquet 或元信息声明的相机 MP4。",
    );
  }
  return {
    format: "lerobot",
    version: "v3.0",
    robotType:
      typeof metadata.robot_type === "string" ? metadata.robot_type : "unknown",
    rootDirectory,
    info: metadata,
    episodeCount,
    sourceFiles,
    sourceBytes: sourceFiles.reduce((total, item) => total + item.file.size, 0),
  };
}

/** Select original capture files without requiring a platform processing manifest. */
export function detectOriginalCapture(
  files: readonly File[],
): LeRobotFolderSelection | null {
  const paths = files.map((file) => ({
    file,
    path: selectedRelativePath(file),
  }));
  const bag = paths.some(({ path }) => path?.toLowerCase().endsWith(".bag"));
  const ros2 =
    paths.some(({ path }) => path?.endsWith("metadata.yaml")) &&
    paths.some(({ path }) => /\.(db3|mcap)$/iu.test(path ?? ""));
  const mcap = paths.some(({ path }) => path?.toLowerCase().endsWith(".mcap"));
  if (!bag && !ros2 && !mcap) return null;
  if (
    paths.length > 10_000 ||
    paths.some(
      ({ file, path }) =>
        !path || file.size <= 0 || file.size > MAX_PACKAGE_BYTES,
    )
  ) {
    throw new LocalLeRobotError(
      "LEROBOT_SOURCE_INVALID",
      "请选择非空原始文件，单文件不超过 5 TiB，总文件数不超过 10000。",
    );
  }
  const first = paths[0]!.path!;
  const directory = first.includes("/")
    ? first.slice(0, first.indexOf("/"))
    : "";
  const sharedRoot =
    directory && paths.every(({ path }) => path!.startsWith(`${directory}/`));
  const strippedExposesGenericCapture =
    Boolean(sharedRoot) &&
    paths.some(({ path }) => {
      const stripped = path!.slice(directory.length + 1);
      return !stripped.includes("/") && GENERIC_CAPTURE_FILE.test(stripped);
    });
  const stripSharedRoot = Boolean(sharedRoot) && !strippedExposesGenericCapture;
  const sourceFiles = paths.map(({ file, path }) => ({
    file,
    path: stripSharedRoot ? path!.slice(directory.length + 1) : path!,
  }));
  if (new Set(sourceFiles.map((item) => item.path)).size !== sourceFiles.length)
    throw new LocalLeRobotError(
      "LEROBOT_SOURCE_INVALID",
      "文件路径重复，请选择完整目录。",
    );
  return {
    format: bag || ros2 ? "rosbag" : "mcap",
    version: "native",
    robotType: "unknown",
    rootDirectory: directory || files[0]!.name,
    info: {},
    episodeCount: 0,
    sourceFiles,
    sourceBytes: files.reduce((sum, file) => sum + file.size, 0),
  };
}

/** Discover independent upload packages inside an arbitrarily nested folder. */
export function formatBytes(value: number): string {
  if (!Number.isFinite(value) || value < 0) return "—";
  const units = ["B", "KiB", "MiB", "GiB", "TiB"] as const;
  let amount = value;
  let unit: (typeof units)[number] = units[0];
  for (const candidate of units.slice(1)) {
    if (amount < 1024) break;
    amount /= 1024;
    unit = candidate;
  }
  return `${amount >= 100 || unit === "B" ? amount.toFixed(0) : amount.toFixed(1)} ${unit}`;
}

export function formatDuration(seconds: number | null): string {
  if (seconds === null || !Number.isFinite(seconds) || seconds < 0)
    return "计算中";
  const rounded = Math.ceil(seconds);
  const hours = Math.floor(rounded / 3600);
  const minutes = Math.floor((rounded % 3600) / 60);
  const remaining = rounded % 60;
  if (hours > 0) return `${hours} 小时 ${minutes} 分`;
  if (minutes > 0) return `${minutes} 分 ${remaining} 秒`;
  return `${remaining} 秒`;
}

export function uploadProblemCopy(error: unknown): UploadProblemCopy {
  if (!isDomainError(error)) {
    return {
      title: "上传操作未完成",
      detail: "未能收到结果反馈，请刷新记录后重试。",
      requestId: null,
      retryable: false,
      status: null,
      problemCode: null,
    };
  }
  if (error.problemCode === "SOURCE_RECORDING_DUPLICATE") {
    return {
      title: "发现重复采集文件",
      detail: error.message,
      requestId: error.requestId,
      retryable: false,
      status: error.httpStatus,
      problemCode: error.problemCode,
    };
  }
  const statusCopy: Readonly<
    Record<number, { title: string; detail: string }>
  > = {
    401: {
      title: "登录状态已失效",
      detail: "请重新登录后继续，重复恢复上传队列不会使旧登录会话重新生效。",
    },
    403: {
      title: "当前授权不能上传",
      detail: "请确认项目、区域和上传权限后重试。",
    },
    409: {
      title: "数据包事实发生冲突",
      detail: "该数据包标识、内容或来源已存在冲突，请核对数据清单和上传记录。",
    },
    422: {
      title: "数据格式检查未通过",
      detail: "文件内容与格式要求不符，请检查文件后重新选择。",
    },
    429: {
      title: "请求频率受限",
      detail: "请按服务端重试提示等待，不要连续重复提交。",
    },
  };
  const fallback = statusCopy[error.httpStatus ?? 0];
  return {
    title:
      fallback?.title ??
      (error.httpStatus === 413 ? "数据包超过限制" : "上传操作未完成"),
    detail: friendlyErrorMessage(error, fallback?.detail ?? "操作未能完成，请刷新后重试"),
    requestId: error.requestId,
    retryable: error.retryable,
    status: error.httpStatus,
    problemCode: error.problemCode,
  };
}
