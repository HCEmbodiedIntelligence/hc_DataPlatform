import type { BrowserSelectionMode } from "./components/UploadMethodPanel";
import {
  LocalLeRobotError,
  detectLeRobotFolder,
  detectOriginalCapture,
  findManifestFiles,
  findTopicVideoManifests,
  selectedRelativePath,
  type LeRobotFolderSelection,
} from "../../features/ingest/upload/upload-contract";

export type UploadFlowPhase =
  | "idle"
  | "folder_selected"
  | "confirming"
  | "queue_ready"
  | "uploading"
  | "completed";

export type UploadSourceChoice =
  | "BROWSER_MULTIPART"
  | "OBJECT_STORAGE_REFERENCE";

export interface LocalSelectionProblem {
  readonly code: string;
  readonly detail: string;
  readonly fileName: string | null;
}

export interface LocalUploadSelection {
  readonly sourceType: UploadSourceChoice;
  readonly browserSelectionMode: BrowserSelectionMode;
  readonly folderName: string;
  readonly files: readonly File[];
  readonly manifestFiles: readonly File[];
  readonly rawFiles: readonly File[];
  readonly lerobot: LeRobotFolderSelection | null;
  readonly totalLocalBytes: number;
  readonly declaredRawBytes: number;
  readonly objectStorageUri: string;
  readonly problems: readonly LocalSelectionProblem[];
}

export type UploadFlowState =
  | { readonly phase: "idle" }
  | { readonly phase: "folder_selected"; readonly folderName: string }
  | {
      readonly phase: "confirming";
      readonly selection: LocalUploadSelection;
      readonly preparedItemIds?: readonly string[];
    }
  | { readonly phase: "queue_ready" }
  | { readonly phase: "uploading" }
  | { readonly phase: "completed" };

export interface InspectLocalSelectionInput {
  readonly sourceType: UploadSourceChoice;
  readonly browserSelectionMode: BrowserSelectionMode;
  readonly files: readonly File[];
  readonly objectStorageUri: string;
}

function rootFolderName(files: readonly File[]): string {
  const path = files[0] ? selectedRelativePath(files[0]) : null;
  if (!path) return "未命名选择";
  const segments = path.split("/");
  return segments.length > 1 ? (segments[0] ?? "未命名选择") : "所选文件";
}

function problem(
  code: string,
  detail: string,
  fileName: string | null = null,
): LocalSelectionProblem {
  return { code, detail, fileName };
}

export async function inspectLocalUploadSelection(
  input: InspectLocalSelectionInput,
): Promise<LocalUploadSelection> {
  let manifestFiles = findManifestFiles(input.files);
  const rawFiles = input.files.filter((file) =>
    /\.(?:mcap|raw)$/iu.test(file.name),
  );
  const problems: LocalSelectionProblem[] = [];
  let lerobot: LeRobotFolderSelection | null = null;
  let lerobotInspectionFailed = false;

  if (
    input.sourceType === "BROWSER_MULTIPART" &&
    input.browserSelectionMode !== "package"
  ) {
    try {
      lerobot = await detectLeRobotFolder(input.files);
      if (!lerobot && manifestFiles.length > 0) {
        const recorderManifests = await findTopicVideoManifests(input.files, manifestFiles);
        if (recorderManifests.length === manifestFiles.length) {
          manifestFiles = [];
        } else if (recorderManifests.length > 0) {
          throw new LocalLeRobotError(
            "LEROBOT_SOURCE_INVALID",
            "请选择同一类采集数据。",
          );
        }
      }
      if (!lerobot && manifestFiles.length === 0) {
        lerobot = detectOriginalCapture(input.files);
      }
    } catch (error) {
      lerobotInspectionFailed = true;
      problems.push(
        problem(
          error instanceof LocalLeRobotError
            ? error.code
            : "LEROBOT_INFO_INVALID",
          error instanceof Error
            ? error.message
            : "LeRobot 原始目录无法在浏览器本地解析。",
        ),
      );
    }
  }

  if (!lerobot && !lerobotInspectionFailed) {
    problems.push(
      problem(
        "RAW_FORMAT_UNSUPPORTED",
        "请选择 MCAP、ROS bag 或包含 meta/info.json 的 LeRobot v3 数据目录。",
      ),
    );
  }

  return {
    sourceType: input.sourceType,
    browserSelectionMode: input.browserSelectionMode,
    folderName: rootFolderName(input.files),
    files: input.files,
    manifestFiles,
    rawFiles,
    lerobot,
    totalLocalBytes: input.files.reduce((total, file) => total + file.size, 0),
    declaredRawBytes: lerobot?.sourceBytes ?? 0,
    objectStorageUri: input.objectStorageUri,
    problems,
  };
}
