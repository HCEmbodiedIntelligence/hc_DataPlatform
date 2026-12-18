import { useEffect, useState } from "react";
import { Alert, Button, Input, Pagination, Select, Table, Tag } from "antd";
import { Search } from "lucide-react";
import type { CapacityScope } from "../../../features/storage-overview/capacity-api";
import {
  useTaskFiles,
  type StorageFile,
  type TaskUsageRow,
  type UsageCategory,
} from "../../../features/storage-overview/task-usage-api";
import { PageState } from "../../../shared/ui";
import {
  bytesFor,
  categories,
  date,
  storageBytes,
} from "../task-storage-formatters";
import styles from "../task-storage.module.css";

export function TaskFilesPanel({
  scope,
  task,
  observedAt,
}: {
  scope: CapacityScope;
  task: TaskUsageRow;
  observedAt: string;
}) {
  const [category, setCategory] = useState<UsageCategory>();
  const [search, setSearch] = useState("");
  const [query, setQuery] = useState("");
  const [offset, setOffset] = useState(0);
  useEffect(() => {
    const timer = window.setTimeout(() => {
      setQuery(search);
      setOffset(0);
    }, 250);
    return () => window.clearTimeout(timer);
  }, [search]);
  const files = useTaskFiles(
    scope,
    task.group_id,
    category,
    query,
    offset,
    observedAt,
  );
  return (
    <div className={styles.details}>
      <div className={styles.detailSummary}>
        <strong>{storageBytes(task.total_bytes)}</strong>
        <span>{task.file_count.toLocaleString()} 个文件</span>
        <span>
          标注完成 {task.annotation_complete_count} / {task.episode_count} 条
        </span>
      </div>
      {task.shared_bytes !== "0" ? (
        <Alert
          type="info"
          title={`另有关联共享文件 ${storageBytes(task.shared_bytes)}，占用单独计入“跨任务共享文件”。`}
        />
      ) : null}
      <div
        className={styles.categoryFilters}
        role="group"
        aria-label="文件类型筛选"
      >
        <Button
          type={category === undefined ? "primary" : "default"}
          onClick={() => {
            setCategory(undefined);
            setOffset(0);
          }}
        >
          全部文件
        </Button>
        {categories.map((c) => (
          <Button
            key={c.key}
            type={category === c.key ? "primary" : "default"}
            onClick={() => {
              setCategory(c.key);
              setOffset(0);
            }}
          >
            {c.label} · {storageBytes(bytesFor(task, c.key))}
          </Button>
        ))}
      </div>
      <Input
        aria-label="搜索任务文件"
        prefix={<Search size={15} />}
        placeholder="搜索文件名、OSS 路径、录制、机器人或状态"
        allowClear
        value={search}
        onChange={(e) => setSearch(e.target.value)}
      />
      {files.isError ? (
        <PageState
          state="error"
          label="任务文件明细"
          onRetry={() => void files.refetch()}
        />
      ) : (
        <>
          <p className={styles.note}>
            当前筛选：{files.data?.total_count ?? 0} 个文件 ·{" "}
            {storageBytes(files.data?.total_bytes ?? "0")}
            。点击文件行可展开名称、相对路径与关联任务。
          </p>
          <Table<StorageFile>
            size="small"
            loading={files.isPending}
            rowKey="file_id"
            dataSource={files.data?.items ?? []}
            pagination={false}
            scroll={{ x: 760 }}
            expandable={{
              expandedRowRender: (file) => (
                <dl className={styles.fileInfo}>
                  <dt>文件名称</dt>
                  <dd>{file.name}</dd>
                  <dt>{file.relative_path.startsWith("oss://") ? "OSS 位置" : "相对路径"}</dt>
                  <dd style={{ overflowWrap: "anywhere" }}>{file.relative_path}</dd>
                  <dt>所属数据</dt>
                  <dd>{file.record_name}</dd>
                  <dt>机器人</dt>
                  <dd>{file.robot_name}</dd>
                  <dt>关联任务</dt>
                  <dd>{file.related_task_names.join("、") || "未关联任务"}</dd>
                  <dt>实际大小</dt>
                  <dd>
                    {BigInt(file.bytes).toLocaleString()} 字节
                    {file.shared ? "（共享文件，只计一次）" : ""}
                  </dd>
                </dl>
              ),
              expandRowByClick: true,
            }}
            columns={[
              {
                title: "文件 / 所属数据",
                key: "name",
                render: (_, f) => (
                  <div className={styles.fileName}>
                    <strong>{f.name}</strong>
                    <span>
                      {f.record_name} · {f.robot_name}
                    </span>
                  </div>
                ),
              },
              {
                title: "类型",
                width: 110,
                render: (_, f) => (
                  <Tag>
                    {categories.find((c) => c.key === f.category)?.label}
                  </Tag>
                ),
              },
              {
                title: "大小",
                width: 100,
                render: (_, f) => storageBytes(f.bytes),
              },
              { title: "状态", dataIndex: "status", width: 95 },
              {
                title: "文件更新时间",
                width: 165,
                render: (_, f) => date(f.updated_at),
              },
            ]}
          />
          <Pagination
            current={Math.floor(offset / 30) + 1}
            pageSize={30}
            total={files.data?.total_count ?? 0}
            showSizeChanger={false}
            onChange={(p) => setOffset((p - 1) * 30)}
          />
        </>
      )}
    </div>
  );
}

