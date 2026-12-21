import type { ColumnDef } from "@tanstack/react-table";
import { Checkbox } from "antd";
import { useMemo, useState } from "react";
import { DataTable } from "../../../shared/ui";
import { cacheRule } from "../cache-policies";
import type { LifecycleAuditEvent } from "../lifecycle-labels";
import styles from "../styles.module.css";

function friendlyAuditActor(actorId: string): string {
  if (/^(?:cache-lifecycle-worker|lifecycle-worker|retention-worker|system)$/iu.test(actorId.trim())) {
    return "系统自动清理";
  }
  if (actorId.trim() === "daily-pg-backup") {
    return "系统自动备份";
  }
  return actorId;
}
function AuditIdentity({ event }: Readonly<{ event: LifecycleAuditEvent }>) {
  return (
    <span className={styles.cellStack}>
      <span>执行方：{friendlyAuditActor(event.actor_id)}</span>
      <details>
        <summary>策略与请求标识</summary>
        <small>策略：{event.policy_id}</small>
        <small>请求：{event.request_id}</small>
      </details>
    </span>
  );
}

function AuditChange({ event }: Readonly<{ event: LifecycleAuditEvent }>) {
  if (event.action === "storage.database_backup.completed") {
    const d = event.details ?? {};
    const bytes = Number(d.backup_bytes ?? 0);
    const totalBytes = Number(d.total_backup_bytes ?? 0);
    return <span className={styles.cellStack}>
      <span>已备份 {(bytes / 1024 ** 2).toFixed(1)} MiB · 保留 {String(d.kept_backups ?? "—")} 份（共 {(totalBytes / 1024 ** 3).toFixed(2)} GiB）</span>
      <small>策略：近 {String(d.keep_daily_days ?? 7)} 天每日 + {String(d.keep_weekly_count ?? 4)} 周每周 · 清理 {String(d.deleted_backups ?? 0)} 份超期</small>
    </span>;
  }
  if (event.action === "storage.dataset_version.compacted") {
    const d = event.details ?? {};
    const bytes = Number(d.reclaimed_bytes ?? 0);
    return <span className={styles.cellStack}>
      <span>已清理 {Number(d.deleted_rows ?? 0).toLocaleString()} 条冗余投影{bytes > 0 ? `（约 ${(bytes / 1024 ** 2).toFixed(1)} MiB）` : ""}</span>
      <small>保留最近 {String(d.keep_latest_versions ?? 5)} 版 · 受保护 {String(d.protected_versions ?? "—")} 版 · 候选 {String(d.candidate_versions ?? "—")} 版</small>
    </span>;
  }
  if (event.action.endsWith(".expired")) {
    const detail = event.details ?? {};
    const bytes = Number(detail.reclaimed_bytes);
    return <span className={styles.cellStack}>
      <span>{detail.cache_action === "CLEAN_INVENTORY_DETAILS" ? `已精简 ${Number(detail.deleted_entries ?? 0).toLocaleString()} 条明细，保留 ${detail.summarized_snapshots ?? 0} 份汇总` : detail.cache_action === "CLEAN_INVENTORY_HISTORY" ? `已回收 ${detail.deleted_summaries ?? 0} 份历史汇总` : Number.isFinite(bytes) ? `已回收 ${(bytes / 1024 ** 2).toFixed(2)} MiB` : `已回收 ${detail.deleted_entries ?? 0} 项`}</span>
      <small>保留 {String(detail.minimum_age_days ?? "—")} 天 · 策略 v{String(detail.policy_version ?? "—")}</small>
    </span>;
  }
  return (
    <span className={styles.cellStack}>
      <span>
        {event.before_digest ?? "—"} → {event.after_digest ?? "—"}
      </span>
      <small>
        {String(event.details?.state ?? "状态未投影")} · v
        {String(event.details?.version ?? "—")}
      </small>
    </span>
  );
}

function isZeroCleanupEvent(event: LifecycleAuditEvent): boolean {
  if (!event.action.endsWith(".expired")) return false;
  const d = event.details ?? {};
  const bytes = Number(d.reclaimed_bytes ?? 0);
  const deletedEntries = Number(d.deleted_entries ?? 0);
  const deletedSummaries = Number(d.deleted_summaries ?? 0);
  return (
    (Number.isFinite(bytes) ? bytes <= 0 : true) &&
    (Number.isFinite(deletedEntries) ? deletedEntries <= 0 : true) &&
    (Number.isFinite(deletedSummaries) ? deletedSummaries <= 0 : true)
  );
}
export function LifecycleAuditTable({
  items,
  refreshing,
}: Readonly<{
  items: readonly LifecycleAuditEvent[];
  refreshing: boolean;
}>) {
  const [showNoop, setShowNoop] = useState(false);
  const noopCount = items.filter(isZeroCleanupEvent).length;
  const visibleItems = showNoop ? items : items.filter((e) => !isZeroCleanupEvent(e));
  const columns = useMemo<readonly ColumnDef<LifecycleAuditEvent, unknown>[]>(
    () => [
      {
        id: "time",
        header: "时间",
        size: 116,
        cell: ({ row }) => (
          <time dateTime={row.original.occurred_at ?? ""} tabIndex={0}>
            {row.original.occurred_at
              ? new Date(row.original.occurred_at).toLocaleString("zh-CN")
              : "—"}
          </time>
        ),
      },
      {
        id: "action",
        header: "事件",
        size: 142,
        cell: ({ row }) => <span>{row.original.action.endsWith(".expired") ? (cacheRule(String(row.original.details?.cache_action ?? "CLEAN_PROCESSING_CACHE"))?.label ?? "缓存") + "已回收" : ({ "storage.lifecycle_policy.created": "创建策略", "storage.lifecycle_policy.enabled": "启用策略", "storage.lifecycle_policy.paused": "暂停策略", "storage.lifecycle_policy.updated": "修改策略", "storage.database_backup.completed": "数据库自动备份", "storage.dataset_version.compacted": "自动压缩 · 历史版本快照" } as Record<string, string>)[row.original.action] ?? row.original.action}</span>,
      },
      {
        id: "identity",
        header: "策略 / 操作者 / 请求",
        size: 166,
        cell: ({ row }) => <AuditIdentity event={row.original} />,
      },
      {
        id: "change",
        header: "执行结果与变更",
        size: 176,
        cell: ({ row }) => <AuditChange event={row.original} />,
      },
    ],
    [],
  );

  return (
    <>
      {noopCount > 0 && (
        <div style={{ marginBottom: 8, display: "flex", justifyContent: "space-between", alignItems: "center" }}>
          <span style={{ color: "var(--hc-color-text-muted)", fontSize: 12 }}>
            {showNoop ? `已显示全部 ${items.length} 条记录` : `已隐藏 ${noopCount} 条无实际释放空间的空扫描记录`}
          </span>
          <Checkbox checked={showNoop} onChange={(e) => setShowNoop(e.target.checked)}>
            显示 0 MiB 记录
          </Checkbox>
        </div>
      )}
      <DataTable
        data={visibleItems}
        columns={columns}
        getRowId={(event) => event.audit_id}
        caption="生命周期变更审计"
        state={refreshing ? "loading" : undefined}
      />
    </>
  );
}
