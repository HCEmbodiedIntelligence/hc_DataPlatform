import { ExportTaskList } from "../../features/exports/ExportTaskList";
import { ExportDestinationProvider } from "../../features/exports/ExportControls";
import { BatchQCDownload } from "../../features/exports/BatchQCDownload";
import { lazy, Suspense, useEffect, useMemo, useState } from "react";
import { keepPreviousData, useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { Button, Card, Checkbox, DatePicker, Radio, Select, Tabs } from "antd";
import dayjs from "dayjs";
import { RefreshCcw } from "lucide-react";
import { useSearchParams } from "react-router-dom";
import { taskNumber } from "../../shared/lib/resource-labels";
import {
  fetchDatasets,
  type DatasetListItemVm,
} from "../../features/datasets/api";
import { useCapabilities } from "../../shared/auth/use-capabilities";
import { useShellStore } from "../../shared/scope/shell-store";
import { PageState, StandardPageScaffold } from "../../shared/ui";
import {
  collectionTaskGateway,
  type CollectionTask,
} from "../../features/collection-tasks/api";
import { loadUploadBatches } from "../../features/exports/package-deliveries";
import { PackageBatchPanel } from "./PackageBatchPanel";
import styles from "./styles.module.css";

const RawDataExportPanel = lazy(() => import("./RawDataExportPanel"));
type DataStage = "annotated" | "raw" | "qc_passed";
const stageLabels: Record<DataStage, string> = {
  annotated: "标注完成数据",
  qc_passed: "质检通过且已入库的数据",
  raw: "原始数据",
};

function listParam(params: URLSearchParams, key: string): string[] {
  return [
    ...new Set(
      params
        .getAll(key)
        .map((value) => value.trim())
        .filter(Boolean),
    ),
  ];
}

const uploadDayFormat = new Intl.DateTimeFormat("sv-SE", {
  timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit",
});

function formatDate(value: string | null | undefined): string {
  if (!value) return "—";
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return "—";
  return new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai",
    dateStyle: "medium",
    timeStyle: "short",
  }).format(parsed);
}

function toSource(item: DatasetListItemVm) {
  return {
    datasetId: item.datasetId,
    datasetName: item.name,
    versionId: item.currentVersion?.versionId ?? null,
    versionLabel: item.currentVersion?.displayVersion ?? "待选择数据",
  };
}

function formatTaskOptionLabel(
  task: Pick<CollectionTask, "task_code" | "name">,
): string {
  const number = taskNumber(task.task_code);
  const name = task.name?.trim();
  if (number !== "—" && name) return `${number} · ${name}`;
  return name || (number !== "—" ? number : task.task_code?.trim() || "—");
}

