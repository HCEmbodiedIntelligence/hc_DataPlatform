import { Select } from "antd";
import { useMemo } from "react";
import type { RuntimeAnnotationTask } from "../../../features/annotation/runtime/runtime-annotation-adapter";
import { uploadBatchDay } from "../../../features/annotation/runtime/task-order";

export function QueueUploadFilters({
  tasks, uploadDays, batchNumbers, onChange,
}: {
  tasks: readonly RuntimeAnnotationTask[];
  uploadDays: readonly string[];
  batchNumbers: readonly number[];
  onChange: (filters: { uploadDays: string[]; batchNumbers: number[] }) => void;
}) {
  const { days, batches } = useMemo(() => {
    const dates = new Map<number, string>();
    for (const task of tasks) {
      for (const batch of task.upload_batches ?? []) {
        const day = uploadBatchDay(batch.uploaded_at);
        if (day) dates.set(batch.batch_number, day);
      }
    }
    const counts = new Map<string, number>();
    for (const day of dates.values()) counts.set(day, (counts.get(day) ?? 0) + 1);
    return {
      days: [...counts].sort(([a], [b]) => b.localeCompare(a)).map(([day, count]) => ({
        label: `${day} · ${count} 个批次`, value: day,
      })),
      batches: [...dates].sort(([a], [b]) => b - a).map(([number, day]) => ({
        label: `第 ${number} 次上传 · ${day}`, value: number, day,
      })),
    };
  }, [tasks]);

  const batchesForDays = (selected: readonly string[]) =>
    batches.filter(batch => !selected.length || selected.includes(batch.day));
  return (
    <>
      <Select<string[]>
        aria-label="上传日期（北京时间）" mode="multiple" allowClear showSearch
        className="p08-upload-filter" placeholder="上传日期（北京时间）" optionFilterProp="label"
        maxTagCount={1} options={days} value={[...uploadDays]}
        notFoundContent="没有匹配的上传日期"
        onChange={nextDays => {
          const allowed = new Set(batchesForDays(nextDays).map(batch => batch.value));
          onChange({ uploadDays: nextDays, batchNumbers: batchNumbers.filter(number => allowed.has(number)) });
        }}
      />
      <Select<number[]>
        aria-label="上传批次" mode="multiple" allowClear showSearch
        className="p08-upload-filter" placeholder="全部上传批次" optionFilterProp="label"
        maxTagCount={1} options={batchesForDays(uploadDays)} value={[...batchNumbers]}
        notFoundContent="没有匹配的上传批次"
        onChange={numbers => onChange({ uploadDays: [...uploadDays], batchNumbers: numbers })}
      />
    </>
  );
}
