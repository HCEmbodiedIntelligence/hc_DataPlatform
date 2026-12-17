import {
  Alert,
  Button,
  Drawer,
  Input,
  Pagination,
  Popconfirm,
  Select,
  Space,
  Table,
  Tag,
} from "antd";
import { useQueryClient } from "@tanstack/react-query";
import { ArrowRight, ChevronRight, Cloud, Copy, FolderOpen, HardDrive, RefreshCw, Search, Trash2 } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import {
  useTaskFiles,
  useTaskUsage,
  type TaskUsage,
  type TaskUsageRow,
  type UsageCategory,
  type StorageFile,
} from "../../features/storage-overview/task-usage-api";
import type { CapacityScope } from "../../features/storage-overview/capacity-api";
import {
  persistentExportsQueryKey,
  useDeletePersistentExport,
  usePersistentExports,
  type PersistentExportItem,
} from "../../features/storage-overview/persistent-exports-api";
import { useCapabilities } from "../../shared/auth/use-capabilities";
import { useShellStore } from "../../shared/scope/shell-store";
import { PageState, ProportionalBar } from "../../shared/ui";
import styles from "./task-storage.module.css";

const categories: {
  key: UsageCategory;
  label: string;
  color: string;
  description: string;
}[] = [
  {
    key: "RAW",
    label: "原始数据",
    color: "#2563EB",
    description: "上传与 OSS 导入的原始录制及清单",
  },
  {
    key: "EPISODE",
    label: "入库数据",
    color: "#10B981",
    description: "独立成片数据包，含保留版本",
  },
  {
    key: "PROCESSING",
    label: "预览及处理",
    color: "#F59E0B",
    description: "解析、播放预览与处理产物",
  },
  {
    key: "EXPORT",
    label: "导出包",
    color: "#EC4899",
    description: "已生成的实际下载包",
  },
  {
    key: "ANNOTATION",
    label: "标注文件",
    color: "#0891B2",
    description: "标签和时间段记录，含历史修订",
  },
  {
    key: "OTHER",
    label: "其他文件",
    color: "#64748B",
    description: "已登记的其他项目文件",
  },
];

export function storageBytes(value: string | number) {
  const bytes = BigInt(value);
  const units = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"];
  let divisor = 1n,
    index = 0;
  while (index < units.length - 1 && bytes >= divisor * 1024n) {
    divisor *= 1024n;
    index += 1;
  }
  const tenths = (bytes * 10n + divisor / 2n) / divisor;
  return `${Number(tenths) / 10} ${units[index]}`;
}

const bytesFor = (data: Pick<TaskUsageRow, "categories">, key: UsageCategory) =>
  data.categories.find((c) => c.category === key)?.bytes ?? "0";
const countFor = (data: Pick<TaskUsageRow, "categories">, key: UsageCategory) =>
  data.categories.find((c) => c.category === key)?.file_count ?? 0;
const percentage = (part: string, whole: string) =>
  BigInt(whole) === 0n
    ? 0
    : Number((BigInt(part) * 1000n) / BigInt(whole)) / 10;
const date = (value: string) =>
  new Date(value).toLocaleString("zh-CN", { hour12: false });

