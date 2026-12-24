export type OpenDownloadFolderResult =
  | { opened: true }
  | {
      opened: false;
      reason: "unsupported" | "blocked";
      hint: string;
      copiedFilename?: boolean;
    };

type FilePickerWindow = Window & {
  showOpenFilePicker?: (options?: {
    id?: string;
    startIn?: string;
    multiple?: boolean;
    types?: Array<{ description?: string; accept: Record<string, string[]> }>;
  }) => Promise<unknown[]>;
  showDirectoryPicker?: (options?: {
    id?: string;
    startIn?: string;
    mode?: "read" | "readwrite";
  }) => Promise<unknown>;
};

function downloadShortcut(): string {
  if (typeof navigator === "undefined") return "Ctrl+J";
  return /mac/iu.test(navigator.userAgent) ? "⌘+Shift+J" : "Ctrl+J";
}

async function copyFilename(filename?: string): Promise<boolean> {
  if (!filename || typeof navigator === "undefined" || !navigator.clipboard?.writeText) {
    return false;
  }
  try {
    await navigator.clipboard.writeText(filename);
    return true;
  } catch {
    return false;
  }
}

export function canOpenDownloadFolder(): boolean {
  if (typeof window === "undefined") return false;
  const browser = window as FilePickerWindow;
  return (
    typeof browser.showOpenFilePicker === "function" ||
    typeof browser.showDirectoryPicker === "function"
  );
}

export async function openDownloadFolder(
  filename?: string,
): Promise<OpenDownloadFolderResult> {
  let reason: "unsupported" | "blocked" = "unsupported";
  if (typeof window !== "undefined") {
    const browser = window as FilePickerWindow;
    if (typeof browser.showOpenFilePicker === "function") {
      try {
        await browser.showOpenFilePicker({
          id: "hc-downloads",
          startIn: "downloads",
          multiple: false,
          types: [
            {
              description: "ZIP 导出包",
              accept: { "application/zip": [".zip"] },
            },
          ],
        });
        return { opened: true };
      } catch (error) {
        if (error instanceof DOMException && error.name === "AbortError") {
          return { opened: true };
        }
        reason = "blocked";
      }
    } else if (typeof browser.showDirectoryPicker === "function") {
      try {
        await browser.showDirectoryPicker({
          id: "hc-downloads",
          startIn: "downloads",
          mode: "read",
        });
        return { opened: true };
      } catch (error) {
        if (error instanceof DOMException && error.name === "AbortError") {
          return { opened: true };
        }
        reason = "blocked";
      }
    }
  }
  const copiedFilename = await copyFilename(filename);
  const shortcut = downloadShortcut();
  const baseHint =
    reason === "blocked"
      ? `浏览器安全策略拦截了直接打开文件夹，请按 ${shortcut} 打开浏览器下载列表并点击“在文件夹中显示”`
      : `当前浏览器或 HTTP 地址不支持直接打开系统文件夹，请按 ${shortcut} 打开浏览器下载列表并点击“在文件夹中显示”`;
  return {
    opened: false,
    reason,
    copiedFilename,
    hint: copiedFilename
      ? `${baseHint}（已复制文件名：${filename}）。`
      : `${baseHint}。`,
  };
}
