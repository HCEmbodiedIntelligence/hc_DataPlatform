import { withinTimeRange, type TimeRange } from "../../../shared/lib/time-range";
import type { AnnotationQueueSort } from "../query-codec";
import { readableFallback } from "../../../shared/lib/resource-labels";
import type { RuntimeAnnotationTask } from "./runtime-annotation-adapter";

const labelOrder = new Intl.Collator("zh-CN", { numeric: true });
const idOrder = new Intl.Collator("en", { numeric: true });

const beijingDate = new Intl.DateTimeFormat("sv-SE", {
  timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit",
});

export function uploadBatchDay(timestamp: string): string {
  return beijingDate.format(new Date(timestamp));
}

export function matchesQueueUploadBatch(
  task: RuntimeAnnotationTask, batchNumbers: readonly number[] = [],
  uploadDays: readonly string[] = [], range?: TimeRange,
): boolean {
  if (!batchNumbers.length && !uploadDays.length && !range) return true;
  if (!task.upload_batches?.length) {
    return !batchNumbers.length && !uploadDays.length && withinTimeRange(task.uploaded_at ?? undefined, range);
  }
  return task.upload_batches.some(batch =>
    (!batchNumbers.length || batchNumbers.includes(batch.batch_number)) &&
    (!uploadDays.length || uploadDays.includes(uploadBatchDay(batch.uploaded_at))) &&
    withinTimeRange(batch.uploaded_at, range),
  );
}

export function collectionIdForTaskNumber(tasks: readonly RuntimeAnnotationTask[], text?: string) {
  const digits = text?.trim().match(/^(?:任务\s*)?(\d+)$/u)?.[1];
  if (!digits) return undefined;
  const code = digits.replace(/^0+(?=\d)/u, "");
  return tasks.find(task => task.collection_task_id &&
    task.collection_task_code?.replace(/^0+(?=\d)/u, "") === code)?.collection_task_id ?? undefined;
}

export function compareAnnotationTasks(
  left: RuntimeAnnotationTask,
  right: RuntimeAnnotationTask,
  leftLabel?: string,
  rightLabel?: string,
  sort?: AnnotationQueueSort,
): number {
  if (sort === "updated_at_asc" || sort === "updated_at_desc" ||
      sort === "uploaded_at_asc" || sort === "uploaded_at_desc") {
    const field = sort.startsWith("uploaded_") ? "uploaded_at" : "updated_at";
    const a = Date.parse(left[field] ?? "");
    const b = Date.parse(right[field] ?? "");
    if (Number.isFinite(a) !== Number.isFinite(b)) return Number.isFinite(a) ? -1 : 1;
    if (Number.isFinite(a) && a !== b) return sort.endsWith("_asc") ? a - b : b - a;
  }
  return (
    labelOrder.compare(
      leftLabel ?? readableFallback("rollout", left.rollout_id),
      rightLabel ?? readableFallback("rollout", right.rollout_id),
    ) ||
    (left.created_at ?? "").localeCompare(right.created_at ?? "") ||
    idOrder.compare(left.task_id, right.task_id)
  );
}