export function StorageFlow({ data }: { data: Pick<TaskUsage, "categories"> }) {
  const steps = [
    {
      key: "RAW" as const,
      title: "1. 原始采集包",
      color: "#2563EB",
      bytes: storageBytes(bytesFor(data, "RAW")),
      detail: `${countFor(data, "RAW").toLocaleString()} 个文件 · 含上传与 OSS 导入（物理占用）`,
      action: null,
    },
    {
      key: "EPISODE" as const,
      title: "2. 标准成片",
      color: "#10B981",
      bytes: storageBytes(bytesFor(data, "EPISODE")),
      detail: `${countFor(data, "EPISODE").toLocaleString()} 个文件 · 独立成片（主包留存）`,
      action: null,
    },
    {
      key: "PROCESSING" as const,
      title: "3. 预览及缓存",
      color: "#F59E0B",
      bytes: storageBytes(bytesFor(data, "PROCESSING")),
      detail: `${countFor(data, "PROCESSING").toLocaleString()} 个文件 · 预览与中间产物（过期可重建）`,
      action: { label: "清理策略", href: "/storage/lifecycle", icon: "arrow" as const },
    },
    {
      key: "EXPORT" as const,
      title: "4. 标注与导出包",
      color: "#EC4899",
      bytes: (
        <span className={styles.lifecycleSplitMetrics}>
          <span>标注 <b>{storageBytes(bytesFor(data, "ANNOTATION"))}</b></span>
          <span>导出 <b>{storageBytes(bytesFor(data, "EXPORT"))}</b></span>
        </span>
      ),
      detail: `标注不复制整份视频（仅标签索引）· 导出包按需归档`,
      action: { label: "管理导出包", href: "#persistent-exports-section", icon: "down" as const },
    },
  ];
  return (
    <section className={styles.lifecycleCard} aria-label="数据关系与实际占用">
      <div className={styles.lifecycleStrip}>
        {steps.map((step, index) => (
          <div key={step.key} className={styles.lifecycleStepWrap}>
            <article className={styles.lifecycleStep} style={{ borderTopColor: step.color }}>
              <div className={styles.lifecycleTop}>
                <strong>{step.title}</strong>
                {typeof step.bytes === "string" ? <span>{step.bytes}</span> : step.bytes}
              </div>
              <p>{step.detail}</p>
              {step.action ? (
                <a className={styles.lifecycleLink} href={step.action.href}>
                  <span>{step.action.label}</span>
                  {step.action.icon === "arrow" ? (
                    <ArrowRight size={12} aria-hidden="true" />
                  ) : (
                    <span aria-hidden="true">↓</span>
                  )}
                </a>
              ) : null}
            </article>
            {index < steps.length - 1 ? (
              <ChevronRight size={15} className={styles.lifecycleChevron} aria-hidden="true" />
            ) : null}
          </div>
        ))}
      </div>
    </section>
  );
}

