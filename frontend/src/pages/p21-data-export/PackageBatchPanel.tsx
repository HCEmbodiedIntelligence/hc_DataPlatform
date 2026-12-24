import { MAX_EXPORT_ITEMS } from "../../shared/lib/ordered-transfer";
import { formatMediaDuration } from "../../shared/lib/metric-presentation";
import { formatReadableDataTitle, readableSourceTitle, ResourceLabel } from "../../shared/lib/resource-labels";
import { useEffect, useMemo, useRef, useState } from "react";
import { useInfiniteQuery, useMutation, useQuery, useQueryClient, type InfiniteData } from "@tanstack/react-query";
import {
  Alert,
  Button,
  Card,
  Checkbox,
  Empty,
  Progress,
  Radio,
  Select,
  Skeleton,
  Space,
} from "antd";
import { episodeItem, useExportHistory, type ExportRecord } from "../../features/exports/export-history";
import { ExportContents, ExportReceipt, JobOssPaths } from "./ExportHistoryDetails";
import { ExportControls, useExportDestination } from "../../features/exports/ExportControls";
import type { ExportDestination } from "../../features/exports/oss-export";
import { RefreshCw, X } from "lucide-react";
import styles from "./PackageBatchPanel.module.css";
import type { Scope } from "../../shared/scope/model";
import { formatBytes } from "../../features/ingest/upload/upload-contract";
import { startPackageExport } from "../../features/exports/package-export-task";
import { ExportTaskList, type ServerExportTask } from "../../features/exports/ExportTaskList";
import { ExportLabelFilter, useExportLabels } from "./ExportLabelFilter";
import { CollectionAnnotationChooser } from "./CollectionAnnotationChooser";
import { ExportPreflightCard } from "./ExportPreflightCard";
import {
  commandPackageJob,
  listPackageJobs,
  loadExportFormats,
  loadPackageCandidates,
  loadUploadCandidates,
  type PackageExportFilter,
  type AnnotationSelection,
  type BatchMode,
  type PackageData,
  type PackageJob,
} from "../../features/exports/package-deliveries";

const phases = {
  queued: "等待处理",
  verifying: "校验固定来源",
  projecting: "生成集合",
  archiving: "归档文件",
  uploading: "上传归档",
  completed: "已完成",
  failed: "导出失败",
  cancelled: "已取消",
};

function formatName(job: PackageJob) {
  const { plan } = job;
  if (plan.archive_format === "original_collection_zip/1") return "原始文件";
  if (plan.archive_format.startsWith("mcap_collection_zip/")) return "MCAP 集合";
  if (plan.archive_format === "holobrain_collection_zip/10")
    return "HoloBrain（双臂和夹爪）";
  if (["holobrain_collection_zip/5", "holobrain_collection_zip/6", "holobrain_collection_zip/7", "holobrain_collection_zip/8", "holobrain_collection_zip/9"].includes(plan.archive_format))
    return "HoloBrain（16维，双臂和夹爪）";
  if (plan.archive_format.startsWith("holobrain_collection_zip/"))
    return "HoloBrain（19维，含腰部）";
  if (plan.archive_format === "lerobot_collection_zip/5") {
    const tags = [
      ...(plan.include_waist === true ? ["含腰部"] : []),
      ...(plan.merge_gripper_into_action === false ? ["分离手部"] : []),
      ...(plan.val_split_ratio ? [`val ${Math.round(plan.val_split_ratio * 100)}%`] : []),
      ...(plan.task_instruction_lang === "zh" ? ["中文指令"] : []),
    ];
    return tags.length ? `LeRobot（RGB · ${tags.join(" · ")}）` : "LeRobot（RGB）";
  }
  if (plan.archive_format === "lerobot_rgbd_collection_zip/3") {
    const tags = [
      ...(plan.include_waist === true ? ["含腰部"] : []),
      ...(plan.merge_gripper_into_action === false ? ["分离手部"] : []),
      ...(plan.val_split_ratio ? [`val ${Math.round(plan.val_split_ratio * 100)}%`] : []),
      ...(plan.task_instruction_lang === "zh" ? ["中文指令"] : []),
    ];
    return tags.length ? `LeRobot（RGB-D · ${tags.join(" · ")}）` : "LeRobot（RGB-D）";
  }
  if (plan.archive_format === "lerobot_collection_zip/4")
    return plan.merge_gripper_into_action === false ? "LeRobot（RGB · 分离手部）" : "LeRobot（RGB）";
  if (plan.archive_format === "lerobot_rgbd_collection_zip/2")
    return plan.merge_gripper_into_action === false ? "LeRobot（RGB-D · 分离手部）" : "LeRobot（RGB-D）";
  if (plan.archive_format === "lerobot_collection_zip/3") return "LeRobot（RGB）";
  if (plan.archive_format === "lerobot_rgbd_collection_zip/1") return "LeRobot（RGB-D）";
  if (plan.archive_format === "lerobot_collection_zip/2") return "LeRobot（历史完整包）";
  if (plan.archive_format.startsWith("hc_lerobot_collection_zip/")) return "LeRobot（原始 MCAP，HC 对齐）";
  if (plan.archive_format === "lerobot_collection_zip/1")
    return plan.modalities === "rgb"
      ? "LeRobot RGB（不含深度）"
      : "LeRobot RGB-D（含深度）";
  return "Episode 归档";
}