export function DataExportPage() {
  const [params, setParams] = useSearchParams();
  const [exportTab, setExportTab] = useState<"compose" | "history">("compose");
  const capabilities = useCapabilities();
  const scope = useShellStore((state) => state.scope);
  const scopeKey = useShellStore((state) => state.scopeKey);
  const projectId = scope?.projectId;
  const appliedDatasetIds = listParam(params, "datasetId");
  const appliedTasks = listParam(params, "task");
  const requestedStage = params.get("dataStage");
  // Old bookmarks without an explicit stage opened annotated data.
  const dataStage: DataStage =
    requestedStage === "raw" ||
    requestedStage === "annotated"
      ? requestedStage
      : !requestedStage && params.get("delivery") === "legacy"
        ? "annotated"
        : "qc_passed";
  const batchTags = listParam(params, "uploadBatch");
  const allBatches = batchTags.includes("all");
  const batchNumbers = batchTags
    .map(Number)
    .filter((n) => Number.isSafeInteger(n) && n > 0);
  const [from, through] = params
    .getAll("uploadTime")
    .map((value) => dayjs(value));
  const uploadRange =
    from?.isValid() && through?.isValid() && !through.isBefore(from)
      ? ([from, through] as const)
      : null;
  const uploadedFrom = uploadRange?.[0].startOf("minute").toISOString();
  const uploadedBefore = uploadRange?.[1]
    .startOf("minute")
    .add(1, "minute")
    .toISOString();
  const hasUploadFilter =
    allBatches || batchTags.includes("none") || batchNumbers.length > 0 || Boolean(uploadRange);
  const canRead =
    Boolean(projectId) &&
    capabilities.has("export.read") &&
    capabilities.has("dataset.read") &&
    capabilities.has("dataset_version.read");
  const canCreate = capabilities.has("export.create");
  const canDownload = capabilities.has("export.download");
  const canDownloadPackage = capabilities.hasResourceGrant?.("export.download") ?? canDownload;
  const canDownloadRaw = capabilities.hasResourceGrant?.("dataset_version.download_raw") ??
    capabilities.has("dataset_version.download_raw");
  const batches = useQuery({
    queryKey: ["export-upload-batches", scopeKey],
    queryFn: ({ signal }) => loadUploadBatches(scope!, signal),
    enabled: canRead && capabilities.has("upload.read") && Boolean(scope && projectId),
  });
  const startMs = uploadedFrom ? Date.parse(uploadedFrom) : undefined;
  const endMs = uploadedBefore ? Date.parse(uploadedBefore) : undefined;
  const visibleBatches = (batches.data ?? []).filter(batch => {
    if (startMs === undefined || endMs === undefined) return true;
    const time = Date.parse(batch.created_at);
    return time >= startMs && time < endMs;
  });
  const batchOptions = visibleBatches.map((b) => ({
    value: String(b.batch_number),
    label: `第 ${b.batch_number} 次上传 · ${b.channel === "historical" ? "历史上传来源" : b.channel === "oss" ? "OSS" : "网页"} · ${formatDate(b.created_at)}`,
  }));
  const batchesByDay = new Map<string, number[]>();
  for (const batch of visibleBatches) {
    const day = uploadDayFormat.format(new Date(batch.created_at));
    const group = batchesByDay.get(day) ?? [];
    group.push(batch.batch_number);
    batchesByDay.set(day, group);
  }
  const implicitRangeSelection = Boolean(uploadRange) && batchTags.length === 0;
  const explicitNumbers = new Set(batchNumbers);
  const selectedBatchNumbers = new Set(
    allBatches || implicitRangeSelection
      ? visibleBatches.map(b => b.batch_number)
      : uploadRange
        ? visibleBatches.filter(b => explicitNumbers.has(b.batch_number)).map(b => b.batch_number)
        : batchNumbers,
  );
  const allVisibleSelected = batchOptions.length > 0 &&
    batchOptions.every(option => selectedBatchNumbers.has(Number(option.value)));
  const emptyBatchSelection = batchTags.includes("none") || (
    uploadRange && batches.isSuccess && batchNumbers.length > 0 && selectedBatchNumbers.size === 0
  );
  const selectedDays = [...batchesByDay.keys()].filter(day => batchesByDay.get(day)!.every(n => selectedBatchNumbers.has(n)));
  const filteredMode = dataStage === "qc_passed" || hasUploadFilter;
  const [datasetQueryInput, setDatasetQueryInput] = useState("");
  const [datasetQuery, setDatasetQuery] = useState("");
  const [taskQueryInput, setTaskQueryInput] = useState("");
  const [taskQuery, setTaskQuery] = useState("");
  const [cachedDatasets, setCachedDatasets] = useState<
    ReadonlyMap<string, DatasetListItemVm>
  >(() => new Map());
  const [cachedTasks, setCachedTasks] = useState<
    ReadonlyMap<string, CollectionTask>
  >(() => new Map());

  useEffect(() => {
    setDatasetQueryInput("");
    setDatasetQuery("");
    setTaskQueryInput("");
    setTaskQuery("");
    setCachedDatasets(new Map());
    setCachedTasks(new Map());
  }, [scopeKey]);

  useEffect(() => {
    const timer = window.setTimeout(() => setDatasetQuery(datasetQueryInput), 250);
    return () => window.clearTimeout(timer);
  }, [datasetQueryInput]);

  useEffect(() => {
    const timer = window.setTimeout(() => setTaskQuery(taskQueryInput), 250);
    return () => window.clearTimeout(timer);
  }, [taskQueryInput]);

  const datasets = useInfiniteQuery({
    queryKey: ["export-datasets", scopeKey, datasetQuery || null],
    queryFn: ({ pageParam, signal }) =>
      fetchDatasets(
        {
          sort: "activityDesc",
          limit: 100,
          ...(datasetQuery ? { q: datasetQuery } : {}),
          ...(pageParam ? { after: pageParam } : {}),
        },
        signal,
      ),
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (page) =>
      page.pageInfo.hasNextPage ? (page.pageInfo.after ?? undefined) : undefined,
    placeholderData: keepPreviousData,
    enabled: canRead,
    staleTime: 30_000,
  });
  const collectionTasks = useInfiniteQuery({
    queryKey: ["export-collection-tasks", scopeKey, taskQuery || null],
    queryFn: ({ pageParam, signal }) =>
      collectionTaskGateway.list(
        { ...scope!, projectId: projectId!, regionCode: scope!.regionCode! },
        {
          limit: 100,
          ...(taskQuery ? { q: taskQuery } : {}),
          ...(pageParam ? { cursor: pageParam } : {}),
        },
        signal,
      ),
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (page) => page.next_cursor ?? undefined,
    placeholderData: keepPreviousData,
    enabled: canRead && Boolean(scope && projectId),
    staleTime: 30_000,
  });

  useEffect(() => {
    if (!datasets.data?.pages.length) return;
    setCachedDatasets((prev) => {
      const next = new Map(prev);
      for (const page of datasets.data.pages) {
        for (const item of page.items) next.set(item.datasetId, item);
      }
      return next;
    });
  }, [datasets.data]);

  useEffect(() => {
    if (!collectionTasks.data?.pages.length) return;
    setCachedTasks((prev) => {
      const next = new Map(prev);
      for (const page of collectionTasks.data.pages) {
        for (const item of page.items) next.set(item.collection_task_id, item);
      }
      return next;
    });
  }, [collectionTasks.data]);

  const loadedDatasets = useMemo(() => {
    const seen = new Set<string>();
    const items: DatasetListItemVm[] = [];
    for (const page of datasets.data?.pages ?? []) {
      for (const item of page.items) {
        if (seen.has(item.datasetId)) continue;
        seen.add(item.datasetId);
        items.push(item);
      }
    }
    return items;
  }, [datasets.data]);
  const loadedTasks = useMemo(() => {
    const seen = new Set<string>();
    const items: CollectionTask[] = [];
    for (const page of collectionTasks.data?.pages ?? []) {
      for (const item of page.items) {
        if (seen.has(item.collection_task_id)) continue;
        seen.add(item.collection_task_id);
        items.push(item);
      }
    }
    return items;
  }, [collectionTasks.data]);

  const datasetById = useMemo(() => {
    const next = new Map(cachedDatasets);
    for (const item of loadedDatasets) next.set(item.datasetId, item);
    return next;
  }, [cachedDatasets, loadedDatasets]);

  const taskById = useMemo(() => {
    const next = new Map(cachedTasks);
    for (const item of loadedTasks) next.set(item.collection_task_id, item);
    return next;
  }, [cachedTasks, loadedTasks]);

  const allSources = useMemo(
    () => loadedDatasets.map(toSource),
    [loadedDatasets],
  );
  const datasetOptions = useMemo(() => {
    const seen = new Set<string>(allSources.map((source) => source.datasetId));
    const opts: { value: string; label: string }[] = allSources.map((source) => ({
      value: source.datasetId,
      label: source.versionId
        ? `${source.datasetName} · ${source.versionLabel}`
        : source.datasetName,
    }));
    for (const id of appliedDatasetIds) {
      if (seen.has(id)) continue;
      seen.add(id);
      const cached = datasetById.get(id);
      if (cached) {
        const src = toSource(cached);
        opts.unshift({
          value: id,
          label: src.versionId
            ? `${src.datasetName} · ${src.versionLabel}`
            : src.datasetName,
        });
      } else {
        opts.unshift({ value: id, label: id });
      }
    }
    return opts;
  }, [allSources, appliedDatasetIds, datasetById]);

  const taskOptions = useMemo(() => {
    const matching = loadedTasks.filter(
      (task) =>
        appliedDatasetIds.length === 0 ||
        appliedDatasetIds.includes(task.dataset_id),
    );
    const seen = new Set(matching.map((task) => task.collection_task_id));
    const opts = matching.map((task) => ({
      value: task.collection_task_id,
      label: formatTaskOptionLabel(task),
    }));
    for (const id of appliedTasks) {
      if (seen.has(id)) continue;
      seen.add(id);
      const cached = taskById.get(id);
      opts.unshift({
        value: id,
        label: cached ? formatTaskOptionLabel(cached) : id,
      });
    }
    return opts;
  }, [appliedDatasetIds, appliedTasks, loadedTasks, taskById]);

  const datasetNumbers = new Map<string, string>();
  const uniqueTasks = new Map<string, string | null>();
  for (const task of taskById.values()) {
    uniqueTasks.set(task.dataset_id, uniqueTasks.has(task.dataset_id) ? null : task.task_code);
  }
  for (const ds of datasetById.values()) {
    const owner = ds.collectionTaskId && taskById.get(ds.collectionTaskId);
    const code = (owner && owner.task_code) || uniqueTasks.get(ds.datasetId);
    if (code) datasetNumbers.set(ds.datasetId, taskNumber(code));
  }
  const activeSourceFilterCount =
    appliedDatasetIds.length + appliedTasks.length;

  const taskSelectedDatasetIds = useMemo(
    () =>
      appliedTasks
        .map((id) => taskById.get(id)?.dataset_id)
        .filter((id): id is string => Boolean(id)),
    [appliedTasks, taskById],
  );
  const requestedSources = useMemo(() => {
    const targetIds =
      appliedDatasetIds.length > 0
        ? appliedDatasetIds
        : appliedTasks.length > 0
          ? [...new Set(taskSelectedDatasetIds)]
          : [...datasetById.keys()];
    return targetIds
      .filter(
        (id) =>
          (appliedDatasetIds.length === 0 || appliedDatasetIds.includes(id)) &&
          (appliedTasks.length === 0 ||
            appliedTasks.some((tid) => taskById.get(tid)?.dataset_id === id)),
      )
      .map((id) => {
        const known = datasetById.get(id);
        return known
          ? toSource(known)
          : {
              datasetId: id,
              datasetName: id,
              versionId: null,
              versionLabel: "待选择数据",
            };
      });
  }, [appliedDatasetIds, appliedTasks, datasetById, taskById, taskSelectedDatasetIds]);

  const notesByDay = new Map<string, string[]>();
  for (const task of taskById.values()) {
    if (appliedTasks.length && !appliedTasks.includes(task.collection_task_id)) continue;
    if (appliedDatasetIds.length && !appliedDatasetIds.includes(task.dataset_id)) continue;
    for (const [day, note] of Object.entries(task.upload_day_notes ?? {})) {
      const notes = notesByDay.get(day) ?? [];
      notes.push(task.name + "：" + note);
      notesByDay.set(day, notes);
    }
  }
  const updateSourceFilter = (key: string, values: readonly string[]) => {
    setParams(
      (current) => {
        const next = new URLSearchParams(current);
        next.delete(key);
        if (key === "uploadTime" && values.length) next.delete("uploadBatch");
        values.forEach((value) => next.append(key, value));
        return next;
      },
      { replace: true },
    );
  };
  const resetSourceSearch = () => {
    setParams(
      (current) => {
        const next = new URLSearchParams(current);
        [
          "datasetId",
          "task",
          "tag",
          "robotId",
          "q",
          "uploadBatch",
          "uploadTime",
        ].forEach((key) => next.delete(key));
        return next;
      },
      { replace: true },
    );
  };
  return (
    <ExportDestinationProvider>
    <div className={styles.page} data-page-id="P21">
      <StandardPageScaffold
        header={{
          title: "数据导出",
          breadcrumbs: [
            { key: "production", label: "数据生产" },
            { key: "exports", label: "数据导出" },
          ],
        }}
        state={
          <div className={styles.workspace}>
            <Card className={styles.sourceCard}>
              {!canRead && !capabilities.loading && scope && capabilities.has("export.read") ? (
                <PackageBatchPanel scope={scope} datasets={[]} annotated={false} historyOnly
                  canReadAnnotations={capabilities.has("annotation_task.read")} canCreate={false} canDownload={false} />
              ) : scope && !canRead && !capabilities.loading ? (
                <PageState
                  state="forbidden"
                  description="需要数据集读取和导出查看权限。"
                />
              ) : capabilities.loading ||
                (!datasets.data && datasets.isLoading && !datasetQuery) ||
                (Boolean(scope && projectId) && !collectionTasks.data && collectionTasks.isLoading && !taskQuery) ? (
                <PageState state="loading" label="可导出数据" />
              ) : datasets.isError ? (
                <PageState
                  state="error"
                  description={datasets.error.message}
                  onRetry={() => void datasets.refetch()}
                />
              ) : (
                <>
                  <div className={styles.topTabsWrap}>
                    <Tabs
                      activeKey={exportTab}
                      onChange={(key) => setExportTab(key as "compose" | "history")}
                      items={[
                        { key: "compose", label: "新建导出" },
                        { key: "history", label: "导出任务与历史" },
                      ]}
                    />
                  </div>
                  <div hidden={exportTab === "history"}>
                  <div
                    className={`${styles.filterSection} ${styles.stageSelector}`}
                  >
                    <strong>类型</strong>
                    <Radio.Group
                      aria-label="导出数据类型"
                      optionType="button"
                      buttonStyle="solid"
                      value={dataStage}
                      options={(
                        ["annotated", "qc_passed", "raw"] as const
                      ).map((value) => ({ value, label: stageLabels[value] }))}
                      onChange={(event) => {
                        setParams(
                          (current) => {
                            const next = new URLSearchParams(current);
                            next.delete("delivery");
                            next.set("dataStage", event.target.value);
                            return next;
                          },
                          { replace: true },
                        );
                      }}
                    />
                  </div>
                  <section
                    aria-label="选择数据范围"
                    className={styles.filterSection}
                  >
                    <div className={styles.filterGrid}>
                      <div className={`${styles.filterField} ${styles.filterFieldPrimary}`}>
                        <label htmlFor="export-dataset-filter">数据集</label>
                        <Select
                          allowClear
                          showSearch
                          id="export-dataset-filter"
                          loading={datasets.isFetching}
                          maxTagCount="responsive"
                          mode="multiple"
                          optionFilterProp="label"
                          searchValue={datasetQueryInput}
                          onSearch={(value) => setDatasetQueryInput(value.trim())}
                          popupRender={(menu) =>
                            datasets.hasNextPage ? (
                              <>
                                {menu}
                                <div style={{ padding: "4px 8px", borderTop: "1px solid #f0f0f0" }}>
                                  <Button
                                    block
                                    size="small"
                                    type="link"
                                    loading={datasets.isFetchingNextPage}
                                    onMouseDown={(event) => event.preventDefault()}
                                    onClick={() => void datasets.fetchNextPage()}
                                  >
                                    加载更多数据集
                                  </Button>
                                </div>
                              </>
                            ) : (
                              menu
                            )
                          }
                          options={datasetOptions}
                          placeholder="全部数据集"
                          value={appliedDatasetIds}
                          onChange={(values) =>
                            updateSourceFilter("datasetId", values)
                          }
                        />
                      </div>
                      <div className={`${styles.filterField} ${styles.filterFieldPrimary}`}>
                        <label htmlFor="export-task-filter">任务</label>
                        <Select
                          allowClear
                          showSearch
                          id="export-task-filter"
                          loading={collectionTasks.isFetching}
                          maxTagCount="responsive"
                          mode="multiple"
                          optionFilterProp="label"
                          searchValue={taskQueryInput}
                          onSearch={(value) => setTaskQueryInput(value.trim())}
                          popupRender={(menu) =>
                            collectionTasks.hasNextPage ? (
                              <>
                                {menu}
                                <div style={{ padding: "4px 8px", borderTop: "1px solid #f0f0f0" }}>
                                  <Button
                                    block
                                    size="small"
                                    type="link"
                                    loading={collectionTasks.isFetchingNextPage}
                                    onMouseDown={(event) => event.preventDefault()}
                                    onClick={() => void collectionTasks.fetchNextPage()}
                                  >
                                    加载更多任务
                                  </Button>
                                </div>
                              </>
                            ) : (
                              menu
                            )
                          }
                          options={taskOptions}
                          placeholder="全部任务"
                          value={appliedTasks}
                          onChange={(values) =>
                            updateSourceFilter("task", values)
                          }
                        />
                      </div>
                      <div className={`${styles.filterField} ${styles.filterFieldSecondary}`}>
                        <label htmlFor="export-upload-start">上传时间</label>
                        <DatePicker.RangePicker
                          id={{
                            start: "export-upload-start",
                            end: "export-upload-end",
                          }}
                          placeholder={["开始时间", "结束时间"]}
                          format="YYYY-MM-DD HH:mm"
                          showTime={{
                            format: "HH:mm",
                            defaultOpenValue: [
                              dayjs().startOf("day"),
                              dayjs().endOf("day"),
                            ],
                          }}
                          value={uploadRange ? [...uploadRange] : null}
                          onChange={(range) =>
                            updateSourceFilter(
                              "uploadTime",
                              range?.[0] && range[1]
                                ? [range[0], range[1]].map((value) =>
                                    value.startOf("minute").toISOString(),
                                  )
                                : [],
                            )
                          }
                        />
                      </div>
                      <div className={`${styles.filterField} ${styles.filterFieldSecondary}`}>
                        <label htmlFor="export-upload-days">按上传日期选择批次（北京时间）</label>
                        <Select id="export-upload-days" mode="multiple" allowClear showSearch
                          placeholder="选择要纳入的日期" optionFilterProp="label" maxTagCount="responsive"
                          loading={batches.isFetching} value={selectedDays}
                          options={[...batchesByDay.keys()].sort().reverse().map(day => ({
                            value: day, label: [day, batchesByDay.get(day)!.length + " 个批次", ...(notesByDay.get(day) ?? [])].join(" · "),
                          }))}
                          onChange={(days: string[]) => {
                            const next = new Set(selectedBatchNumbers);
                            const included = new Set(days);
                            for (const day of selectedDays) {
                              if (!included.has(day)) batchesByDay.get(day)!.forEach(n => next.delete(n));
                            }
                            for (const day of days) batchesByDay.get(day)!.forEach(n => next.add(n));
                            updateSourceFilter("uploadBatch", next.size ? [...next].map(String) : ["none"]);
                          }}
                        />
                      </div>
                      <div className={`${styles.filterField} ${styles.filterFieldSecondary}`}>
                        <label htmlFor="export-upload-batch">上传批次</label>
                        <Select
                          allowClear
                          showSearch
                          optionFilterProp="label"
                          id="export-upload-batch"
                          placeholder={
                            uploadRange && batches.isSuccess && !batchOptions.length
                              ? "所选时间内无上传批次"
                              : uploadRange || batchTags.includes("none") ? "选择上传批次" : "全部上传批次"
                          }
                          notFoundContent={uploadRange && batches.isSuccess && !batchOptions.length ? "所选时间内无匹配批次" : undefined}
                          loading={batches.isFetching}
                          mode="multiple"
                          maxTagCount="responsive"
                          value={[...selectedBatchNumbers].map(String)}
                          options={batchOptions}
                          onChange={(values: string[]) =>
                            updateSourceFilter(
                              "uploadBatch",
                              batchOptions.length &&
                                values.length === batchOptions.length
                                ? ["all"]
                                : !values.length && uploadRange ? ["none"] : values,
                            )
                          }
                        />
                      </div>
                    </div>
                    <div className={styles.filterActions}>
                      <Checkbox
                        checked={allVisibleSelected}
                        indeterminate={!allVisibleSelected && selectedBatchNumbers.size > 0}
                        disabled={!batchOptions.length}
                        onChange={(e) =>
                          updateSourceFilter(
                            "uploadBatch",
                            e.target.checked ? ["all"] : uploadRange ? ["none"] : [],
                          )
                        }
                      >
                        全选上传批次
                      </Checkbox>
                      {scope && selectedBatchNumbers.size > 0 && <BatchQCDownload scope={scope} numbers={[...selectedBatchNumbers]} />}
                      {batches.isError && (
                        <Button
                          size="small"
                          onClick={() => void batches.refetch()}
                        >
                          批次读取失败，重试
                        </Button>
                      )}
                      <Button
                        disabled={
                          activeSourceFilterCount === 0 && !hasUploadFilter
                        }
                        icon={<RefreshCcw aria-hidden="true" size={14} />}
                        size="small"
                        type="text"
                        onClick={resetSourceSearch}
                      >
                        清空筛选
                      </Button>
                    </div>
                    {dataStage !== "raw" &&
                      !filteredMode &&
                      appliedTasks.length > 0 && (
                        <span className={styles.filterHint}>
                          显示任务所属数据集内的数据
                        </span>
                      )}
                  </section>
                  </div>

                  {scope && emptyBatchSelection ? (
                    <>
                      <div className={styles.emptyBatchBanner}>
                        <p role="status">请选择要纳入的上传日期或批次。</p>
                        <Button size="small" type="primary" ghost onClick={() => updateSourceFilter("uploadBatch", [])}>
                          显示全部上传批次
                        </Button>
                      </div>
                      {scope && canRead && <ExportTaskList scope={scope} />}
                    </>
                  ) : dataStage === "raw" ? (
                    <>
                      <div hidden={exportTab === "history"}>
                      <Suspense
                        fallback={<PageState state="loading" label="原始数据" />}
                      >
                        <RawDataExportPanel
                        datasetNumbers={datasetNumbers}
                        scope={scope}
                        datasetIds={
                          hasUploadFilter
                            ? appliedDatasetIds
                            : requestedSources.map((source) => source.datasetId)
                        }
                        taskIds={appliedTasks}
                        uploadedFrom={uploadedFrom}
                        uploadedBefore={uploadedBefore}
                        batchNumbers={batchNumbers}
                        allBatches={allBatches}
                        hasFilter={
                          activeSourceFilterCount > 0 || hasUploadFilter
                        }
                        canRead={capabilities.has("upload.read") || canDownloadRaw}
                        canCreate={canCreate}
                        canDownload={canDownloadRaw}
                        canDownloadDataset={id => capabilities.has("dataset_version.download_raw") ||
                          Boolean(id && capabilities.has("dataset_version.download_raw/dataset:" + id))}
                      />
                      </Suspense>
                      </div>
                      {exportTab === "history" && (
                        <PackageBatchPanel
                          scope={scope}
                          datasets={[]}
                          annotated={false}
                          historyOnly
                          activeView="history"
                          canReadAnnotations={capabilities.has("annotation_task.read")}
                          canCreate={false}
                          canDownload={canDownloadPackage}
                        />
                      )}
                    </>
                  ) : (
                    <PackageBatchPanel
                      activeView={exportTab}
                      datasetNumbers={datasetNumbers}
                      key={`${scopeKey}:${dataStage}:${uploadedFrom ?? ""}:${uploadedBefore ?? ""}:${batchTags.join(",")}:${appliedDatasetIds.join(",")}:${requestedSources.map((s) => s.datasetId).join(",")}:${appliedTasks.join(",")}:${activeSourceFilterCount}`}
                      scope={scope}
                      datasets={
                        activeSourceFilterCount > 0
                          ? requestedSources.map((s) => ({
                              id: s.datasetId,
                              name: s.datasetName,
                            }))
                          : []
                      }
                      filter={
                        filteredMode
                          ? {
                              stage: dataStage,
                              uploaded_from: uploadedFrom,
                              uploaded_before: uploadedBefore,
                              ...(allBatches
                                ? { all_batches: true }
                                : batchNumbers.length
                                  ? { batch_numbers: batchNumbers }
                                  : {}),
                            }
                          : undefined
                      }
                      datasetIds={appliedDatasetIds}
                      taskIds={appliedTasks}
                      annotated={dataStage === "annotated"}
                      canReadRaw={capabilities.has("upload.read") || canDownloadRaw}
                      canReadAnnotations={capabilities.has(
                        "annotation_task.read",
                      )}
                      canCreate={canCreate}
                      canDownload={canDownloadPackage}
                      canDownloadData={data => canDownload ||
                        capabilities.has("export.download/version:" + data.data_version_id) ||
                        capabilities.has("export.download/dataset:" + data.identity.dataset_id)}
                    />
                  )}
                </>
              )}
            </Card>
          </div>
        }
      />
    </div>
    </ExportDestinationProvider>
  );
}

export default DataExportPage;