export function LocationOverview({ data }: { data: TaskUsage }) {
  const locations = data.storage_locations ?? [];
  const local = locations.find((item) => item.location === "LOCAL");
  const cloud = locations.find((item) => item.location === "OSS");
  const objects = local?.categories.filter((item) => item.category.startsWith("minio-")) ?? [];
  const shared = local?.categories.filter((item) => !item.category.startsWith("minio-")) ?? [];
  const keys = [...new Set([...objects.map((item) => item.category.slice(6)), ...(cloud?.categories.map((item) => item.category) ?? [])])];
  const purposeOrder = ["raw", "episodes", "collections", "derived-mcap", "derived-evidence", "recording-previews", "episode-previews", "episode-deliveries", "annotations", "other", "oss-smoke"];
  const paired = (key: string) => Number(objects.some((item) => item.category === `minio-${key}`) && cloud?.categories.some((item) => item.category === key));
  keys.sort((a, b) => paired(b) - paired(a) || purposeOrder.indexOf(a) - purposeOrder.indexOf(b));
  const retention = {
    KEEP: { text: "长期保留", color: "green" },
    CONDITIONAL: { text: "按条件回收", color: "gold" },
    REVIEW: { text: "待核对", color: "default" },
  };
  const size = (value: string | null | undefined, complete: boolean | undefined) =>
    value === null || (!complete && value === undefined) ? "未取得" : value === undefined ? "—" : storageBytes(value);
  return (
    <section className={styles.locationSection} aria-label="存储位置与数据用途">
      <div className={styles.sectionHeading}>
        <div><h2>存储分布</h2><p>同类数据横向对照 · 本地历史数据与 OSS 数据分别计量</p></div>
        <Tag>按用途对齐</Tag>
      </div>
      <div className={styles.storageBoard}>
        <div className={styles.storagePair}>
          {[local, cloud].map((location, index) => (
            <section key={index} className={`${styles.storageHero} ${index ? styles.cloudHero : styles.localHero}`} aria-label={`${location?.label ?? (index ? "阿里云 OSS" : "本地服务器")}数据分类`}>
              <div className={styles.heroHeading}><span className={styles.storageIcon}>{index ? <Cloud size={22} /> : <HardDrive size={22} />}</span><div><h3>{location?.label ?? (index ? "阿里云 OSS" : "本地服务器")}</h3><span>{index ? "当前目录内的对象" : "已统计的平台数据"}</span></div></div>
              <strong className={styles.storageHeroValue}>{location && (location.complete || location.categories.length) ? storageBytes(location.total_bytes) : "暂不可用"}</strong>
              <p className={styles.storageHeroScope}>{location?.scope ?? "当前版本未接入该位置统计"}</p>
              {location && !location.complete && <Alert type="warning" showIcon title="部分容量未取得" />}
            </section>
          ))}
        </div>
        <div role="table" aria-label="按用途对照本地和OSS" className={styles.pairedRows}>
          {keys.map((key) => {
            const here = objects.find((item) => item.category === `minio-${key}`);
            const there = cloud?.categories.find((item) => item.category === key);
            const item = there ?? here!;
            const label = item.label.replace(/^本地对象 · /, "");
            if (!here || !there) return <div role="row" key={key} className={styles.singleStorageRow}>
              <div role="cell" aria-colspan={2} className={styles.singleStorageCell}>
                <div className={styles.pairedValue}><div className={styles.singleStorageTitle}><h4>{label}</h4><Tag>{here ? "本地保存" : "OSS 保存"}</Tag></div><strong>{size(item.bytes, here ? local?.complete : cloud?.complete)}</strong></div>
                <div className={styles.pairedMeta}><Tag color={retention[item.retention].color}>{item.retention === "CONDITIONAL" ? <a href="/storage/lifecycle">按条件回收 · 配置</a> : retention[item.retention].text}</Tag></div>
                <p>{!here ? item.description.replace(/保存在本地/g, "保存在 OSS") : item.description}</p>
              </div>
            </div>;
            return <div role="row" key={key} className={styles.storagePair}>
              {[here, there].map((entry, index) => <div role="cell" key={index} className={styles.pairedCell} aria-label={`${label} · ${index ? "OSS" : "本地"}`}>
                <div className={styles.pairedValue}><h4>{label}</h4><strong className={!entry ? styles.mutedValue : undefined}>{size(entry?.bytes, index ? cloud?.complete : local?.complete)}</strong></div>
                <div className={styles.pairedMeta}>{entry ? <Tag color={retention[entry.retention].color}>{entry.retention === "CONDITIONAL" ? <a href="/storage/lifecycle">按条件回收 · 配置</a> : retention[entry.retention].text}</Tag> : <span>该位置未统计到此类数据</span>}</div>
                <p>{entry ? (index === 1 ? entry.description.replace(/保存在本地/g, "保存在 OSS") : entry.description) : "有数据后会在这里显示对应容量。"}</p>
              </div>)}
            </div>;
          })}
        </div>
      </div>
      <p className={styles.note}>同一行表示用途相同，不表示文件完全相同或已完成同步；本地包含尚未上传 OSS 的历史数据。</p>
      {shared.length > 0 && <section className={styles.sharedSection} aria-label="本地公共资源与运行缓存">
        <div className={styles.sectionHeading}><div><h3>本地公共资源与运行缓存</h3><p>统一展示，已包含在本地合计中</p></div><Tag>仅本地计量</Tag></div>
        <div className={styles.sharedGrid}>{shared.map((item) => <article key={item.category} className={styles.sharedCard}>
          <div className={styles.sharedTitle}><h4>{item.label}</h4><Tag color={retention[item.retention].color}>{item.retention === "CONDITIONAL" ? <a href="/storage/lifecycle">按条件回收 · 配置</a> : retention[item.retention].text}</Tag></div>
          <strong>{size(item.bytes, local?.complete)}</strong><p>{item.description}</p>
        </article>)}</div>
      </section>}
      <details className={styles.capacityNotes}><summary>统计范围与保留说明</summary>
        {locations.map((item) => <p key={item.location}><b>{item.label}：</b>{item.note}</p>)}
        <p>“按条件回收”不等于整类数据现在就能删除，也不代表已计算可释放空间。这里只统计和说明，不执行清理。</p>
      </details>
    </section>
  );
}

