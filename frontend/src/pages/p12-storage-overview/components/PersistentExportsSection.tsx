import { useState } from "react";
import { Alert, Button, Popconfirm, Space, Table, Tag } from "antd";
import { Copy, Trash2 } from "lucide-react";
import type { CapacityScope } from "../../../features/storage-overview/capacity-api";
import {
  useDeletePersistentExport,
  usePersistentExports,
  type PersistentExportItem,
} from "../../../features/storage-overview/persistent-exports-api";
import { PageState } from "../../../shared/ui";
import { date, storageBytes } from "../task-storage-formatters";
import styles from "../task-storage.module.css";

export function PersistentExportsSection({
  scope,
  canManage,
  enabled = true,
  onDeleted,
}: {
  scope: CapacityScope;
  canManage: boolean;
  enabled?: boolean;
  onDeleted?: () => void;
}) {
  const exportsQuery = usePersistentExports(scope, enabled);
  const deleteExport = useDeletePersistentExport(scope);
  const [copiedKey, setCopiedKey] = useState<string | null>(null);
  const [lastReclaimed, setLastReclaimed] = useState<number | null>(null);
  const items = exportsQuery.data?.items ?? [];
  const totalBytes = items.reduce((sum, item) => sum + item.size_bytes, 0);

  const handleCopy = async (item: PersistentExportItem) => {
    try {
      await navigator.clipboard?.writeText(item.oss_uri);
      setCopiedKey(item.object_key);
    } catch {
      setCopiedKey(null);
    }
  };

  const handleDelete = (item: PersistentExportItem) => {
    deleteExport.mutate(item.object_key, {
      onSuccess: (result) => {
        setLastReclaimed(result.reclaimed_bytes);
        onDeleted?.();
      },
    });
  };

  return (
    <section id="persistent-exports-section" className={styles.taskCard} aria-label="持久化导出文件（OSS exports/）">
      <div className={styles.sectionHeading}>
        <div>
          <h2>持久化导出文件（OSS exports/）</h2>
          <p>
            保存到 OSS 的持久化导出压缩包会持续计费；确认下游不再使用后可安全删除以释放空间。
          </p>
        </div>
        <span>
          {exportsQuery.isPending ? (
            <span role="status">正在读取…</span>
          ) : exportsQuery.isError ? (
            "暂不可用"
          ) : (
            `${items.length} 项 · ${storageBytes(totalBytes)}`
          )}
        </span>
      </div>
      {lastReclaimed !== null ? (
        <Alert
          type="success"
          showIcon
          closable
          onClose={() => setLastReclaimed(null)}
          message={`已删除导出文件并释放 ${storageBytes(lastReclaimed)}`}
          style={{ marginTop: 12 }}
        />
      ) : null}
      {deleteExport.isError ? (
        <Alert
          type="error"
          showIcon
          message={
            deleteExport.error instanceof Error
              ? deleteExport.error.message
              : "删除持久化导出失败，请重试。"
          }
          style={{ marginTop: 12 }}
        />
      ) : null}
      {exportsQuery.isError ? (
        <PageState
          state="error"
          label="持久化导出文件"
          onRetry={() => void exportsQuery.refetch()}
        />
      ) : exportsQuery.isPending ? (
        <PageState state="loading" label="持久化导出文件" />
      ) : (
        <Table<PersistentExportItem>
          rowKey="object_key"
          size="middle"
          loading={exportsQuery.isFetching}
          dataSource={items}
          locale={{ emptyText: "当前项目暂无持久化导出文件" }}
          pagination={items.length > 10 ? { pageSize: 10, showSizeChanger: false } : false}
          scroll={{ x: 760 }}
          style={{ marginTop: 16 }}
          columns={[
            {
              title: "文件名",
              dataIndex: "filename",
              key: "filename",
              render: (filename: string, item) => (
                <div className={styles.fileName}>
                  <strong>{filename}</strong>
                  <span>{item.oss_uri}</span>
                </div>
              ),
            },
            {
              title: "大小",
              key: "size_bytes",
              width: 120,
              render: (_, item) => storageBytes(item.size_bytes),
            },
            {
              title: "更新时间",
              key: "last_modified",
              width: 180,
              render: (_, item) => date(item.last_modified),
            },
            {
              title: "操作",
              key: "actions",
              width: 240,
              render: (_, item) => (
                <Space size="small">
                  <Button
                    size="small"
                    icon={<Copy size={13} />}
                    onClick={() => void handleCopy(item)}
                  >
                    {copiedKey === item.object_key ? "已复制 URI" : "复制 URI"}
                  </Button>
                  <Popconfirm
                    title="确认删除该持久化导出文件？"
                    description={`删除后不可恢复，将立即释放 ${storageBytes(item.size_bytes)}。`}
                    okText="确认删除"
                    cancelText="取消"
                    okButtonProps={{ danger: true, loading: deleteExport.isPending }}
                    disabled={!canManage || deleteExport.isPending}
                    onConfirm={() => handleDelete(item)}
                  >
                    <Button
                      size="small"
                      danger
                      icon={<Trash2 size={13} />}
                      disabled={!canManage || deleteExport.isPending}
                    >
                      删除释放空间
                    </Button>
                  </Popconfirm>
                </Space>
              ),
            },
          ]}
        />
      )}
    </section>
  );
}

