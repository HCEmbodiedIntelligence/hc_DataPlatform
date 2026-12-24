import { transferLabel } from "../../shared/lib/ordered-transfer";
import type { Scope } from "../../shared/scope/model";
import { formatBytes } from "../ingest/upload/upload-contract";
import { exportArchiveName } from "./archive-name";
import { runExportTask } from "./export-tasks";
import { saveExportRecord } from "./export-history";
import { chooseExportFile, streamPackageArchive, triggerBrowserDownload, writeExportFile } from "./save-file";
import { exportToOss, type ExportDestination } from "./oss-export";
import { commandPackageJob, createPackageBatch, downloadPackageJob, loadPackageJob,
  type BatchMode, type PackageExportFilter, type PackageJob, type PackageSelection } from "./package-deliveries";
import {
  isPermanentDomainError,
  isTransientDeliveryError,
  MAX_NON_DOMAIN_POLL_ERRORS,
  MAX_TRANSIENT_AUTHORIZE_ERRORS,
  MAX_TRANSIENT_POLL_ERRORS,
  pollRetryDelayMs,
  sleepAbortable,
  withTransientDeliveryRetry,
} from "./poll-retry";

interface Options {
  scope: Scope;
  label: string;
  mode: BatchMode;
  mergeGripperIntoAction?: boolean;
  includeWaist?: boolean;
  valSplitRatio?: number | null;
  taskInstructionLang?: "en" | "zh";
  selections: PackageSelection[];
  filter?: PackageExportFilter;
  datasetNumbers?: ReadonlyMap<string, string>;
  destination: ExportDestination;
  action: "create" | "retry" | "download";
  saveMode?: "browser" | "picker";
  onSettledRequest?: () => void;
  job?: PackageJob;
  onJob: (job: PackageJob) => void;
  key: string;
}

const serverPhases: Record<string, string> = {
  queued: "排队中",
  verifying: "校验数据",
  projecting: "转换数据",
  archiving: "归档文件",
  uploading: "保存服务端归档",
};