function DiskOverview({ data }: { data: TaskUsage }) {
  const disks = Object.entries(data.disks ?? {});
  if (!disks.length && data.disk) disks.push(["平台工作盘", data.disk]);
  return (
    <section className={styles.diskCard} aria-label="实际磁盘用量">
      <div className={styles.cardLabel}>
        <HardDrive size={18} />
        <h2>本地服务器磁盘</h2>
        <span>文件系统实测</span>
      </div>
      {disks.length ? disks.map(([label, disk]) => (
        <div key={label} className={styles.volume} aria-label={label}>
          <h3>{label}</h3>
          <div className={styles.diskNumbers}>
            <strong>{storageBytes(disk.available_bytes)}</strong>
            <span>可用 / 共 {storageBytes(disk.total_bytes)}</span>
            <b>{percentage(disk.used_bytes, disk.total_bytes)}% 已使用</b>
          </div>
          <div
            className={styles.diskBar}
            aria-label={`已使用 ${percentage(disk.used_bytes, disk.total_bytes)}%`}
          >
            <span
              style={{
                width: `${percentage(disk.used_bytes, disk.total_bytes)}%`,
              }}
            />
            <i
              style={{
                width: `${percentage(disk.reserved_bytes, disk.total_bytes)}%`,
              }}
            />
          </div>
          <div className={styles.diskLegend}>
            <span>
              已用 <b>{storageBytes(disk.used_bytes)}</b>
            </span>
            <span>
              系统预留 <b>{storageBytes(disk.reserved_bytes)}</b>
            </span>
            <span>
              可用 <b>{storageBytes(disk.available_bytes)}</b>
            </span>
          </div>
        </div>
      )) : (
        <p>当前部署暂未提供磁盘总量与剩余空间。</p>
      )}
      <p className={styles.note}>
        每个文件系统单独计量，多个目录使用同一块盘时只显示一次。
      </p>
    </section>
  );
}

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

export function TaskStorageDashboard({
  data,
  scope,
}: {
  data: TaskUsage;
  scope: CapacityScope;
}) {
  const [search, setSearch] = useState("");
  const [sort, setSort] = useState("size");
  const [selected, setSelected] = useState<string>();
  const task = data.tasks.find((t) => t.group_id === selected);
  const tasks = useMemo(
    () =>
      data.tasks
        .filter((t) =>
          `${t.task_name} ${t.task_code ?? ""}`
            .toLowerCase()
            .includes(search.toLowerCase()),
        )
        .sort((a, b) =>
          sort === "code"
            ? (a.task_code ?? "~").localeCompare(b.task_code ?? "~")
            : Number(BigInt(b.total_bytes) - BigInt(a.total_bytes)),
        ),
    [data.tasks, search, sort],
  );
  return (
    <>
      {data.warnings?.map((w) => (
        <Alert key={w} type="warning" showIcon title={w} />
      ))}
      <div className={styles.heroGrid}>
        <section className={styles.capacityHeroCard} aria-label="当前项目文件总量">
          <div className={styles.cardLabel}>
            <FolderOpen size={18} />
            <h2>项目总容量与分类构成</h2>
            <span>{data.file_count.toLocaleString()} 个文件</span>
          </div>
          <div className={styles.heroMetricRow}>
            <strong className={styles.heroTotal}>{storageBytes(data.total_bytes)}</strong>
            <span className={styles.heroSub}>
              {data.tasks.filter((t) => t.task_code).length} 个关联任务 · 共享文件只计一次
            </span>
          </div>
          <ProportionalBar
            height={14}
            showLegend
            ariaLabel="项目存储分类占比"
            segments={categories
              .filter((c) => c.key !== "OTHER" || countFor(data, c.key) > 0)
              .map((c) => {
                const rawBytes = bytesFor(data, c.key);
                return {
                  key: c.key,
                  label: c.label,
                  value: Number(rawBytes),
                  color: c.color,
                  displayValue: storageBytes(rawBytes),
                  percentText: `${percentage(rawBytes, data.total_bytes)}%`,
                };
              })}
          />
          <p className={styles.note}>
            原始采集、标准成片、预览产物、标注索引与持久化导出按实际对象大小分别计量。
          </p>
        </section>
        <DiskOverview data={data} />
      </div>
      <StorageFlow data={data} />
      <LocationOverview data={data} />
      <section className={styles.taskCard}>
        <div className={styles.sectionHeading}>
          <div>
            <h2>按任务查看占用</h2>
            <p>
              标注进度统计当前入库成片；标注文件大小只计算标签与时间段等记录。
            </p>
          </div>
          <span>{tasks.length} 项</span>
        </div>
        <div className={styles.toolbar}>
          <Input
            prefix={<Search size={16} />}
            aria-label="搜索容量任务"
            placeholder="搜索任务名称或任务号"
            allowClear
            value={search}
            onChange={(e) => setSearch(e.target.value)}
          />
          <Select
            aria-label="任务排序"
            value={sort}
            onChange={setSort}
            options={[
              { value: "size", label: "占用从大到小" },
              { value: "code", label: "按任务号" },
            ]}
          />
        </div>
        <Table<TaskUsageRow>
          rowKey="group_id"
          size="middle"
          dataSource={tasks}
          pagination={
            tasks.length > 10 ? { pageSize: 10, showSizeChanger: false } : false
          }
          scroll={{ x: 1110 }}
          columns={[
            {
              title: "任务",
              key: "task",
              width: 225,
              fixed: "left",
              render: (_, t) => (
                <div className={styles.taskName}>
                  <strong>{t.task_name}</strong>
                  <span>
                    {t.task_code ? `任务 ${t.task_code} · ` : ""}
                    {t.raw_count} 份原始录制 · {t.episode_count} 条入库成片
                  </span>
                </div>
              ),
            },
            {
              title: "总占用",
              width: 110,
              render: (_, t) => <strong>{storageBytes(t.total_bytes)}</strong>,
            },
            ...categories
              .filter((c) => c.key !== "OTHER" || countFor(data, "OTHER") > 0)
              .map((c) => ({
                title: c.label,
                key: c.key,
                width: 105,
                render: (_: unknown, t: TaskUsageRow) =>
                  storageBytes(bytesFor(t, c.key)),
              })),
            {
              title: "标注进度",
              width: 120,
              render: (_, t) => (
                <div className={styles.annotation}>
                  <strong>
                    {t.annotation_complete_count} / {t.episode_count} 条
                  </strong>
                  <span>
                    {t.episode_count
                      ? `${t.episode_count - t.annotation_complete_count} 条待完成`
                      : "暂无入库成片"}
                  </span>
                </div>
              ),
            },
            {
              title: "明细",
              width: 100,
              fixed: "right",
              render: (_, t) => (
                <Button size="small" onClick={() => setSelected(t.group_id)}>
                  查看文件
                </Button>
              ),
            },
          ]}
        />
        <p className={styles.note}>
          文件内容按实际大小汇总，不代表磁盘块分配。多个任务共同引用的文件单独记入“跨任务共享文件”，不会重复累加。
        </p>
      </section>
      <Drawer
        open={Boolean(task)}
        onClose={() => setSelected(undefined)}
        title={
          task
            ? `${task.task_name}${task.task_code ? ` · ${task.task_code}` : ""}`
            : "任务文件"
        }
        size={1060}
        destroyOnHidden
      >
        {task ? (
          <TaskFilesPanel
            key={task.group_id}
            task={task}
            scope={scope}
            observedAt={data.observed_at}
          />
        ) : null}
      </Drawer>
    </>
  );
}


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

