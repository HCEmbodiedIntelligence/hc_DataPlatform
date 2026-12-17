import { BatchQCDownload } from "../../../features/exports/BatchQCDownload";
import { Alert, Progress, Tag, Tooltip } from "antd";
import { useQuery } from "@tanstack/react-query";
import { z } from "zod";
import type { IngestScope } from "../../../entities/data-source";
import { request } from "../../../shared/api/http-client";
import { readableSourceTitle } from "../../../shared/lib/resource-labels";
import styles from "../../../features/ingest/upload/upload.module.css";

const batchWire = z.object({
  batch_id: z.string(),
  batch_number: z.number().int().positive().nullish(),
  status: z.string(),
  source_name: z.string(),
  total: z.number(),
  submitted: z.number(),
  failed: z.number(),
  first_failure: z.string().nullable().optional(),
  updated_at: z.string().nullable().optional(),
  created_at: z.string().nullable().optional(),
});
export type OssBatch = z.infer<typeof batchWire>;
export const batchKey = (scope: IngestScope) =>
  [
    "oss-import-batches",
    scope.organizationId,
    scope.projectId,
    scope.regionCode,
  ] as const;

function batchStatusMeta(batch: OssBatch): { label: string; color: string; active: boolean } {
  switch (batch.status) {
    case "PENDING":
      return { label: "已排队", color: "default", active: true };
    case "RUNNING":
      return { label: "正在提交", color: "processing", active: true };
    case "SUCCEEDED":
      return { label: "已完成", color: "success", active: false };
    case "CANCELLED":
      return { label: "已取消", color: "default", active: false };
    default:
      return { label: "提交异常", color: "error", active: false };
  }
}

function formatBatchTime(value: string | null | undefined): string {
  if (!value) return "—";
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime())
    ? value
    : new Intl.DateTimeFormat("zh-CN", {
        dateStyle: "short",
        timeStyle: "short",
      }).format(parsed);
}

export function OssBatchRecords({ scope }: { scope: IngestScope }) {
  const key = batchKey(scope);
  const batches = useQuery({
    queryKey: key,
    queryFn: async ({ signal }) => {
      return z.array(batchWire).parse(
        await request({
          method: "GET",
          scope,
          scopeMode: "explicit",
          signal,
          cache: "no-store",
          path: `/projects/${encodeURIComponent(scope.projectId)}/regions/${encodeURIComponent(scope.regionCode)}/lerobot-imports/oss:batches`,
        }),
      );
    },
    refetchInterval: (query) =>
      query.state.data?.some((row) =>
        ["PENDING", "RUNNING"].includes(row.status),
      )
        ? 3000
        : 15000,
  });
  if (batches.isError)
    return <Alert type="warning" showIcon title="后台导入记录暂时无法加载" />;
  if (!batches.data?.length) return null;
  return (
    <section className={styles.recordsPanel} aria-label="OSS 后台导入">
      <header>
        <div>
          <h2>OSS 后台导入</h2>
          <p>共 {batches.data.length} 条后台导入批次</p>
        </div>
      </header>
      <div className={styles.ossBatchList} role="list">
        {batches.data.map((batch) => {
          const done = batch.submitted + batch.failed;
          const percent = batch.total > 0 ? Math.round((100 * done) / batch.total) : 0;
          const meta = batchStatusMeta(batch);
          const timestamp = batch.updated_at ?? batch.created_at;
          const displaySource = readableSourceTitle(batch.source_name) ?? batch.source_name;
          return (
            <div key={batch.batch_id} className={styles.ossBatchRow} role="listitem">
              <div className={styles.ossBatchPrimary}>
                {batch.batch_number ? (
                  <span className={styles.ossBatchNum}>第 {batch.batch_number} 次</span>
                ) : null}
                <strong title={batch.source_name}>{displaySource}</strong>
                {batch.first_failure ? (
                  <Tooltip title={batch.first_failure}>
                    <span className={styles.ossBatchErrorHint}>首条失败：{batch.first_failure}</span>
                  </Tooltip>
                ) : null}
              </div>
              <div className={styles.ossBatchStatus}>
                <span className={styles.ossBatchCount}>
                  已提交 {batch.submitted}/{batch.total} 条
                  {batch.failed > 0 ? ` · 失败 ${batch.failed} 条` : ""}
                </span>
                <Tag color={meta.color}>{meta.label}</Tag>
                {meta.active ? (
                  <Progress
                    className={styles.ossBatchMiniProgress}
                    percent={percent}
                    size="small"
                    showInfo={false}
                    status={batch.failed ? "exception" : "active"}
                  />
                ) : null}
              </div>
              <div className={styles.ossBatchTime}>
                {timestamp ? <time dateTime={timestamp}>{formatBatchTime(timestamp)}</time> : "—"}
              </div>
              <div className={styles.ossBatchActions}>
                {batch.batch_number && !meta.active ? (
                  <BatchQCDownload scope={scope} number={batch.batch_number} />
                ) : null}
              </div>
            </div>
          );
        })}
      </div>
    </section>
  );
}