function serverJobProgress(job: PackageJob): { detail: string; percent?: number } {
  if (job.phase === "uploading" && job.size_bytes) {
    return {
      percent: Math.min(100, Math.floor((job.uploaded_bytes / job.size_bytes) * 100)),
      detail: `已上传 ${formatBytes(job.uploaded_bytes)} / ${formatBytes(job.size_bytes)}`,
    };
  }
  if (job.total_bytes) {
    return {
      percent: Math.min(100, Math.floor((job.processed_bytes / job.total_bytes) * 100)),
      detail: job.total_files
        ? `${phases[job.phase]} · ${job.processed_files}/${job.total_files} 个文件`
        : phases[job.phase],
    };
  }
  if (job.total_files) {
    return {
      percent: Math.min(100, Math.floor((job.processed_files / job.total_files) * 100)),
      detail: `${phases[job.phase]} · ${job.processed_files}/${job.total_files} 个文件`,
    };
  }
  return {
    detail: `服务端正在${phases[job.phase]}，刷新页面不会中断`,
  };
}

function depthSummary(job: PackageJob) {
  if (job.plan.format !== "hc-collection-delivery-plan/1")
    return "含已采集深度";
  const excluded = job.plan.modalities === "rgb";
  const count = job.plan.members.reduce(
    (total, member) =>
      total +
      (excluded
        ? member.excluded_depth_features.length
        : Object.keys(member.selected_depth_profiles).length),
    0,
  );
  if (!count) return "无深度数据";
  return excluded ? `已排除 ${count} 项深度数据` : `含 ${count} 项深度数据`;
}

const formatDescriptions: Record<string, string> = {
  original: "保留入库原样录制与原始标注，不做任何格式转码",
  mcap: "保留原始 ROS 2 话题流，适合回放核验与离线重处理",
  lerobot: "仅含彩色视频与状态 Parquet，体积精简，适合纯视觉策略训练",
  lerobot_rgbd: "包含彩色与深度图完整模态，适合多模态/3D 策略训练",
  holobrain: "按机器人关节维度规范对齐生成 HoloBrain 训练数据集",
  hc_lerobot: "保留原始 MCAP 对齐结构并封装为 HC-LeRobot 格式",
};

