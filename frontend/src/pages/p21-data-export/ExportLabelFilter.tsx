import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Alert, Button, Checkbox, Select } from "antd";
import { ResourceLabel } from "../../shared/lib/resource-labels";
import type { Scope } from "../../shared/scope/model";
import {
  EXPORT_ANNOTATION_BATCH_SIZE,
  loadExportAnnotationOptions,
  type ExportAnnotationOptions,
  type ExportAnnotationTag,
  type PackageData,
  type PackageSelection,
} from "../../features/exports/package-deliveries";
import styles from "./PackageBatchPanel.module.css";

function labelName(tag: ExportAnnotationTag) {
  return tag.label || tag.tag_id;
}

export function useExportLabels(
  scope: Scope | null,
  data: PackageData[],
  enabled: boolean,
) {
  const [labels, setLabels] = useState<string[]>([]);
  const [taskChoices, setTaskChoices] = useState<Record<string, string>>({});
  const query = useQuery({
    queryKey: [
      "export-annotation-options",
      scope,
      data.map((d) => d.data_version_id),
    ],
    enabled: Boolean(scope && enabled && data.length),
    queryFn: async ({ signal }) => {
      const rows: ExportAnnotationOptions[] = [];
      for (let i = 0; i < data.length; i += EXPORT_ANNOTATION_BATCH_SIZE) {
        rows.push(
          ...(await loadExportAnnotationOptions(
            scope!,
            data.slice(i, i + EXPORT_ANNOTATION_BATCH_SIZE),
            signal,
          )),
        );
      }
      return rows;
    },
  });
  const result = useMemo(() => {
    const names = new Set(labels);
    const wanted = new Set(labels);
    const byVersion = new Map(
      query.data?.map((row) => [row.data_version_id, row.tasks]),
    );
    const members: PackageSelection[] = [];
    const ambiguous: {
      data: PackageData;
      tasks: ExportAnnotationOptions["tasks"];
    }[] = [];
    const overlaps: string[] = [];
    let segments = 0;
    for (const episode of data) {
      const id = episode.data_version_id;
      const tasks = byVersion.get(id) ?? [];
      for (const task of tasks) {
        for (const tag of task.tags) names.add(labelName(tag));
      }
      const candidates = wanted.size
        ? tasks.filter((task) =>
            task.tags.some((tag) => wanted.has(labelName(tag))),
          )
        : tasks;
      if (candidates.length > 1)
        ambiguous.push({ data: episode, tasks: candidates });
      const task =
        candidates.length === 1
          ? candidates[0]
          : candidates.find((t) => t.task_id === taskChoices[id]);
      if (!task) continue;
      const tags = task.tags
        .filter((tag) => wanted.has(labelName(tag)))
        .sort((a, b) => a.start_step - b.start_step);
      if (
        tags.some((tag, i) => i > 0 && tag.start_step < tags[i - 1]!.end_step)
      )
        overlaps.push(episode.identity.episode_id);
      segments += tags.length;
      members.push({
        data: episode,
        annotation: {
          task_id: task.task_id,
          revision: task.revision,
          allow_unreviewed: false,
          track: {
            format: "hc-subtask-track/1",
            track_id: "task-segments",
            label: "任务分段",
            annotation_ids: tags.map((tag) => tag.annotation_id).sort(),
          },
        },
      });
    }
    const unresolved = ambiguous.some(
      (row) =>
        !row.tasks.some(
          (t) => t.task_id === taskChoices[row.data.data_version_id],
        ),
    );
    return {
      names: [...names].sort((a, b) => a.localeCompare(b, "zh-CN")),
      members,
      segments,
      ambiguous,
      overlaps,
      unresolved,
    };
  }, [query.data, labels, taskChoices, data]);
  return {
    ...result,
    labels,
    setLabels,
    active: labels.length > 0,
    query,
    taskChoices,
    setTaskChoices,
    ready:
      query.isSuccess &&
      !query.isFetching &&
      !result.unresolved &&
      !result.overlaps.length,
  };
}

export function ExportLabelFilter({
  filter,
  total,
  useBatchAnnotations,
}: {
  filter: ReturnType<typeof useExportLabels>;
  total: number;
  useBatchAnnotations: boolean;
}) {
  const { labels, setLabels, query, names, members, segments, active } = filter;
  return (
    <fieldset className={styles.labelFilter}>
      <legend>按标签筛选</legend>
      {query.isFetching && <span role="status">正在读取已选数据的标签…</span>}
      {query.error && (
        <Alert
          type="error"
          title="标签读取失败"
          description={query.error.message}
          action={
            <Button size="small" onClick={() => void query.refetch()}>
              重新读取标签
            </Button>
          }
        />
      )}
      {names.length > 0 && (
        <Checkbox.Group
          aria-label="导出标签"
          value={labels}
          options={names}
          onChange={setLabels}
        />
      )}
      {query.isSuccess && !query.isFetching && (
        <span className={styles.annotationHint} role="status">
          {active
            ? `已选 ${total} 条数据，匹配 ${members.length} 条，共 ${segments} 个标签片段。`
            : names.length
              ? "选择标签后仅导出同名片段，自动跳过未命中的数据。"
              : "已选数据中没有已审核的标签。"}
        </span>
      )}
      {useBatchAnnotations &&
        filter.ambiguous.map(({ data, tasks }) => (
          <label key={data.data_version_id}>
            <ResourceLabel
              kind="episode"
              id={data.identity.episode_id}
              datasetId={data.identity.dataset_id}
            />
            <Select
              aria-label={`标注任务 ${data.identity.episode_id}`}
              placeholder="选择一个已审核的标注任务"
              value={
                tasks.find(
                  (t) => t.task_id === filter.taskChoices[data.data_version_id],
                )?.task_id
              }
              options={tasks.map((t) => ({
                value: t.task_id,
                label: <ResourceLabel kind="annotation_task" id={t.task_id} />,
              }))}
              onChange={(task: string) =>
                filter.setTaskChoices((old) => ({
                  ...old,
                  [data.data_version_id]: task,
                }))
              }
            />
          </label>
        ))}
      {active && filter.overlaps.length > 0 && (
        <Alert
          type="warning"
          title="所选标签的时间段有重叠"
          description={`${filter.overlaps.join("、")}：请取消重叠标签后导出。`}
        />
      )}
      {useBatchAnnotations &&
        !active &&
        query.isSuccess &&
        !filter.unresolved &&
        members.length < total && (
          <Alert
            type="warning"
            title="部分已选数据没有当前已审核的标注，请重新选择数据。"
          />
        )}
    </fieldset>
  );
}
