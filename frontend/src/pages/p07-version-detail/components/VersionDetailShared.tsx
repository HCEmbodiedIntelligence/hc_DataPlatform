import { Button, Typography } from "antd";
import type { DatasetId } from "../../../entities/dataset";
import type {
  DatasetVersion,
  DatasetVersionId,
} from "../../../entities/dataset-version";
import { RegionState } from "../../../features/datasets/components/RegionState";
import { datasetRegionStateForError } from "../../../features/datasets/components/error-state";
import { isDomainError } from "../../../shared/api/domain-error";
import { useAsyncJob } from "../../../shared/jobs/use-async-job";
import { StatusTag } from "../../../shared/ui";
import styles from "../styles.module.css";

export type Severity = "LOW" | "MEDIUM" | "HIGH" | "CRITICAL";

export function idempotencyKey(prefix: string): string {
  return (
    globalThis.crypto?.randomUUID?.() ??
    `${prefix}-${Date.now()}-${Math.random().toString(36).slice(2)}`
  );
}

export function rangeIsValid(
  startNs: string,
  endNs: string,
  lower: string,
  upper: string,
): boolean {
  if (!/^\d+$/.test(startNs) || !/^\d+$/.test(endNs)) return false;
  return (
    BigInt(startNs) >= BigInt(lower) &&
    BigInt(endNs) <= BigInt(upper) &&
    BigInt(startNs) < BigInt(endNs)
  );
}

export function formText(form: FormData, key: string): string {
  const value = form.get(key);
  return typeof value === "string" ? value : "";
}

export function versionStatusTone(status: DatasetVersion["status"]) {
  return status === "READY"
    ? "success"
    : status === "RETURNED"
      ? "danger"
      : "info";
}

export function JobStatus({ jobId }: { jobId: string }) {
  const job = useAsyncJob(jobId);
  if (job.isPending)
    return <RegionState state="first-loading" title="任务已接受" />;
  if (job.isError)
    return (
      <RegionState
        state={datasetRegionStateForError(job.error)}
        message={job.error instanceof Error ? job.error.message : undefined}
        onRetry={() => void job.refetch()}
      />
    );
  return (
    <section className={styles.section} aria-label="异步任务状态">
      <h2>异步任务</h2>
      <p>
        <code>{jobId}</code> · {job.data.status} · {job.connectionStatus}
      </p>
      {job.data.status === "FAILED" ? (
        <RegionState
          state="partial-error"
          message="任务失败；Version 事实未被前端乐观改写。"
        />
      ) : null}
      {job.data.status === "SUCCEEDED" ? (
        <p role="status">任务已完成，正在刷新最终状态。</p>
      ) : null}
    </section>
  );
}

export function MutationError({
  error,
  onRetry,
}: Readonly<{ error: unknown; onRetry?: () => void }>) {
  const domain = isDomainError(error) ? error : null;
  return (
    <div>
      <RegionState
        state={datasetRegionStateForError(error)}
        message={error instanceof Error ? error.message : undefined}
        requestId={domain?.requestId}
        onRetry={onRetry}
      />
      {domain?.fieldErrors.length ? (
        <ul className={styles.fieldErrors} aria-label="字段错误">
          {domain.fieldErrors.map((item) => (
            <li key={`${item.path}:${item.code}`}>
              <code>{item.path}</code>：{item.message}
            </li>
          ))}
        </ul>
      ) : null}
    </div>
  );
}

export function VersionFactsInspector({
  versionId,
  datasetId,
  snapshotToken,
  schemaSnapshotId,
  operationalRevision,
  status,
  onOpenManifest,
  onOpenSchema,
}: Readonly<{
  versionId: DatasetVersionId;
  datasetId: DatasetId;
  snapshotToken: string;
  schemaSnapshotId?: string;
  operationalRevision: string;
  status: DatasetVersion["status"];
  onOpenManifest: () => void;
  onOpenSchema: () => void;
}>) {
  return (
    <div className={styles.versionFacts}>
      <Typography.Title level={2}>固定版本事实</Typography.Title>
      <dl>
        <dt>Version</dt>
        <dd title={versionId}>
          <code>{versionId}</code>
        </dd>
        <dt>Dataset</dt>
        <dd title={datasetId}>
          <code>{datasetId}</code>
        </dd>
        <dt>清单标识</dt>
        <dd title={snapshotToken}>
          <code>{snapshotToken}</code>
        </dd>
        <dt>数据结构</dt>
        <dd title={schemaSnapshotId ?? "切换到“数据结构”后加载"}>
          {schemaSnapshotId ?? "切换到“数据结构”后加载"}
        </dd>
        <dt>Operational</dt>
        <dd title={operationalRevision}>
          <code>{operationalRevision}</code>
        </dd>
        <dt>发布状态</dt>
        <dd>
          <StatusTag
            status={status}
            tone={versionStatusTone(status)}
            known={status !== "UNKNOWN"}
          />
        </dd>
      </dl>
      <Button type="primary" block onClick={onOpenManifest}>
        查看数据清单
      </Button>
      <Button block onClick={onOpenSchema}>
        查看数据结构
      </Button>
    </div>
  );
}

export function VersionSummaryBand({
  kind,
  status,
  deliveryStatus,
  snapshotToken,
  operationalRevision,
}: Readonly<{
  kind: DatasetVersion["kind"];
  status: DatasetVersion["status"];
  deliveryStatus?: DatasetVersion["deliveryStatus"];
  snapshotToken: string;
  operationalRevision: string;
}>) {
  return (
    <section className={styles.section}>
      <div className={styles.sectionHeader}>
        <div>
          <Typography.Title level={2}>版本概要</Typography.Title>
        </div>
      </div>
      <div className={styles.versionSummaryBand} aria-label="版本关键事实">
        <div>
          <span>类型</span>
          <strong>{kind}</strong>
        </div>
        <div>
          <span>状态</span>
          <StatusTag
            status={status}
            tone={versionStatusTone(status)}
            known={status !== "UNKNOWN"}
          />
        </div>
        <div>
          <span>Delivery</span>
          <StatusTag
            status={deliveryStatus ?? "NONE"}
            tone={
              deliveryStatus === "CANDIDATE_READY"
                ? "success"
                : deliveryStatus === "GENERATING"
                  ? "info"
                  : "neutral"
            }
            known={deliveryStatus !== "UNKNOWN"}
          />
        </div>
        <div>
          <span>Snapshot token</span>
          <code title={snapshotToken}>{snapshotToken}</code>
        </div>
        <div>
          <span>Operational revision</span>
          <code title={operationalRevision}>{operationalRevision}</code>
        </div>
      </div>
    </section>
  );
}
