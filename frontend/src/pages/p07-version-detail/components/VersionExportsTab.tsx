import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, Button } from "antd";
import type { DatasetId } from "../../../entities/dataset";
import type { DatasetVersionId } from "../../../entities/dataset-version";
import { RegionState } from "../../../features/datasets/components/RegionState";
import {
  authorizePublishedExportDownload,
  cancelPublishedExport,
  createPublishedExport,
  fetchPublishedExport,
  retryPublishedExport,
  type PublishedExportFormat,
} from "../../../features/exports/api";
import { exportDownloadName } from "../../../features/exports/download";
import { useExportFormats } from "../../../features/exports/use-export-formats";
import { useFileDownload } from "../../../shared/lib/use-file-download";
import { StatusTag } from "../../../shared/ui";
import styles from "../styles.module.css";
import { idempotencyKey, MutationError } from "./VersionDetailShared";

export interface VersionExportsTabProps {
  readonly active: boolean;
  readonly valid: boolean;
  readonly canExport: boolean;
  readonly scopeKey: string;
  readonly projectId: string | undefined;
  readonly datasetId: DatasetId;
  readonly versionId: DatasetVersionId;
  readonly exportJobId: string | undefined;
  readonly refreshSignal: number;
  readonly onSelectExportJob: (jobId: string) => void;
  readonly onFetchingChange?: (fetching: boolean) => void;
}

