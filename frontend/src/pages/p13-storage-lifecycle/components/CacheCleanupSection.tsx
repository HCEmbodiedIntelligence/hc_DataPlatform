import { Alert, Button, Popconfirm, Space, Tag } from "antd";
import { RefreshCw, Trash2 } from "lucide-react";
import type {
  CacheCleanupPreview,
  CacheCleanupRunResponse,
} from "../../../features/lifecycle/api";
import { isDomainError } from "../../../shared/api/domain-error";
import { formatCleanupBytes } from "../lifecycle-labels";
import styles from "../styles.module.css";

export interface CacheCleanupSectionProps {
  readonly canManage: boolean;
  readonly disabled?: boolean;
  readonly preview: CacheCleanupPreview | undefined;
  readonly previewLoading: boolean;
  readonly previewError: unknown;
  readonly running: boolean;
  readonly runResult: CacheCleanupRunResponse | undefined;
  readonly runError: unknown;
  readonly onRefresh: () => void;
  readonly onRun: () => void;
}

export function CacheCleanupSection({
  canManage,
  disabled = false,
  preview,
  previewLoading,
  previewError,
  running,
  runResult,
  runError,
  onRefresh,
  onRun,
}: CacheCleanupSectionProps) {
  const totalBytes = preview?.total_reclaimable_bytes ?? 0;
  const totalObjects = preview?.total_object_count ?? 0;

  return (
    <section
      className={styles.dataSection}
      aria-labelledby="cache-cleanup-preview-title"
    >
      <div className={styles.sectionHeading}>
        <div>
          <h3 id="cache-cleanup-preview-title">可回收缓存预估与立即清理</h3>
          <span>
            {preview
              ? `当前可回收约 ${formatCleanupBytes(totalBytes)}（${totalObjects} 个对象）`
              : previewLoading
                ? "正在扫描可回收缓存..."
                : "查看各缓存类别当前可回收空间"}
          </span>
        </div>
        <Space size="small">
          <Button
            size="small"
            icon={<RefreshCw aria-hidden="true" size={14} />}
            loading={previewLoading}
            disabled={disabled || running}
            onClick={onRefresh}
          >
            刷新预估
          </Button>
          <Popconfirm
            title="确认立即执行缓存清理？"
            description="将按已启用的生命周期策略立即回收过期派生缓存与退役片段（保留 Raw 与数据清单）。"
            okText="确认清理"
            cancelText="取消"
            disabled={disabled || !canManage || running}
            onConfirm={onRun}
          >
            <Button
              type="primary"
              danger
              size="small"
              icon={<Trash2 aria-hidden="true" size={14} />}
              loading={running}
              disabled={disabled || !canManage}
            >
              立即清理
            </Button>
          </Popconfirm>
        </Space>
      </div>

      {previewError ? (
        <Alert
          className={styles.operationAlert}
          type="warning"
          showIcon
          title="可回收缓存预估加载失败"
          description={
            isDomainError(previewError)
              ? previewError.message
              : "暂无法读取可回收缓存预估。"
          }
        />
      ) : null}

      {runError ? (
        <Alert
          className={styles.operationAlert}
          type="error"
          showIcon
          title="立即清理执行失败"
          description={
            isDomainError(runError)
              ? runError.message
              : "执行缓存清理时发生错误。"
          }
        />
      ) : null}

      {runResult ? (
        <Alert
          className={styles.operationAlert}
          type="success"
          showIcon
          title="缓存清理已完成"
          description={`${runResult.summary}（耗时 ${runResult.duration_ms} ms，释放 ${formatCleanupBytes(runResult.reclaimed_bytes)}）`}
        />
      ) : null}

      {preview ? (
        <div
          style={{
            display: "grid",
            gridTemplateColumns: "repeat(auto-fit, minmax(210px, 1fr))",
            gap: "12px",
            padding: "12px",
          }}
        >
          {preview.categories.map((item) => (
            <div
              key={item.category}
              style={{
                border: "1px solid var(--hc-color-border-subtle, #e5e7eb)",
                borderRadius: "8px",
                padding: "10px 12px",
                display: "grid",
                gap: "4px",
              }}
            >
              <div
                style={{
                  display: "flex",
                  justifyContent: "space-between",
                  alignItems: "center",
                  gap: "8px",
                }}
              >
                <strong>{item.label}</strong>
                <Tag color={item.policy_enabled ? "blue" : "default"}>
                  {item.policy_enabled
                    ? `保留 ${item.minimum_age_days ?? 0} 天`
                    : "未启用策略"}
                </Tag>
              </div>
              <div style={{ fontSize: "15px", fontWeight: 650 }}>
                {formatCleanupBytes(item.reclaimable_bytes)}
              </div>
              <small style={{ color: "var(--hc-color-text-muted)" }}>
                对象 {item.object_count} 个 · 条目 {item.item_count} 条
              </small>
              <small style={{ color: "var(--hc-color-text-muted)" }}>
                {item.description}
              </small>
            </div>
          ))}
        </div>
      ) : null}
    </section>
  );
}
