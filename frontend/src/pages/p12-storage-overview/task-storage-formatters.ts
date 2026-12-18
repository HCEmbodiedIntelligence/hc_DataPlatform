import type {
  TaskUsageRow,
  UsageCategory,
} from "../../features/storage-overview/task-usage-api";

export const categories: {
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

export const bytesFor = (data: Pick<TaskUsageRow, "categories">, key: UsageCategory) =>
  data.categories.find((c) => c.category === key)?.bytes ?? "0";
export const countFor = (data: Pick<TaskUsageRow, "categories">, key: UsageCategory) =>
  data.categories.find((c) => c.category === key)?.file_count ?? 0;
export const percentage = (part: string, whole: string) =>
  BigInt(whole) === 0n
    ? 0
    : Number((BigInt(part) * 1000n) / BigInt(whole)) / 10;
export const date = (value: string) =>
  new Date(value).toLocaleString("zh-CN", { hour12: false });

