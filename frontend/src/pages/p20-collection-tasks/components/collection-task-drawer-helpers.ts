import { isDomainError } from "../../../shared/api/domain-error";
import type { PageStateKind } from "../../../shared/ui/state/contracts";
import type {
  AssignableDataset,
  CollectionTask,
  CreateCollectionTask,
} from "../../../features/collection-tasks/api";
import type { SetTaskPlan } from "../../../features/capture-schemes/model/contracts";

export interface SkuQuotaFormRow {
  sku: string;
  targetEpisodes: number;
  notes?: string;
}

export interface TaskFormValues {
  name: string;
  datasetId: string;
  collectionDescription: string;
  dayNotes: { day: string; note: string }[];
  scenario: string;
  description: string;
  modelInstructionZh: string;
  modelInstructionEn: string;
  qcCriteria: string;
  parentTaskSpecId?: string | null;
  packageCount?: number | null;
  durationHours?: number | null;
  aRecoveryTargetPercent?: number | null;
  sceneFingerprint: string;
  skuQuotas: SkuQuotaFormRow[];
  qualityThresholdPercent?: number | null;
  enableGovernance?: boolean;
  acceptanceStage?: "PILOT_FULL" | "PRODUCTION_SAMPLING";
  samplingRatioPercent?: number | null;
  minSampleCount?: number | null;
  rollbackThresholdPercent?: number | null;
  pilotSlaDays?: number | null;
  productionSlaDays?: number | null;
  maxVenuesPerSupplierType?: number | null;
  variationBatchSize?: number | null;
  minBackgroundObjects?: number | null;
  disallowPseudoVariation?: boolean;
  disallowConnectedPhone?: boolean;
}


export const NEW_DATASET_VALUE = "__new_dataset__";

interface DatasetTreeNode {
  title: string;
  value: string;
  selectable?: boolean;
  children?: DatasetTreeNode[];
}

export function datasetTreeData(
  datasets: readonly AssignableDataset[],
  currentDatasetId?: string,
): DatasetTreeNode[] {
  const roots: DatasetTreeNode[] = [
    {
      title: "新建专属数据集（系统生成）",
      value: NEW_DATASET_VALUE,
    },
  ];
  const folders = new Map<string, DatasetTreeNode>();
  const sorted = [...datasets].sort((left, right) =>
    [...left.folderPath, left.name, left.datasetId]
      .join("/")
      .localeCompare(
        [...right.folderPath, right.name, right.datasetId].join("/"),
        "zh-CN",
      ),
  );

  for (const dataset of sorted) {
    let children = roots;
    const path: string[] = [];
    for (const segment of dataset.folderPath) {
      path.push(segment);
      const key = path.join("\u001f");
      let folder = folders.get(key);
      if (!folder) {
        folder = {
          title: segment,
          value: `__folder__:${key}`,
          selectable: false,
          children: [],
        };
        folders.set(key, folder);
        children.push(folder);
      }
      children = folder.children as DatasetTreeNode[];
    }
    children.push({
      title: `${dataset.name} · ${dataset.datasetId}`,
      value: dataset.datasetId,
    });
  }

  if (
    currentDatasetId &&
    !datasets.some((dataset) => dataset.datasetId === currentDatasetId)
  ) {
    roots.push({
      title: `当前关联 · ${currentDatasetId}`,
      value: currentDatasetId,
    });
  }
  return roots;
}

