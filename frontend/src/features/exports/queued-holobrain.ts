import { chooseExportFile, streamPackageArchive, writeExportFile } from "./save-file";
import type { Scope } from "../../shared/scope/model";
import { createPackageBatch, loadPackageJob, downloadPackageJob, type PackageData, type PackageExportFilter } from "./package-deliveries";
import { exportToOss, type ExportDestination } from "./oss-export";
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

export async function exportQueuedCollection(scope: Scope, data: PackageData[], mode: string, filter: PackageExportFilter,
  destination: ExportDestination, signal: AbortSignal, report: (message: string) => void,
  suggestedName: string, enter: () => Promise<void>, saving?: () => void, label = mode) {
  const phases: Record<string, string> = { queued: "排队", verifying: "校验数据", projecting: "转换数据",
    archiving: "生成压缩包", uploading: "保存服务端压缩包" };
  async function prepare() {
    await enter();
    signal.throwIfAborted();
    const started = performance.now();
    let job = await createPackageBatch(scope, data.map(ref => ({ data: ref, annotation: null })), mode,
      crypto.randomUUID(), signal, filter);
    let pollErrors = 0;
    let pollDelayMs = 1500;
    while (job.status === "PENDING" || job.status === "RUNNING") {
      let progress = job.total_files ? `，${job.processed_files}/${job.total_files} 个文件` : "";
      if (job.phase === "uploading" && job.size_bytes) {
        progress = `，${Math.floor(job.uploaded_bytes / 1048576)} / ${Math.ceil(job.size_bytes / 1048576)} MiB`;
      }
      if (pollErrors === 0) {
        report(`服务器正在${phases[job.phase] ?? "生成集合"}${progress}，已等待 ${Math.floor((performance.now() - started) / 1000)} 秒`);
      }
      await sleepAbortable(pollDelayMs, signal);
      signal.throwIfAborted();
      await enter();
      try {
        job = await loadPackageJob(scope, job, signal);
        pollErrors = 0;
        pollDelayMs = 1500;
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
    }
    if (job.status !== "READY") throw new Error(`${label} 集合生成失败（${job.error_code ?? job.status}）`);
    return job;
  }

  if (destination === "oss") {
    const job = await prepare();
    const receipt = await exportToOss(scope, { kind: "job", job_id: job.job_id, export_filter: filter }, signal,
      bytes => report(`已上传到 OSS ${Math.floor(bytes / 1048576)} MiB`));
    return { ...receipt, jobId: job.job_id };
  }

  const handle = await chooseExportFile(suggestedName);
  signal.throwIfAborted();
  if (!handle) return { kind: "cancelled" as const };
  const saved = await writeExportFile(handle, signal, async file => {
    const job = await prepare();
    await enter();
    const grant = await withTransientDeliveryRetry(
      () => downloadPackageJob(scope, job, signal, filter),
      {
        signal,
        checkpoint: enter,
        onRetry: (attempt) =>
          report(`服务短暂不可用，正在重试获取下载链接（${attempt}/${MAX_TRANSIENT_AUTHORIZE_ERRORS}）…`),
      },
    );
    const total = (grant.size_bytes / 1048576).toFixed(1);
    let lastReport = 0;
    report(`正在下载 ${label} 集合（0 / ${total} MiB）`);
    await streamPackageArchive(file, grant, job.plan.members.length, () => downloadPackageJob(scope, job, signal, filter), signal, bytes => {
      if (performance.now() - lastReport >= 200 || bytes === grant.size_bytes) {
        report(`正在下载 ${label} 集合（${(bytes / 1048576).toFixed(1)} / ${total} MiB）`);
        lastReport = performance.now();
      }
    }, enter, true);
    report(`校验通过，正在保存 ${label} ZIP…`);
    return { jobId: job.job_id, bytes: grant.size_bytes };
  }, async () => { await enter(); saving?.(); });
  return { kind: "saved" as const, filename: handle.name, ...saved };
}


export function exportHoloBrain(scope: Scope, data: PackageData[], filter: PackageExportFilter,
  destination: ExportDestination, signal: AbortSignal, report: (message: string) => void,
  suggestedName: string, enter: () => Promise<void>, saving?: () => void) {
  return exportQueuedCollection(scope, data, "holobrain", filter, destination, signal, report, suggestedName, enter, saving, "HoloBrain");
}