const builtInFormats = [
  {
    value: "original",
    title: "原始文件",
    label: "原始文件及标注",
    description: formatDescriptions.original,
  },
  {
    value: "mcap",
    title: "MCAP",
    label: "MCAP 数据包集合",
    description: formatDescriptions.mcap,
  },
  {
    value: "lerobot",
    title: "LeRobot（RGB）",
    label: "LeRobot（RGB，默认）",
    description: formatDescriptions.lerobot,
  },
  {
    value: "lerobot_rgbd",
    title: "LeRobot（RGB-D）",
    label: "LeRobot（RGB-D，含深度）",
    description: formatDescriptions.lerobot_rgbd,
  },
] as const;
export function PackageBatchPanel({
  scope,
  datasets,
  annotated,
  filter,
  datasetNumbers,
  datasetIds = [],
  taskIds = [],
  canReadAnnotations,
  canReadRaw = false,
  canCreate,
  canDownload,
  canDownloadData = () => canDownload,
  historyOnly = false,
  activeView = "all",
  onExportStarted,
}: {
  scope: Scope | null;
  datasets: { id: string; name: string }[];
  annotated: boolean;
  filter?: PackageExportFilter;
  datasetNumbers?: ReadonlyMap<string, string>;
  datasetIds?: readonly string[];
  taskIds?: readonly string[];
  canReadAnnotations: boolean;
  canReadRaw?: boolean;
  canCreate: boolean;
  canDownload: boolean;
  canDownloadData?: (data: PackageData) => boolean;
  historyOnly?: boolean;
  activeView?: "all" | "compose" | "history";
  onExportStarted?: () => void;
}) {
  const formats = useQuery({
    queryKey: ["export-formats", scope],
    queryFn: ({ signal }) => loadExportFormats(scope!, signal),
    enabled: Boolean(scope) && canDownload,
  });
  const deliveryFormats = [
    ...builtInFormats,
    ...(formats.data ?? [])
      .filter(
        (f) =>
          !["lerobot", "lerobot_rgbd", "hc_lerobot", "mcap", "original", "independent"].includes(f.id) &&
          (!annotated || f.supports_annotations),
      )
      .map((f) => ({
        value: f.id,
        title: f.title,
        label: f.title,
        description:
          formatDescriptions[f.id] ??
          (f.id.startsWith("holobrain") ? formatDescriptions.holobrain : "按平台训练规范对齐的标准交付集合"),
      })),
  ];
  const [datasetId, setDatasetId] = useState(datasets[0]?.id);
  const [selected, setSelected] = useState<Record<string, PackageData>>({});
  const [annotations, setAnnotations] = useState<
    Record<string, AnnotationSelection | null>
  >({});
  const [mode, setMode] = useState<BatchMode>("lerobot");
  const [mergeGripperIntoAction, setMergeGripperIntoAction] = useState(true);
  const [includeWaist, setIncludeWaist] = useState(false);
  const [enableValSplit, setEnableValSplit] = useState(false);
  const [valSplitRatio, setValSplitRatio] = useState<number>(0.1);
  const [taskInstructionLang, setTaskInstructionLang] = useState<"en" | "zh">("en");
  const [selectionError, setSelectionError] = useState<string | null>(null);
  const qcBundle = filter?.stage === "qc_passed";
  const [showIndividual, setShowIndividual] = useState(false);
  const [expandedSelection, setExpandedSelection] = useState(false);
  const selectionLimit = mode === "holobrain" ? undefined : mode === "independent" && !qcBundle ? 100 : MAX_EXPORT_ITEMS;
  const selectedPageBatches = useRef(new Map<string, number[]>());
  const selectedPageFileNames = useRef(new Map<string, string>());
  const [selectingAll, setSelectingAll] = useState(false);
  const [creatingCount, setCreatingCount] = useState(0);
  const [downloadingJobId, setDownloadingJobId] = useState<string | null>(null);
  const [persistingJobId, setPersistingJobId] = useState<string | null>(null);
  const queryClient = useQueryClient();
  const exportDestination = useExportDestination();
  const receipts = useExportHistory(scope);
  const lifetime = useRef<AbortController | null>(null);
  const pending = useRef<{ signature: string; key: string } | null>(null);
  useEffect(() => {
    const c = new AbortController();
    lifetime.current = c;
    return () => c.abort();
  }, []);
  const candidateDatasetIds = annotated
    ? datasets.map((dataset) => dataset.id)
    : datasetId ? [datasetId] : [];
  const datasetNames = new Map(datasets.map((dataset) => [dataset.id, dataset.name]));
  const showDatasetName = !filter && annotated && datasets.length > 1;
  const candidates = useInfiniteQuery({
    queryKey: ["package-batch-candidates", scope, candidateDatasetIds, annotated],
    initialPageParam: candidateDatasetIds.map((id) => ({
      id,
      cursor: undefined as { collectionId: string; offset: number } | undefined,
    })),
    queryFn: async ({ signal, pageParam }) => {
      const pages = await Promise.all(pageParam.map(({ id, cursor }) =>
        loadPackageCandidates(scope!, id, signal, cursor, annotated ? "annotated" : "dataset"),
      ));
      return {
        items: pages.flatMap((page) => page.items),
        total: pages.reduce((sum, page) => sum + page.total, 0),
        legacy_episode_count: pages.reduce((sum, page) => sum + page.legacy_episode_count, 0),
        source_file_names: Object.fromEntries(
          pages.flatMap((page) => Object.entries(page.source_file_names ?? {})),
        ),
        next: pages.flatMap((page) =>
          page.next_offset !== null && page.collection_version_id
            ? [{ id: page.dataset_id, cursor: { collectionId: page.collection_version_id, offset: page.next_offset } }]
            : [],
        ),
      };
    },
    enabled:
      Boolean(scope) && !historyOnly && !filter && candidateDatasetIds.length > 0 && (!annotated || canReadAnnotations),
    staleTime: 0,
    getNextPageParam: (page) => page.next.length ? page.next : undefined,
  });
  const uploadCandidates = useInfiniteQuery({
    queryKey: ["export-upload-candidates", scope, filter, datasetIds, taskIds],
    initialPageParam: undefined as string | undefined,
    queryFn: ({ signal, pageParam }) => loadUploadCandidates(scope!, filter!, datasetIds, taskIds, signal, pageParam),
    enabled: Boolean(scope && filter) && !historyOnly && (!annotated || canReadAnnotations),
    getNextPageParam: (page) => page.next_after ?? undefined,
  });
  const list = filter ? uploadCandidates : candidates;
  const uploaded = uploadCandidates.data?.pages.flatMap(p => p.items) ?? [];
  const batchLabels = new Map(uploaded.map(row => [row.data.data_version_id,
    row.batch_numbers.length ? row.batch_numbers.map(n => `第 ${n} 次上传`).join("、") : "历史数据 · 无批次编号"]));
  const sourceFileNames = new Map<string, string>(
    filter ? selectedPageFileNames.current : [],
  );
  const candidateMeta = new Map<
    string,
    { taskName?: string | null; sourceDisplayName?: string | null; durationSec?: number | null }
  >();
  if (filter) {
    for (const row of uploaded) {
      if (row.source_file_name) {
        sourceFileNames.set(row.data.data_version_id, row.source_file_name);
      }
      candidateMeta.set(row.data.data_version_id, {
        taskName: row.task_name ?? null,
        sourceDisplayName: row.source_display_name ?? null,
        durationSec: row.duration_sec ?? null,
      });
    }
  } else {
    for (const page of candidates.data?.pages ?? []) {
      for (const [id, name] of Object.entries(page.source_file_names ?? {})) {
        sourceFileNames.set(id, name);
      }
    }
  }
  const jobs = useInfiniteQuery({
    queryKey: ["package-batch-jobs", scope, canReadAnnotations],
    initialPageParam: undefined as string | undefined,
    queryFn: ({ signal, pageParam }) =>
      listPackageJobs(scope!, signal, pageParam),
    enabled: Boolean(scope),
    getNextPageParam: (page) =>
      page.length === 25 ? page.at(-1)?.job_id : undefined,
    refetchInterval: (q) =>
      q.state.data?.pages
        .flat()
        .some((j) => j.status === "PENDING" || j.status === "RUNNING")
        ? 1500
        : false,
  });
  const visibleJobs = jobs.data?.pages.flat() ?? [];
  const jobReceipts = new Map<string, ExportRecord[]>();
  const historyRows: Array<{ time: number; job: PackageJob } | { time: number; receipt: ExportRecord }> = [];
  const loadedJobs = new Set(jobs.error ? [] : visibleJobs.map(job => job.job_id));
  for (const receipt of receipts) {
    if ((receipt.source === "bundle" && !(receipt.jobId && loadedJobs.has(receipt.jobId))) || (receipt.source === "raw" && canReadRaw))
      historyRows.push({ time: receipt.created, receipt });
    if (receipt.jobId) {
      const previous = jobReceipts.get(receipt.jobId);
      if (previous) previous.push(receipt);
      else jobReceipts.set(receipt.jobId, [receipt]);
    }
  }
  if (!jobs.error) {
    for (const job of visibleJobs) {
      const latestOssExport = Math.max(
        0,
        ...(job.oss_exports ?? []).map((item) => Date.parse(item.exported_at)),
      );
      historyRows.push({
        time: Math.max(
          Date.parse(job.created_at),
          jobReceipts.get(job.job_id)?.[0]?.created ?? 0,
          latestOssExport,
        ),
        job,
      });
    }
  }
  historyRows.sort((a, b) => b.time - a.time);
  const items = filter ? uploaded.map(row => row.data) : candidates.data?.pages.flatMap((p) => p.items) ?? [];
  const selections = useMemo(() => Object.values(selected).sort((a, b) =>
    a.data_version_id.localeCompare(b.data_version_id),
  ), [selected]);
  const labelFilter = useExportLabels(scope, selections, canReadAnnotations && !historyOnly);
  const individual = annotated && !labelFilter.active && (selections.length === 1 || showIndividual ||
    selections.some(d => annotations[d.data_version_id]?.track.annotation_ids.length));
  const useBatchAnnotations = labelFilter.active || (annotated && !individual);
  const missingAnnotations = useBatchAnnotations
    ? !labelFilter.ready || !labelFilter.members.length || (!labelFilter.active && labelFilter.members.length !== selections.length)
    : individual && selections.some(d => !annotations[d.data_version_id]);
  const incompatibleFormat = labelFilter.active && !["lerobot", "lerobot_rgbd", "mcap", "holobrain"].includes(mode);
  function resetSelection() {
    selectedPageFileNames.current = new Map();
    setSelected({});
    setAnnotations({});
    setShowIndividual(false);
    setExpandedSelection(false);
    labelFilter.setLabels([]);
    labelFilter.setTaskChoices({});
  }
  const mutation = useMutation({
    mutationFn: (action: { kind: "cancel"; job: PackageJob }) =>
      commandPackageJob(scope!, action.job, action.kind, lifetime.current!.signal),
    onSuccess: () => jobs.refetch(),
  });
  const activeServerTasks: ServerExportTask[] = visibleJobs
    .filter((job) => job.status === "PENDING" || job.status === "RUNNING")
    .map((job) => {
      const progress = serverJobProgress(job);
      return {
        jobId: job.job_id,
        label: `${formatName(job)} · ${job.plan.members.length} 条`,
        phaseLabel: phases[job.phase],
        detail: progress.detail,
        progress: progress.percent,
        canCancel: canCreate,
        cancelling: mutation.isPending,
        onCancel: () => mutation.mutate({ kind: "cancel", job }),
      };
    });

  function startJob(action: "create" | "retry" | "download", destination: ExportDestination, job?: PackageJob) {
    if (!scope) return;
    const members = useBatchAnnotations ? labelFilter.members : selections.map(data => ({ data, annotation: annotated ? annotations[data.data_version_id] : null }));
    const isTrainingLerobot = mode === "lerobot" || mode === "lerobot_rgbd";
    const signature = JSON.stringify({
      mode,
      members,
      filter,
      ...(isTrainingLerobot
        ? {
            mergeGripperIntoAction,
            includeWaist,
            ...(enableValSplit ? { valSplitRatio } : {}),
            ...(taskInstructionLang === "zh" ? { taskInstructionLang } : {}),
          }
        : {}),
    });
    if (pending.current?.signature !== signature)
      pending.current = { signature, key: crypto.randomUUID() };
    const key = pending.current.key;
    const title = job ? formatName(job) : deliveryFormats.find(format => format.value === mode)?.title ?? mode;
    if (action === "create") setCreatingCount(c => c + 1);
    if (action === "download" && job) {
      if (destination === "oss") setPersistingJobId(job.job_id);
      else setDownloadingJobId(job.job_id);
    }
    let settledRequest = false;
    const settleRequest = () => {
      if (settledRequest) return;
      settledRequest = true;
      if (action === "create") setCreatingCount(c => Math.max(0, c - 1));
    };
    void startPackageExport({
      scope, mode, mergeGripperIntoAction: isTrainingLerobot ? mergeGripperIntoAction : undefined, includeWaist: isTrainingLerobot ? includeWaist : undefined, valSplitRatio: isTrainingLerobot && enableValSplit ? valSplitRatio : null, ...(isTrainingLerobot && taskInstructionLang === "zh" ? { taskInstructionLang } : {}), selections: members, filter, datasetNumbers, destination, action, job, key,
      onSettledRequest: settleRequest,
      label: `${title} · ${job?.plan.members.length ?? members.length} 条`,
      onJob: updated => {
        if (pending.current?.key === key) pending.current = null;
        queryClient.setQueryData<InfiniteData<PackageJob[]>>(["package-batch-jobs", scope, canReadAnnotations], cache => {
          if (!cache) return { pages: [[updated]], pageParams: [undefined] };
          const exists = cache.pages.some(page => page.some(item => item.job_id === updated.job_id));
          return { ...cache, pages: cache.pages.map((page, i) => !i && !exists ? [updated, ...page]
            : page.map(item => item.job_id === updated.job_id ? updated : item)) };
        });
      },
    }).finally(() => {
      settleRequest();
      if (action === "download" && job) {
        if (destination === "oss") setPersistingJobId(curr => (curr === job.job_id ? null : curr));
        else setDownloadingJobId(curr => (curr === job.job_id ? null : curr));
      }
    }).then(() => queryClient.invalidateQueries({ queryKey: ["package-batch-jobs", scope] }));
  }

  const loadedDownloadable = useMemo(() => items.filter(canDownloadData), [items, canDownloadData]);
  const allLoadedSelected = loadedDownloadable.length > 0 && loadedDownloadable.every(d => Boolean(selected[d.data_version_id]));
  const someLoadedSelected = !allLoadedSelected && loadedDownloadable.some(d => Boolean(selected[d.data_version_id]));

  function selectLoaded() {
    setSelectionError(null);
    const next: Record<string, PackageData> = {};
    for (const data of loadedDownloadable) {
      if (selectionLimit !== undefined && Object.keys(next).length >= selectionLimit) {
        setSelectionError(`每个压缩包最多选择 ${selectionLimit} 条 Episode。`);
        break;
      }
      next[data.data_version_id] = data;
    }
    if (Object.keys(next).length) setSelected(next);
    else resetSelection();
  }
  async function selectFiltered() {
    if (!scope || !filter) return;
    setSelectionError(null);
    setSelectingAll(true);
    try {
      const next: Record<string, PackageData> = {};
      const allBatches = new Map<string, number[]>();
      const allFileNames = new Map<string, string>();
      let page = uploadCandidates.data?.pages[0];
      const cursors = new Set<string>();
      while (page) {
        for (const { data, batch_numbers, source_file_name } of page.items) {
          if (!canDownloadData(data)) continue;
          next[data.data_version_id] = data;
          allBatches.set(data.data_version_id, batch_numbers);
          if (source_file_name) {
            allFileNames.set(data.data_version_id, source_file_name);
          }
          if (selectionLimit !== undefined && allBatches.size > selectionLimit) {
            throw new Error(`可下载的筛选结果超过每包 ${selectionLimit} 条的上限，请缩小筛选范围。`);
          }
        }
        if (!page.next_after) break;
        if (cursors.has(page.next_after)) throw new Error("候选数据已变化，请刷新后重试。");
        cursors.add(page.next_after);
        page = await loadUploadCandidates(scope, filter, datasetIds, taskIds, lifetime.current!.signal, page.next_after);
      }
      lifetime.current!.signal.throwIfAborted();
      selectedPageBatches.current = allBatches;
      selectedPageFileNames.current = allFileNames;
      if (Object.keys(next).length) setSelected(next);
      else resetSelection();
    } catch (error) {
      setSelectionError(error instanceof Error ? error.message : "全选失败，请重试。");
    } finally {
      setSelectingAll(false);
    }
  }
  function select(data: PackageData, enabled: boolean) {
    setSelectionError(null);
    if (
      enabled &&
      !selected[data.data_version_id] &&
      selectionLimit !== undefined && selections.length >= selectionLimit
    ) {
      setSelectionError(`每个压缩包最多选择 ${selectionLimit} 条 Episode。`);
      return;
    }
    if (
      enabled &&
      selections.some(
        (d) =>
          d.identity.dataset_id === data.identity.dataset_id &&
          d.identity.episode_id === data.identity.episode_id &&
          d.data_version_id !== data.data_version_id,
      )
    ) {
      setSelectionError("同一 Episode 只能选择一个数据版本，请先移除旧选择。");
      return;
    }
    if (!enabled && selections.length === 1) {
      resetSelection();
      return;
    }
    if (!enabled)
      setAnnotations((current) => {
        const next = { ...current };
        delete next[data.data_version_id];
        return next;
      });
    setSelected((current) => {
      const next = { ...current };
      if (enabled) next[data.data_version_id] = data;
      else delete next[data.data_version_id];
      return next;
    });
  }
  const submitDisabled =
    !scope || !canCreate || selectingAll ||
    !selections.length || !selections.every(canDownloadData) ||
    missingAnnotations || incompatibleFormat ||
    ((annotated || labelFilter.active) && !canReadAnnotations);
  const submitHint = !scope
    ? "请先选择项目与区域作用域"
    : !canCreate
      ? "当前账号缺少导出创建权限"
      : !selections.length
        ? "请先在左侧勾选要导出的 Episode"
        : incompatibleFormat
          ? "按标签筛选导出仅支持 LeRobot、MCAP 或 HoloBrain"
          : missingAnnotations
            ? "正在加载或等待确认标注分段"
            : exportDestination[0] === "oss"
              ? "打包完成后将直接转存至云端 OSS，无需本地下载等待"
              : "打包就绪后将通过浏览器直连 OSS 下载，无需手动选文件夹";

  return (
    <div className={styles.panel}>
      <ExportTaskList scope={scope} serverTasks={activeServerTasks} />
      {!historyOnly && <section
        className={styles.composer}
        aria-label="导出数据和格式"
        hidden={activeView === "history"}
      >
        <div className={styles.composeSplit}>
        <div className={styles.composeLeft}>
        <section
          className={styles.section}
          aria-labelledby="package-source-title"
        >
          <div className={styles.sectionHeading}>
            <h3 id="package-source-title">数据</h3>
            {!filter && !annotated && datasets.length > 1 && (
              <Select
                className={styles.datasetSelect}
                aria-label="标准包数据集"
                size="small"
                value={datasetId}
                showSearch
                optionFilterProp="label"
                options={datasets.map((d) => ({ value: d.id, label: d.name }))}
                onChange={setDatasetId}
              />
            )}
            {list.isSuccess && (
              <span className={styles.count} aria-live="polite">
                {annotated ? "标注完成" : "共"} {list.data.pages[0]?.total ?? 0} 条 · 已选 {selections.length} 条
              </span>
            )}
          </div>
          {list.error && (
            <Alert
              showIcon
              type="error"
              title="标准包候选读取失败"
              description={list.error.message}
              action={
                <Button onClick={() => void list.refetch()}>
                  重试读取
                </Button>
              }
            />
          )}
          {!scope && <div className={styles.empty}>暂无可导出的数据</div>}
          {scope && !filter && !datasets.length && (
            <div className={styles.empty}>请选择任务或数据集</div>
          )}
          {list.isFetching && !list.data && (filter || candidateDatasetIds.length > 0) && (
            <div
              className={styles.loading}
              role="status"
              aria-label="读取固定集合快照"
            >
              <Skeleton active title={false} paragraph={{ rows: 2 }} />
            </div>
          )}
          {list.data && !list.error && (
            <div className={styles.candidates}>
              {!filter && candidates.data && (candidates.data.pages[0]?.legacy_episode_count ?? 0) > 0 && (
                <Alert
                  type="info"
                  showIcon
                  title={`此集合另含 ${candidates.data.pages[0]?.legacy_episode_count} 条历史存储数据`}
                  description="标准包不包含这些历史存储数据。"
                />
              )}
              {items.length > 0 && (
                <div className={styles.candidateToolbar}>
                  <Space size={8} wrap>
                    {filter ? (
                      <>
                        <Checkbox checked={selections.length === uploadCandidates.data?.pages[0]?.total}
                          indeterminate={selections.length > 0 && selections.length !== uploadCandidates.data?.pages[0]?.total}
                          disabled={!canDownload || selectingAll || mutation.isPending}
                          onChange={event => event.target.checked ? void selectFiltered() : resetSelection()}>
                          {selectingAll ? "正在读取全部 Episode…" : "全选筛选结果"}
                        </Checkbox>
                        {(uploadCandidates.data?.pages[0]?.total ?? 0) > loadedDownloadable.length && loadedDownloadable.length > 0 && (
                          <Button type="link" size="small" disabled={!canDownload || selectingAll || mutation.isPending} onClick={selectLoaded}>
                            选中已加载（{loadedDownloadable.length}）
                          </Button>
                        )}
                      </>
                    ) : (
                      <Checkbox
                        checked={allLoadedSelected}
                        indeterminate={someLoadedSelected}
                        disabled={!canDownload || selectingAll || mutation.isPending || !loadedDownloadable.length}
                        onChange={event => event.target.checked ? selectLoaded() : resetSelection()}
                      >
                        全选当前列表
                      </Checkbox>
                    )}
                  </Space>
                  {selections.length > 0 && (
                    <Button type="link" size="small" onClick={resetSelection}>
                      清空已选
                    </Button>
                  )}
                </div>
              )}
              <div className={styles.candidateList}>
                {items.map((data) => {
                  const sourceFileName = sourceFileNames.get(data.data_version_id);
                  const meta = candidateMeta.get(data.data_version_id);
                  const readableSource =
                    readableSourceTitle(meta?.sourceDisplayName) ??
                    readableSourceTitle(sourceFileName);
                  const hasReadable = Boolean(meta?.taskName || readableSource);
                  const readableTitle = hasReadable
                    ? formatReadableDataTitle({
                        taskName: meta?.taskName,
                        sourceDisplayName: meta?.sourceDisplayName,
                        rawPath: sourceFileName,
                      })
                    : null;
                  const durationLabel = formatMediaDuration({
                    durationSec: meta?.durationSec ?? null,
                    frameCount: data.frame_count,
                  });
                  return (
                  <Checkbox
                    className={styles.candidate}
                    key={`candidate-${data.data_version_id}`}
                    disabled={!canDownloadData(data)}
                    checked={Boolean(selected[data.data_version_id])}
                    onChange={(e) => select(data, e.target.checked)}
                  >
                    <span className={styles.candidateContent}>
                      <span
                        className={styles.episodeName}
                        title={readableTitle ?? sourceFileName ?? data.identity.episode_id}
                      >
                        {readableTitle ?? (
                          <ResourceLabel
                            kind="episode"
                            id={data.identity.episode_id}
                            datasetId={data.identity.dataset_id}
                          />
                        )}
                      </span>
                      <span className={styles.episodeMeta}>
                        {showDatasetName && <>{datasetNames.get(data.identity.dataset_id)} · </>}
                        {filter && <>{batchLabels.get(data.data_version_id)} · </>}数据 v{data.version} ·{" "}
                        {durationLabel}
                      </span>
                    </span>
                  </Checkbox>
                  );
                })}
              </div>
              {items.length === 0 && (
                <Empty
                  image={Empty.PRESENTED_IMAGE_SIMPLE}
                  description={
                    filter ? "所选范围暂无符合条件的数据。" : annotated
                      ? "所选范围暂无标注完成的数据，请先完成标注审核。"
                      : "此数据集暂无独立标准包，可查看原始数据。"
                  }
                />
              )}
              {list.hasNextPage && (
                <Button
                  loading={list.isFetchingNextPage}
                  onClick={() => void list.fetchNextPage()}
                >
                  加载更多数据
                </Button>
              )}
            </div>
          )}
          {selectionError && (
            <Alert showIcon type="warning" title={selectionError} />
          )}
          {selections.length > 0 && (
            <details className={styles.selectionDetails} open={expandedSelection}
              onToggle={event => setExpandedSelection(event.currentTarget.open)}>
              <summary>查看已选数据（{selections.length}）</summary>
              {expandedSelection && <div className={styles.selectedList} aria-label="已选 Episode">
                {selections.map((data) => {
                  const sourceFileName = sourceFileNames.get(data.data_version_id);
                  return (
                  <span
                    className={styles.selectedItem}
                    key={`selected-${data.data_version_id}`}
                  >
                    <span title={sourceFileName ?? data.identity.episode_id}>
                      {sourceFileName ?? (
                        <ResourceLabel
                          kind="episode"
                          id={data.identity.episode_id}
                          datasetId={data.identity.dataset_id}
                        />
                      )}{" "}
                      {showDatasetName && <>· {datasetNames.get(data.identity.dataset_id)} </>}
                      · 数据 v{data.version}
                    </span>
                    <Button
                      type="text"
                      size="small"
                      aria-label={`移除 ${data.identity.episode_id}`}
                      icon={<X size={13} aria-hidden="true" />}
                      onClick={() => select(data, false)}
                    />
                  </span>
                  );
                })}
              </div>}
            </details>
          )}
          {scope && canReadAnnotations && selections.length > 0 && (
            <ExportLabelFilter filter={labelFilter} total={selections.length} useBatchAnnotations={useBatchAnnotations} />
          )}
          {scope && !annotated && !canReadAnnotations && selections.length > 0 && (
            <span className={styles.annotationHint}>按标签筛选需要标注读取权限。</span>
          )}
          {annotated && canReadAnnotations && selections.length > 1 && !labelFilter.active && (
            <Checkbox checked={individual} onChange={event => {
              setShowIndividual(event.target.checked);
              if (!event.target.checked) setAnnotations({});
            }}>逐条选择分段</Checkbox>
          )}
        </section>
        </div>
        <aside
          className={`${styles.section} ${styles.configCard}`}
          aria-labelledby="package-format-title"
        >
          <div className={styles.configHeader}>
            <h3 id="package-format-title">导出配置</h3>
            <div className={styles.configSelectionActions}>
              {selections.length > 0 && (
                <Button type="link" size="small" onClick={resetSelection}>
                  清空
                </Button>
              )}
              <span className={styles.selectedPill} aria-live="polite">
                已选 {selections.length} 条
              </span>
            </div>
          </div>
          <div className={styles.formatGroup}>
            <span className={styles.configSubLabel}>交付格式</span>
            <Radio.Group
              className={styles.formatOptions}
              aria-label="标准包交付格式"
              name="package-delivery-format"
              value={mode}
              onChange={(e) => {
                setMode(e.target.value);
                setSelectionError(null);
              }}
            >
              {deliveryFormats.map((format) => (
                <Radio.Button
                  key={format.value}
                  value={format.value}
                  aria-label={format.label}
                >
                  <span className={styles.formatOptionBody}>
                    <strong>{format.title}</strong>
                    <small>{format.description}</small>
                  </span>
                </Radio.Button>
              ))}
            </Radio.Group>
          </div>
          {(mode === "lerobot" || mode === "lerobot_rgbd") && (
            <div className={styles.formatGroup}>
              <Checkbox
                checked={mergeGripperIntoAction}
                aria-describedby="merge-gripper-hint"
                onChange={(e) => setMergeGripperIntoAction(e.target.checked)}
              >
                将左右夹爪并入 action（推荐，适配 ACT / π0.5）
              </Checkbox>
              <Checkbox
                checked={includeWaist}
                aria-describedby="merge-gripper-hint"
                onChange={(e) => setIncludeWaist(e.target.checked)}
              >
                包含腰部关节（全身任务，自动过滤腰部默认值尖峰）
              </Checkbox>
              <Space size={8} align="center" wrap>
                <Checkbox
                  checked={enableValSplit}
                  onChange={(e) => setEnableValSplit(e.target.checked)}
                >
                  按 SKU + Episode 自动留出验证集（val）
                </Checkbox>
                {enableValSplit ? (
                  <Select
                    aria-label="验证集留出比例"
                    size="small"
                    value={valSplitRatio}
                    style={{ width: 88 }}
                    onChange={(v) => setValSplitRatio(v)}
                    options={[
                      { value: 0.05, label: "5%" },
                      { value: 0.08, label: "8%" },
                      { value: 0.1, label: "10%" },
                    ]}
                  />
                ) : null}
              </Space>
              <Space size={8} align="center" wrap>
                <span style={{ fontSize: 12, color: "var(--hc-color-text-secondary, #6b7280)" }}>
                  tasks.parquet 指令语言
                </span>
                <Select
                  aria-label="tasks.parquet 指令语言"
                  size="small"
                  value={taskInstructionLang}
                  style={{ width: 150 }}
                  onChange={(v) => setTaskInstructionLang(v)}
                  options={[
                    { value: "en", label: "英文优先（默认）" },
                    { value: "zh", label: "中文优先" },
                  ]}
                />
              </Space>
              <span id="merge-gripper-hint" className={styles.annotationHint}>
                默认导出纯上肢 14 → 16 维（x1l 剔除 4 个腰部死轴并将 left_grip/right_grip 二值化并入 action）；勾选“包含腰部关节”导出 18 → 20 维。取消勾选夹爪合并则保留独立 action.hand.*。
              </span>
            </div>
          )}
          {incompatibleFormat && <Alert type="warning" title="按标签导出片段请选择 LeRobot、MCAP 或 HoloBrain。" />}
          {scope && annotated && !canReadAnnotations && (
            <Alert type="warning" title="带标注集合需要标注读取权限" />
          )}
          {annotated && canReadAnnotations && selections.length > 0 && (
            <p className={styles.annotationHint}>
              仅导出当前已通过审核的标注
            </p>
          )}
          {scope && individual &&
            canReadAnnotations &&
            selections.map((data) => (
              <div
                className={styles.annotationRow}
                key={`annotation-${data.data_version_id}`}
              >
                <CollectionAnnotationChooser
                  scope={scope}
                  data={data}
                  sourceFileName={sourceFileNames.get(data.data_version_id)}
                  onChange={(value) =>
                    setAnnotations((old) => ({
                      ...old,
                      [data.data_version_id]: value,
                    }))
                  }
                />
              </div>
            ))}
          {individual && missingAnnotations && (
            <span className={styles.annotationHint}>
              标注尚未就绪，请查看上方读取状态或分段提示。
            </span>
          )}
          <ExportPreflightCard
            scope={scope}
            selections={selections}
            mode={mode}
            mergeGripperIntoAction={mergeGripperIntoAction}
            includeWaist={includeWaist}
            valSplitRatio={enableValSplit ? valSplitRatio : null}
            taskInstructionLang={taskInstructionLang}
          />
          <p className={styles.submitHint}>{submitHint}</p>
          <ExportControls
            stacked
            selection={exportDestination}
            canPublish={canCreate}
            busy={creatingCount > 0}
            disabled={submitDisabled}
            onExport={destination => {
              if (!scope) return;
              mutation.reset();
              void startJob("create", destination);
              onExportStarted?.();
            }}
          />
        </aside>
        </div>
        {mutation.error && <Alert type="error" title="取消导出失败" description={mutation.error.message} />}
      </section>}
      <div className={styles.historyWrap} hidden={activeView === "compose"}>
      <Card
        className={styles.jobsCard}
        title="导出记录"
        size="small"
        extra={
          <Button
            size="small"
            icon={<RefreshCw size={14} aria-hidden="true" />}
            onClick={() => void jobs.refetch()}
            disabled={!scope}
            loading={jobs.isFetching}
          >
            刷新状态
          </Button>
        }
      >
        <div className={activeView === "history" ? `${styles.jobsList} ${styles.jobsListHistory}` : styles.jobsList}>
          {jobs.error && (
            <Alert
              type="error"
              title="导出任务读取失败"
              description={jobs.error.message}
            />
          )}
          {jobs.isLoading && (
            <Skeleton active title={false} paragraph={{ rows: 2 }} />
          )}
          {!jobs.error && (!scope || jobs.data) && !historyRows.length && (
            <div className={styles.jobsEmpty}>暂无导出记录</div>
          )}
          {scope && historyRows.map(row => {
            if ("receipt" in row) return (
              <div className={styles.jobRow} key={row.receipt.id}>
                <div className={styles.jobInfo}><ExportReceipt record={row.receipt} scope={scope} /></div>
              </div>
            );
            const { job } = row;
            return (
              <div className={styles.jobRow} key={job.job_id}>
                <div className={styles.jobInfo}>
                  <strong>
                    {formatName(job)} · {job.plan.members.length} 条数据
                  </strong>
                  <span className={styles.jobMeta}>
                    <span>{depthSummary(job)}</span>
                    {job.size_bytes !== null && (
                      <span> · {formatBytes(job.size_bytes)}</span>
                    )}
                  </span>
                  <time dateTime={job.created_at}>创建于 {new Date(job.created_at).toLocaleString("zh-CN")}</time>
                  <JobOssPaths
                    ossExports={job.oss_exports}
                    artifactOssUri={job.artifact_oss_uri}
                  />
                  {job.plan.format === "hc-collection-delivery-plan/1" &&
                  typeof job.plan.val_split_ratio === "number" &&
                  job.plan.val_split_ratio > 0 ? (
                    <div
                      data-testid="export-result-split-hint"
                      style={{
                        fontSize: 11,
                        lineHeight: 1.45,
                        color: "var(--hc-color-text-secondary, #6b7280)",
                      }}
                    >
                      LeRobot 0.7.2 训练时请按 <code>meta/info.json[&quot;splits&quot;][&quot;train&quot;]</code> 传入{" "}
                      <code>--dataset.episodes</code>，避免 <code>val</code> 集被一并训入。
                    </div>
                  ) : null}
                  <ExportContents scope={scope} items={job.plan.members.map(member => ({
                    ...episodeItem(member.data),
                    taskId: member.collection_record?.collection_task_id,
                    batches: [...new Set(member.collection_record?.uploads.flatMap(upload => upload.batch_numbers))],
                    annotationRevision: "annotation" in member ? member.annotation?.binding.revision : undefined,
                  }))} />
                  {(() => {
                    const serverOssUris = new Set((job.oss_exports ?? []).map((item) => item.oss_uri));
                    return (jobReceipts.get(job.job_id) ?? [])
                      .filter((record) => !record.uri || !serverOssUris.has(record.uri))
                      .map((record) => (
                        <ExportReceipt key={record.id} record={record} scope={scope} showContents={false} />
                      ));
                  })()}
                </div>
                <div
                  className={styles.jobStatus}
                  role="status"
                  data-status={job.status}
                >
                  {(() => {
                    const active = ["PENDING", "RUNNING"].includes(job.status);
                    const progress = active ? serverJobProgress(job) : null;
                    return (
                      <>
                        <span>{progress ? progress.detail : phases[job.phase]}</span>
                        {progress && progress.percent !== undefined && (
                          <Progress size="small" percent={progress.percent} />
                        )}
                      </>
                    );
                  })()}
                </div>
                <Space className={styles.jobActions} size={0}>
                  {job.status === "READY" && job.plan.members.every(member => canDownloadData(member.data)) && (
                    <>
                      <Button
                        type="link"
                        size="small"
                        loading={downloadingJobId === job.job_id}
                        onClick={() => void startJob("download", "zip", job)}
                      >
                        重新下载
                      </Button>
                      {canCreate && (
                        <Button
                          type="link"
                          size="small"
                          loading={persistingJobId === job.job_id}
                          onClick={() => void startJob("download", "oss", job)}
                        >
                          转存到 OSS
                        </Button>
                      )}
                    </>
                  )}
                  {["PENDING", "RUNNING"].includes(job.status) && (
                    <Button
                      type="link"
                      size="small"
                      disabled={!canCreate || mutation.isPending}
                      onClick={() => mutation.mutate({ kind: "cancel", job })}
                    >
                      取消导出
                    </Button>
                  )}
                  {["FAILED", "CANCELLED"].includes(job.status) && (
                    <Button
                      type="link"
                      size="small"
                      disabled={!canCreate || mutation.isPending}
                      onClick={() => void startJob("retry", exportDestination[0], job)}
                    >
                      重试导出
                    </Button>
                  )}
                </Space>
                {job.error_code && (
                  <Alert
                    className={styles.jobError}
                    type="error"
                    title={`导出失败：${job.error_code}`}
                  />
                )}
              </div>
            );
          })}
          {jobs.hasNextPage && (
            <Button
              loading={jobs.isFetchingNextPage}
              onClick={() => void jobs.fetchNextPage()}
            >
              加载更多导出任务
            </Button>
          )}
        </div>
      </Card>
      </div>
    </div>
  );
}