export function initialValues(task: CollectionTask | undefined): TaskFormValues {
  return {
    name: task?.name ?? "",
    datasetId: task?.dataset_id ?? NEW_DATASET_VALUE,
    collectionDescription: task?.collection_description ?? "",
    dayNotes: Object.entries(task?.upload_day_notes ?? {}).sort(([a], [b]) => a.localeCompare(b))
      .map(([day, note]) => ({ day, note })),
    scenario: task?.scenario ?? "",
    description: task?.description ?? "",
    modelInstructionZh: task?.model_instruction_zh ?? "",
    modelInstructionEn: task?.model_instruction_en ?? "",
    qcCriteria: task?.qc_criteria ?? "",
    parentTaskSpecId: task?.parent_task_spec_id ?? undefined,
    packageCount: task?.target?.package_count ?? undefined,
    durationHours:
      task?.target?.duration_seconds == null
        ? undefined
        : task.target.duration_seconds / 3_600,
    aRecoveryTargetPercent:
      task?.target?.a_recovery_target_ratio == null
        ? undefined
        : Number((task.target.a_recovery_target_ratio * 100).toFixed(2)),
    sceneFingerprint: task?.target?.scene_fingerprint ?? "",
    skuQuotas: (task?.target?.sku_quotas ?? []).map((item) => ({
      sku: item.sku,
      targetEpisodes: item.target_episodes,
      notes: item.notes ?? "",
    })),
    qualityThresholdPercent:
      task?.quality_threshold == null
        ? undefined
        : task.quality_threshold * 100,
    enableGovernance: Boolean(task?.governance),
    acceptanceStage: task?.governance?.acceptance?.stage ?? "PILOT_FULL",
    samplingRatioPercent:
      task?.governance?.acceptance?.sampling_ratio != null
        ? task.governance.acceptance.sampling_ratio * 100
        : 15,
    minSampleCount: task?.governance?.acceptance?.min_sample_count ?? 20,
    rollbackThresholdPercent:
      task?.governance?.acceptance?.rollback_pass_rate_threshold != null
        ? task.governance.acceptance.rollback_pass_rate_threshold * 100
        : 85,
    pilotSlaDays: task?.governance?.acceptance?.pilot_feedback_sla_days ?? 1,
    productionSlaDays: task?.governance?.acceptance?.production_feedback_sla_days ?? 3,
    maxVenuesPerSupplierType: task?.governance?.diversity?.max_venues_per_supplier_type ?? 8,
    variationBatchSize: task?.governance?.diversity?.variation_batch_size ?? 20,
    minBackgroundObjects: task?.governance?.diversity?.min_background_objects ?? 5,
    disallowPseudoVariation:
      task?.governance?.diversity?.disallow_tablecloth_pseudo_variation ?? true,
    disallowConnectedPhone:
      task?.governance?.diversity?.disallow_connected_phone_in_frame ?? true,
  };
}

export function commandFromValues(
  values: TaskFormValues,
  legacyType = "",
  hadGovernance = false,
): CreateCollectionTask {
  const packageCount = values.packageCount;
  const durationHours = values.durationHours;
  const aRecoveryPercent = values.aRecoveryTargetPercent;
  const sceneFingerprint = (values.sceneFingerprint ?? "").trim();
  const skuQuotas = (values.skuQuotas ?? [])
    .filter((row) => row?.sku?.trim() && typeof row.targetEpisodes === "number" && row.targetEpisodes > 0)
    .map((row) => ({
      sku: row.sku.trim(),
      target_episodes: Math.trunc(row.targetEpisodes),
      notes: (row.notes ?? "").trim(),
    }));
  const hasPackageTarget = typeof packageCount === "number";
  const hasDurationTarget = typeof durationHours === "number";
  const hasRecoveryTarget = typeof aRecoveryPercent === "number";
  const hasSceneFingerprint = sceneFingerprint.length > 0;
  const hasSkuQuotas = skuQuotas.length > 0;
  const governanceField = values.enableGovernance
    ? {
        governance: {
          diversity: {
            max_venues_per_supplier_type: values.maxVenuesPerSupplierType ?? 8,
            variation_batch_size: values.variationBatchSize ?? 20,
            min_background_objects: values.minBackgroundObjects ?? 5,
            disallow_tablecloth_pseudo_variation:
              values.disallowPseudoVariation ?? true,
            disallow_connected_phone_in_frame:
              values.disallowConnectedPhone ?? true,
          },
          acceptance: {
            stage: values.acceptanceStage ?? "PILOT_FULL",
            sampling_ratio: (values.samplingRatioPercent ?? 15) / 100,
            min_sample_count: values.minSampleCount ?? 20,
            rollback_pass_rate_threshold:
              (values.rollbackThresholdPercent ?? 85) / 100,
            pilot_feedback_sla_days: values.pilotSlaDays ?? 1,
            production_feedback_sla_days: values.productionSlaDays ?? 3,
          },
        },
      }
    : hadGovernance
      ? { governance: null }
      : {};
  return {
    name: values.name.trim(),
    ...(values.datasetId === NEW_DATASET_VALUE
      ? {}
      : { dataset_id: values.datasetId }),
    type: legacyType,
    collection_description: (values.collectionDescription ?? "").trim(),
    upload_day_notes: Object.fromEntries(
      (values.dayNotes ?? [])
        .filter((row) => Boolean(row?.day?.trim()) && Boolean(row?.note?.trim()))
        .map(({ day, note }) => [day.trim(), note.trim()]),
    ),
    scenario: values.scenario.trim(),
    description: (values.description ?? "").trim(),
    model_instruction_zh: (values.modelInstructionZh ?? "").trim(),
    model_instruction_en: (values.modelInstructionEn ?? "").trim(),
    qc_criteria: (values.qcCriteria ?? "").trim(),
    parent_task_spec_id: values.parentTaskSpecId?.trim() || null,
    target:
      hasPackageTarget ||
      hasDurationTarget ||
      hasRecoveryTarget ||
      hasSceneFingerprint ||
      hasSkuQuotas
        ? {
            ...(hasPackageTarget ? { package_count: packageCount } : {}),
            ...(hasDurationTarget
              ? { duration_seconds: durationHours * 3_600 }
              : {}),
            ...(hasRecoveryTarget
              ? { a_recovery_target_ratio: aRecoveryPercent / 100 }
              : {}),
            ...(hasSceneFingerprint ? { scene_fingerprint: sceneFingerprint } : {}),
            ...(hasSkuQuotas ? { sku_quotas: skuQuotas } : {}),
          }
        : null,
    quality_threshold:
      typeof values.qualityThresholdPercent === "number"
        ? values.qualityThresholdPercent / 100
        : null,
    ...governanceField,
  };
}