export function VersionExportsTab({
  active,
  valid,
  canExport,
  scopeKey,
  projectId,
  datasetId,
  versionId,
  exportJobId,
  refreshSignal,
  onSelectExportJob,
  onFetchingChange,
}: Readonly<VersionExportsTabProps>) {
  const queryClient = useQueryClient();
  const [exportFormatSelection, setExportFormatSelection] =
    useState<PublishedExportFormat | null>(null);
  const [downloadFeedback, setDownloadFeedback] = useState<string | null>(null);

  const exportTarget = {
    projectId: projectId ?? "",
    datasetId,
    datasetVersion: versionId,
  };
  const formats = useExportFormats(
    scopeKey,
    projectId,
    valid && active && canExport,
  );
  const availableFormats = (formats.data ?? []).filter((item) => item.available);
  const selectedFormat =
    availableFormats.find((item) => item.format === exportFormatSelection) ??
    availableFormats[0];
  const exportFormat = selectedFormat?.format ?? "";

  const exportJob = useQuery({
    queryKey: ["published-export", scopeKey, datasetId, versionId, exportJobId],
    queryFn: ({ signal }) =>
      fetchPublishedExport({
        ...exportTarget,
        jobId: exportJobId!,
        signal,
      }),
    enabled:
      valid &&
      active &&
      canExport &&
      typeof exportJobId === "string" &&
      exportJobId.length > 0,
    staleTime: 0,
    refetchInterval: (query) =>
      query.state.data?.status === "PENDING" ||
      query.state.data?.status === "RUNNING"
        ? 2_000
        : false,
  });

  const fetching = formats.isFetching || exportJob.isFetching;
  useEffect(() => {
    onFetchingChange?.(active && fetching);
  }, [active, fetching, onFetchingChange]);

  useEffect(() => {
    if (refreshSignal === 0 || !active || !canExport) return;
    void formats.refetch();
    if (typeof exportJobId === "string" && exportJobId.length > 0) {
      void exportJob.refetch();
    }
  }, [refreshSignal]); // eslint-disable-line react-hooks/exhaustive-deps

  const startExport = useMutation({
    mutationFn: (format: PublishedExportFormat) => {
      const option = availableFormats.find((item) => item.format === format);
      if (!formats.isSuccess || !option)
        throw new Error("请选择当前可用的导出格式。");
      return createPublishedExport({
        ...exportTarget,
        format,
        implementationVersion: option.implementation_version,
        idempotencyKey: idempotencyKey("published-export"),
      });
    },
    onSuccess: (created) => {
      setDownloadFeedback(null);
      queryClient.setQueryData(
        ["published-export", scopeKey, datasetId, versionId, created.job_id],
        created,
      );
      onSelectExportJob(created.job_id);
    },
  });

  const cancelExport = useMutation({
    mutationFn: (jobId: string) =>
      cancelPublishedExport({ ...exportTarget, jobId }),
    onSuccess: (cancelled) => {
      setDownloadFeedback(null);
      queryClient.setQueryData(
        ["published-export", scopeKey, datasetId, versionId, cancelled.job_id],
        cancelled,
      );
    },
  });

  const retryExport = useMutation({
    mutationFn: (jobId: string) =>
      retryPublishedExport({
        ...exportTarget,
        jobId,
        idempotencyKey: idempotencyKey("published-export-retry"),
      }),
    onSuccess: (retried) => {
      setDownloadFeedback(null);
      queryClient.setQueryData(
        ["published-export", scopeKey, datasetId, versionId, retried.job_id],
        retried,
      );
      onSelectExportJob(retried.job_id);
    },
  });

  const downloadExport = useFileDownload(
    JSON.stringify([scopeKey, datasetId, versionId]),
  );

  async function savePublishedExport() {
    const job = exportJob.data;
    if (!job) return;
    setDownloadFeedback(null);
    const name = exportDownloadName(
      `${datasetId}-${versionId}`,
      job.result?.media_type ?? "",
    );
    const saved = await downloadExport.save(name, async () => {
      const grant = await authorizePublishedExportDownload({
        ...exportTarget,
        jobId: job.job_id,
      });
      return { url: grant.download_url, sha256: grant.artifact_content_hash };
    });
    if (saved) setDownloadFeedback(`已保存到所选位置：${saved}`);
  }

  if (!active) return null;

  return (
    <section className={styles.section}>
      <div className={styles.sectionHeader}>
        <div>
          <h2>导出</h2>
        </div>
        <div className={styles.actions}>
          <label className={styles.filterField}>
            导出格式
            <select
              aria-label="导出格式"
              value={exportFormat}
              disabled={
                !canExport ||
                !formats.isSuccess ||
                !selectedFormat ||
                startExport.isPending
              }
              onChange={(event) =>
                setExportFormatSelection(
                  event.target.value as PublishedExportFormat,
                )
              }
            >
              {!selectedFormat ? (
                <option value="">请选择可用格式</option>
              ) : null}
              {(formats.data ?? []).map((item) => (
                <option
                  key={item.format}
                  value={item.format}
                  disabled={!item.available}
                >
                  {item.display_name}
                </option>
              ))}
            </select>
          </label>
          <Button
            type="primary"
            disabled={
              !canExport ||
              !formats.isSuccess ||
              !selectedFormat ||
              startExport.isPending
            }
            loading={startExport.isPending}
            onClick={() => startExport.mutate(exportFormat)}
          >
            {startExport.isPending ? "正在创建导出任务…" : "创建导出任务"}
          </Button>
        </div>
      </div>
      {!canExport ? (
        <RegionState
          state="forbidden"
          message="需要当前项目的数据集发布权限才能创建、查询或下载导出。"
        />
      ) : null}
      {canExport && formats.isPending ? (
        <RegionState state="first-loading" title="正在读取导出格式" />
      ) : null}
      {canExport && formats.isError ? (
        <RegionState
          state="partial-error"
          message="无法读取导出格式。"
          onRetry={() => void formats.refetch()}
        />
      ) : null}
      {formats.isSuccess && availableFormats.length === 0 ? (
        <RegionState state="empty" message="当前没有可用的导出格式。" />
      ) : null}
      {startExport.isError ? (
        <MutationError
          error={startExport.error}
          onRetry={() => startExport.mutate(exportFormat)}
        />
      ) : null}
      {!exportJobId ? (
        <RegionState
          state="empty"
          message="尚未选择导出任务。创建后会保留可刷新的任务状态链接。"
        />
      ) : exportJob.isPending ? (
        <RegionState state="first-loading" title="正在读取导出任务" />
      ) : exportJob.isError ? (
        <MutationError
          error={exportJob.error}
          onRetry={() => void exportJob.refetch()}
        />
      ) : exportJob.data ? (
        <div className={styles.exportJob} aria-label="导出任务状态">
          <div className={styles.exportFacts}>
            <span>任务</span>
            <code>{exportJob.data.job_id}</code>
            <span>状态</span>
            <StatusTag
              status={exportJob.data.status}
              tone={
                exportJob.data.status === "SUCCEEDED"
                  ? "success"
                  : exportJob.data.status === "FAILED"
                    ? "danger"
                    : exportJob.data.status === "CANCELLED"
                      ? "neutral"
                      : "info"
              }
              known
            />
            <span>阶段</span>
            <strong>{exportJob.data.stage}</strong>
            <span>进度</span>
            <strong>
              {exportJob.data.progress.completed_phases}/
              {exportJob.data.progress.total_phases} ·{" "}
              {exportJob.data.progress.phase}
            </strong>
            <span>格式</span>
            <strong>{exportJob.data.format}</strong>
            <span>更新时间</span>
            <time dateTime={exportJob.data.updated_at}>
              {new Date(exportJob.data.updated_at).toLocaleString()}
            </time>
          </div>
          {exportJob.data.status === "PENDING" ||
          exportJob.data.status === "RUNNING" ? (
            <p role="status">
              已完成 {exportJob.data.progress.completed_phases}/
              {exportJob.data.progress.total_phases}个真实导出阶段；页面会自动刷新。
            </p>
          ) : null}
          {exportJob.data.result ? (
            <p>
              已验证 {exportJob.data.result.row_count} 行 ·{" "}
              <code>{exportJob.data.result.artifact_content_hash.slice(0, 16)}…</code>
            </p>
          ) : null}
          {exportJob.data.status === "FAILED" ? (
            <Alert
              type="error"
              showIcon
              message={exportJob.data.error_code ?? "导出失败"}
              description={exportJob.data.error_message ?? "导出工作流未能完成。"}
            />
          ) : null}
          <div className={styles.actions}>
            {(exportJob.data.status === "PENDING" ||
              exportJob.data.status === "RUNNING") && (
              <Button
                danger
                loading={cancelExport.isPending}
                onClick={() => cancelExport.mutate(exportJob.data.job_id)}
              >
                取消导出
              </Button>
            )}
            {(exportJob.data.status === "FAILED" ||
              exportJob.data.status === "CANCELLED") && (
              <Button
                type="primary"
                loading={retryExport.isPending}
                onClick={() => retryExport.mutate(exportJob.data.job_id)}
              >
                重试导出
              </Button>
            )}
            {exportJob.data.status === "SUCCEEDED" && (
              <Button
                type="primary"
                loading={Boolean(downloadExport.pending)}
                onClick={() => void savePublishedExport()}
              >
                {Boolean(downloadExport.pending)
                  ? "正在申请下载授权…"
                  : "下载导出文件"}
              </Button>
            )}
          </div>
          {cancelExport.isError ? (
            <MutationError
              error={cancelExport.error}
              onRetry={() => cancelExport.mutate(exportJob.data.job_id)}
            />
          ) : null}
          {retryExport.isError ? (
            <MutationError
              error={retryExport.error}
              onRetry={() => retryExport.mutate(exportJob.data.job_id)}
            />
          ) : null}
          {downloadExport.error ? (
            <MutationError
              error={downloadExport.error}
              onRetry={() => void savePublishedExport()}
            />
          ) : null}
          {downloadFeedback ? <p role="status">{downloadFeedback}</p> : null}
        </div>
      ) : null}
    </section>
  );
}