export function TaskStoragePage() {
  const queryClient = useQueryClient();
  const shellScope = useShellStore((s) => s.scope);
  const scope = shellScope?.projectId ? (shellScope as CapacityScope) : null;
  const capabilities = useCapabilities();
  const canRead = !capabilities.loading && capabilities.has("storage.overview.read");
  const usage = useTaskUsage(scope, canRead);
  return (
    <div className={styles.page} data-page-id="P12">
      <header className={styles.header}>
        <div>
          <h1>存储容量</h1>
          <p>磁盘余量、任务文件占用与数据关系</p>
        </div>
        <div>
          <span>
            {usage.data ? `统计于 ${date(usage.data.observed_at)}` : ""}
          </span>
          <Button
            icon={<RefreshCw size={15} />}
            loading={usage.isFetching}
            disabled={!scope || !canRead}
            onClick={() => {
              void usage.refreshUsage();
              if (scope) {
                void queryClient.invalidateQueries({
                  queryKey: persistentExportsQueryKey(scope),
                });
              }
            }}
          >
            刷新用量
          </Button>
        </div>
      </header>
      {capabilities.loading ? (
        <PageState state="loading" label="存储容量" />
      ) : !capabilities.has("storage.overview.read") ? (
        <PageState state="forbidden" label="存储容量" />
      ) : !scope ? (
        <PageState state="empty" label="请选择项目" />
      ) : (
        <>
          {usage.isError && !usage.data ? (
            <PageState
              state="error"
              label="存储容量"
              onRetry={() => void usage.refetch()}
            />
          ) : usage.data ? (
            <>
              {usage.isError && (
                <Alert
                  type="warning"
                  showIcon
                  message="刷新用量失败，当前显示上次核对结果。"
                />
              )}
              <TaskStorageDashboard data={usage.data} scope={scope} />
            </>
          ) : (
            <PageState state="loading" label="存储用量" />
          )}
          <PersistentExportsSection
            scope={scope}
            canManage={capabilities.has("storage.lifecycle.manage")}
            enabled={canRead}
            onDeleted={() => void usage.refreshUsage()}
          />
        </>
      )}
    </div>
  );
}