export function startPackageExport(options: Options) {
  const { scope, mode, mergeGripperIntoAction, includeWaist, valSplitRatio, taskInstructionLang, selections, destination, filter, action, onJob, saveMode = "browser", onSettledRequest } = options;
  const data = options.job ? options.job.plan.members.map(member => member.data) : selections.map(item => item.data);
  const format = options.job
    ? options.job.plan.archive_format === "lerobot_collection_zip/1"
      ? options.job.plan.modalities
      : options.job.plan.archive_format === "lerobot_rgbd_collection_zip/1" ||
          options.job.plan.archive_format === "lerobot_rgbd_collection_zip/2" ||
          options.job.plan.archive_format === "lerobot_rgbd_collection_zip/3"
        ? "lerobot_rgbd"
        : options.job.plan.archive_format.split("_")[0]!
    : mode;
  const name = exportArchiveName(format, data.map(({ identity }) => options.datasetNumbers?.get(identity.dataset_id) ?? identity.dataset_id));
  return runExportTask(scope, transferLabel(options.label, data.length), destination, async control => {
    const { signal, checkpoint, report } = control;
    const usePicker = destination === "zip" && saveMode === "picker";
    const file = usePicker ? await chooseExportFile(name) : null;
    if (usePicker && !file) {
      onSettledRequest?.();
      return { kind: "cancelled" };
    }
    let job: PackageJob;
    try {
      await checkpoint();
      job = action === "create" ? await createPackageBatch(scope, selections, mode, options.key, signal, filter, { mergeGripperIntoAction, includeWaist, ...(valSplitRatio && valSplitRatio > 0 ? { valSplitRatio } : {}), ...(taskInstructionLang === "zh" ? { taskInstructionLang } : {}) })
        : action === "retry" ? await commandPackageJob(scope, options.job!, "retry", signal) : options.job!;
    } finally {
      onSettledRequest?.();
    }
    control.setJobId(job.job_id);
    let pollErrors = 0;
    while (true) {
      signal.throwIfAborted();
      control.setJobId(job.job_id);
      onJob(job);
      if (job.status !== "RUNNING" && job.status !== "PENDING") break;
      if (job.phase === "uploading" && job.size_bytes) {
        report(
          `服务器正在保存服务端归档 · ${formatBytes(job.uploaded_bytes)} / ${formatBytes(job.size_bytes)}`,
          job.uploaded_bytes,
          job.size_bytes,
        );
      } else if (job.total_files) {
        report(
          `服务器正在${serverPhases[job.phase] ?? "处理"} · ${job.processed_files}/${job.total_files} 个文件`,
          job.processed_files,
          job.total_files,
        );
      } else {
        report(`服务器正在${serverPhases[job.phase] ?? "处理"}…`);
      }
      let pollDelayMs = 1500;
      try {
        await checkpoint();
        job = await loadPackageJob(scope, job, signal);
        pollErrors = 0;
      } catch (error) {
        signal.throwIfAborted();
        if (isPermanentDomainError(error)) throw error;
        const transient = isTransientDeliveryError(error);
        const limit = transient ? MAX_TRANSIENT_POLL_ERRORS : MAX_NON_DOMAIN_POLL_ERRORS;
        if (++pollErrors >= limit) throw error;
        pollDelayMs = transient ? pollRetryDelayMs(pollErrors, error) : 1500;
        report(
          transient
            ? `服务短暂不可用，正在重试读取导出进度（${pollErrors}/${limit - 1}）…`
            : "暂时无法读取导出进度，正在重试",
        );
      }
      if (job.status === "RUNNING" || job.status === "PENDING")
        await sleepAbortable(pollDelayMs, signal);
    }
    if (job.status !== "READY") throw new Error(`服务端任务${job.status === "CANCELLED" ? "已取消" : "失败"} · ${job.error_code ?? job.status}`);
    await checkpoint();
    const exportFilter = action !== "download" ? filter : undefined;
    if (destination === "oss") {
      const result = await exportToOss(scope, { kind: "job", job_id: job.job_id, ...(exportFilter && { export_filter: exportFilter }) },
        signal, bytes => report(`已上传到 OSS ${formatBytes(bytes)}`));
      signal.throwIfAborted();
      saveExportRecord(scope, { source: "job", jobId: job.job_id, uri: result.uri });
      return result;
    }
    const authorize = () => downloadPackageJob(scope, job, signal, exportFilter?.stage === "qc_passed" ? exportFilter : undefined);
    const grant = await withTransientDeliveryRetry(authorize, {
      signal,
      checkpoint,
      onRetry: (attempt) =>
        report(`服务短暂不可用，正在重试获取下载链接（${attempt}/${MAX_TRANSIENT_AUTHORIZE_ERRORS}）…`),
    });
    signal.throwIfAborted();
    if (!file) {
      const savedName = triggerBrowserDownload(grant.url, name);
      saveExportRecord(scope, { source: "job", jobId: job.job_id, filename: savedName });
      return {
        kind: "saved",
        filename: savedName,
        message: `已开始浏览器直连下载：${savedName}（${formatBytes(grant.size_bytes)}）`,
      };
    }
    let lastReport = 0;
    await writeExportFile(file, signal, writer => streamPackageArchive(writer, grant, job.plan.members.length, authorize, signal, bytes => {
      if (performance.now() - lastReport > 150 || bytes === grant.size_bytes) {
        report(`已下载 ${formatBytes(bytes)} / ${formatBytes(grant.size_bytes)}`, bytes, grant.size_bytes);
        lastReport = performance.now();
      }
    }, checkpoint), async () => { await checkpoint(); control.saving(); });
    saveExportRecord(scope, { source: "job", jobId: job.job_id, filename: file.name });
    return { kind: "saved", filename: file.name, message: `已保存到所选位置：${file.name}` };
  });
}