export function errorTitle(error: unknown): string {
  if (!isDomainError(error)) return "操作未完成";
  if (
    error.code === "VERSION_CONFLICT" ||
    error.code === "PRECONDITION_FAILED"
  ) {
    return "服务器事实已变化";
  }
  if (error.code === "RATE_LIMITED") return "请求频率受限";
  if (error.code === "VALIDATION_ERROR") return "请检查任务字段";
  if (error.problemCode === "COLLECTION_TASK_DATASET_NOT_ASSIGNABLE") {
    return "关联数据集不可用";
  }
  if (error.problemCode === "COLLECTION_TASK_DATASET_REASSIGNMENT_BLOCKED") {
    return "不能更改关联数据集";
  }
  if (error.problemCode === "COLLECTION_TASK_SCENE_FINGERPRINT_MISMATCH") {
    return "标定指纹与目标数据集不一致";
  }
  if (error.code === "FORBIDDEN" || error.code === "UNAUTHENTICATED") {
    return "当前授权不允许此操作";
  }
  return "操作未完成";
}

export function drawerErrorState(error: unknown): PageStateKind {
  if (!isDomainError(error)) return "error";
  if (error.code === "FORBIDDEN" || error.code === "UNAUTHENTICATED") {
    return "forbidden";
  }
  if (error.code === "NOT_FOUND") return "not-found";
  if (error.code === "RATE_LIMITED") return "rate-limited";
  if (error.code === "NETWORK_ERROR") return "offline";
  if (error.code === "CONTRACT_MISMATCH") return "contract-mismatch";
  if (
    error.code === "VERSION_CONFLICT" ||
    error.code === "PRECONDITION_FAILED"
  ) {
    return "conflict";
  }
  return "error";
}

export const fieldNames: Readonly<Record<string, keyof TaskFormValues>> = {
  name: "name",
  dataset_id: "datasetId",
  collection_description: "collectionDescription",
  upload_day_notes: "dayNotes",
  scenario: "scenario",
  description: "description",
  model_instruction_zh: "modelInstructionZh",
  model_instruction_en: "modelInstructionEn",
  qc_criteria: "qcCriteria",
  parent_task_spec_id: "parentTaskSpecId",
  package_count: "packageCount",
  duration_seconds: "durationHours",
  a_recovery_target_ratio: "aRecoveryTargetPercent",
  scene_fingerprint: "sceneFingerprint",
  sku_quotas: "skuQuotas",
  quality_threshold: "qualityThresholdPercent",
};
