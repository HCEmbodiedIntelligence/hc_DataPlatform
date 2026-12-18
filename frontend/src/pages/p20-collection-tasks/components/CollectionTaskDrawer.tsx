import {
  Alert,
  Button,
  Form,
  Input,
  InputNumber,
  Checkbox,
  Collapse,
  Modal,
  Select,
  Skeleton,
  Space,
  TreeSelect,
  Typography,
} from "antd";
import type { InputRef } from "antd";
import { RefreshCw, X } from "lucide-react";
import {
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
} from "react";
import { isDomainError } from "../../../shared/api/domain-error";
import { PageState } from "../../../shared/ui/state/PageState";
import type { PageStateKind } from "../../../shared/ui/state/contracts";
import type {
  AssignableDataset,
  CollectionTask,
  CreateCollectionTask,
} from "../../../features/collection-tasks/api";
import styles from "../styles.module.css";
import type { CollectionTaskScope } from "../../../features/collection-tasks/api";
import type { SetTaskPlan } from "../../../features/capture-schemes/model/contracts";
import {
  TaskPlanSelector,
  type TaskPlanSelection,
} from "../../../features/capture-schemes/components/TaskPlanSelector";
import {
  clearDraft,
  draftKey,
  readDraft,
  saveDraft,
} from "../../../features/capture-schemes/model/navigation";
import { captureError } from "../../../features/capture-schemes/model/presentation";
import { TaskPlanManager, type TaskPlanForm } from "../../../features/capture-schemes/components/TaskPlanManager";

interface TaskFormValues {
  name: string;
  datasetId: string;
  collectionDescription: string;
  dayNotes: { day: string; note: string }[];
  scenario: string;
  description: string;
  packageCount?: number | null;
  durationHours?: number | null;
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

export interface CollectionTaskDrawerProps {
  readonly mode: "create" | "edit";
  readonly projectId: string;
  readonly scope?: CollectionTaskScope;
  readonly initialTask?: CollectionTask;
  readonly loading?: boolean;
  readonly pending?: boolean;
  readonly error?: unknown;
  readonly datasets?: readonly AssignableDataset[];
  readonly datasetsLoading?: boolean;
  readonly datasetError?: unknown;
  readonly onClose: () => void;
  readonly onReload?: () => void;
  readonly onReloadDatasets?: () => void;
  readonly onFormChanged?: () => void;
  readonly onSubmit: (command: CreateCollectionTask) => Promise<void>;
}

const NEW_DATASET_VALUE = "__new_dataset__";

interface DatasetTreeNode {
  title: string;
  value: string;
  selectable?: boolean;
  children?: DatasetTreeNode[];
}

function datasetTreeData(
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

function initialValues(task: CollectionTask | undefined): TaskFormValues {
  return {
    name: task?.name ?? "",
    datasetId: task?.dataset_id ?? NEW_DATASET_VALUE,
    collectionDescription: task?.collection_description ?? "",
    dayNotes: Object.entries(task?.upload_day_notes ?? {}).sort(([a], [b]) => a.localeCompare(b))
      .map(([day, note]) => ({ day, note })),
    scenario: task?.scenario ?? "",
    description: task?.description ?? "",
    packageCount: task?.target?.package_count ?? undefined,
    durationHours:
      task?.target?.duration_seconds == null
        ? undefined
        : task.target.duration_seconds / 3_600,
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

function commandFromValues(
  values: TaskFormValues,
  legacyType = "",
  hadGovernance = false,
): CreateCollectionTask {
  const packageCount = values.packageCount;
  const durationHours = values.durationHours;
  const hasPackageTarget = typeof packageCount === "number";
  const hasDurationTarget = typeof durationHours === "number";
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
    upload_day_notes: Object.fromEntries((values.dayNotes ?? []).map(({ day, note }) => [day, note.trim()])),
    scenario: values.scenario.trim(),
    description: values.description.trim(),
    target:
      hasPackageTarget || hasDurationTarget
        ? {
            ...(hasPackageTarget ? { package_count: packageCount } : {}),
            ...(hasDurationTarget
              ? { duration_seconds: durationHours * 3_600 }
              : {}),
          }
        : null,
    quality_threshold:
      typeof values.qualityThresholdPercent === "number"
        ? values.qualityThresholdPercent / 100
        : null,
    ...governanceField,
  };
}

function errorTitle(error: unknown): string {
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
  if (error.code === "FORBIDDEN" || error.code === "UNAUTHENTICATED") {
    return "当前授权不允许此操作";
  }
  return "操作未完成";
}

function drawerErrorState(error: unknown): PageStateKind {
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

const fieldNames: Readonly<Record<string, keyof TaskFormValues>> = {
  name: "name",
  dataset_id: "datasetId",
  collection_description: "collectionDescription",
  upload_day_notes: "dayNotes",
  scenario: "scenario",
  description: "description",
  package_count: "packageCount",
  duration_seconds: "durationHours",
  quality_threshold: "qualityThresholdPercent",
};

export function CollectionTaskDrawer({
  error,
  datasetError,
  datasets = [],
  datasetsLoading = false,
  initialTask,
  loading = false,
  mode,
  onClose,
  onFormChanged,
  onReload,
  onReloadDatasets,
  onSubmit,
  pending: parentPending = false,
  projectId,
  scope,
}: Readonly<CollectionTaskDrawerProps>) {
  const [form] = Form.useForm<TaskFormValues>();
  const storageKey = scope ? draftKey("task-create", scope) : "";
  const restored =
    mode === "create"
      ? readDraft<{ values: TaskFormValues; selection: TaskPlanSelection }>(
          storageKey,
        )
      : null;
  const [selection, setSelection] = useState<TaskPlanSelection>(
    restored?.selection ?? { versionKey: "" },
  );
  const [capturePlan, setCapturePlan] = useState<SetTaskPlan | null>(null);
  const [planError, setPlanError] = useState("");
  const [dirty, setDirty] = useState(false);
  const [discardOpen, setDiscardOpen] = useState(false);
  const headingId = useId();
  const firstInputRef = useRef<InputRef>(null);
  const submitLock = useRef(false);
  const planForm = useRef<TaskPlanForm>(null);
  const [savingForm, setSavingForm] = useState(false);
  const pending = parentPending || savingForm;
  const datasetOptions = useMemo(
    () => datasetTreeData(datasets, initialTask?.dataset_id),
    [datasets, initialTask?.dataset_id],
  );

  useEffect(() => {
    form.resetFields();
    form.setFieldsValue(
      mode === "create"
        ? (readDraft<{ values: TaskFormValues }>(storageKey)?.values ??
            initialValues(initialTask))
        : initialValues(initialTask),
    );
    setDirty(false);
    submitLock.current = false;
  }, [
    form,
    initialTask?.collection_task_id,
    initialTask?.dataset_id,
    initialTask?.description,
    initialTask?.name,
    initialTask?.quality_threshold,
    initialTask?.governance,
    initialTask?.scenario,
    initialTask?.target?.duration_seconds,
    initialTask?.target?.package_count,
    initialTask?.task_code,
    initialTask?.collection_description,
    initialTask?.upload_day_notes,
    mode,
    storageKey,
  ]);

  useEffect(() => {
    if (!error || !isDomainError(error) || error.fieldErrors.length === 0) {
      return;
    }
    const failures = error.fieldErrors.flatMap((fieldError) => {
      const segment = fieldError.path.split("/").filter(Boolean).at(-1);
      const name = segment ? fieldNames[segment] : undefined;
      return name ? [{ name, errors: [fieldError.message] }] : [];
    });
    if (failures.length > 0) form.setFields(failures);
  }, [error, form]);

  const requestClose = useCallback(() => {
    if (pending) return;
    if (dirty) setDiscardOpen(true);
    else onClose();
  }, [dirty, onClose, pending]);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || discardOpen || pending) return;
      event.preventDefault();
      requestClose();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [discardOpen, pending, requestClose]);

  useEffect(() => {
    if (loading) return undefined;
    const timer = window.setTimeout(() => firstInputRef.current?.focus?.(), 0);
    return () => window.clearTimeout(timer);
  }, [loading]);

  const submit = async (values: TaskFormValues) => {
    if (submitLock.current || pending) return;
    submitLock.current = true;
    setSavingForm(true);
    setPlanError("");
    let savedPlan = false;
    try {
      if (mode === "create" && scope && !capturePlan) {
        setPlanError("请选择已发布的采集方案。");
        return;
      }
      if (mode === "edit" && planForm.current) {
        const result = await planForm.current.commit();
        if (result === "unavailable") {
          setPlanError("请选择可用的采集方案版本后再保存。");
          return;
        }
        savedPlan = result === "saved";
        if (savedPlan && JSON.stringify(commandFromValues(values, initialTask?.type, Boolean(initialTask?.governance))) === JSON.stringify(commandFromValues(initialValues(initialTask), initialTask?.type, Boolean(initialTask?.governance)))) {
          setDirty(false);
          onClose();
          return;
        }
      }
      await onSubmit({
        ...commandFromValues(values, initialTask?.type, Boolean(initialTask?.governance)),
        ...(mode === "create" && capturePlan
          ? { capture_plan: capturePlan }
          : {}),
      });
      if (mode === "create") clearDraft(storageKey);
      setDirty(false);
    } catch {
      if (savedPlan) setPlanError("采集方案版本已保存，其他任务修改未保存。");
    } finally {
      setSavingForm(false);
      submitLock.current = false;
    }
  };

  const conflict =
    isDomainError(error) &&
    (error.code === "VERSION_CONFLICT" || error.code === "PRECONDITION_FAILED");

  return (
    <div
      aria-labelledby={headingId}
      aria-modal="false"
      className={styles.editorDrawer}
      data-testid="collection-task-drawer"
      role="dialog"
    >
      <header className={styles.drawerHeader}>
        <div>
          <Typography.Title id={headingId} level={2}>
            {mode === "create" ? "新建采集任务" : "编辑采集任务"}
          </Typography.Title>
        </div>
        <Button
          aria-label="关闭任务抽屉"
          disabled={pending}
          icon={<X aria-hidden="true" size={18} />}
          type="text"
          onClick={requestClose}
        />
      </header>

      <div className={styles.drawerBody}>
        {loading ? (
          <>
            <Form form={form} hidden name="collection-task-editor-loading" />
            <Skeleton
              active
              aria-label="任务表单加载中"
              paragraph={{ rows: 9 }}
            />
          </>
        ) : mode === "edit" && !initialTask ? (
          <>
            <Form
              form={form}
              hidden
              name="collection-task-editor-unavailable"
            />
            <PageState
              action={<Button onClick={requestClose}>关闭抽屉</Button>}
              description={
                isDomainError(error)
                  ? error.message
                  : "任务详情未能加载，请重试后再编辑。"
              }
              label="任务详情"
              onRetry={onReload}
              requestId={isDomainError(error) ? error.requestId : null}
              state={drawerErrorState(error)}
            />
          </>
        ) : (
          <Form<TaskFormValues>
            form={form}
            initialValues={initialValues(initialTask)}
            layout="vertical"
            name="collection-task-editor"
            requiredMark
            onFinish={(values) => void submit(values)}
            onFinishFailed={({ errorFields }) => {
              const first = errorFields[0]?.name[0];
              if (first !== undefined)
                form.scrollToField(first, { focus: true });
            }}
            onValuesChange={() => {
              setDirty(true);
              onFormChanged?.();
              if (mode === "create")
                saveDraft(storageKey, {
                  values: form.getFieldsValue(),
                  selection,
                });
            }}
          >
            <Form.Item label="项目" required>
              <Input
                aria-label="项目"
                autoComplete="off"
                name="project"
                readOnly
                value={projectId}
              />
              <span className={styles.fieldHint}>
                跟随顶部当前项目，不能跨项目创建。
              </span>
            </Form.Item>

            <Form.Item
              label="任务名称"
              name="name"
              rules={[
                {
                  required: true,
                  whitespace: true,
                  message: "请输入任务名称。",
                },
                { max: 200, message: "任务名称不能超过 200 个字符。" },
              ]}
            >
              <Input
                ref={firstInputRef}
                autoComplete="off"
                maxLength={200}
                name="name"
                placeholder="例如：透明件抓取采集…"
                showCount
              />
            </Form.Item>

            <Form.Item label="任务编号（自动生成）">
              <Input
                aria-label="任务编号（自动生成）"
                autoComplete="off"
                className={styles.codeInput}
                name="task_code"
                readOnly
                value={initialTask?.task_code ?? "保存后由系统生成"}
              />
            </Form.Item>

            {datasetError ? (
              <Alert
                action={
                  onReloadDatasets ? (
                    <Button size="small" onClick={onReloadDatasets}>
                      重试
                    </Button>
                  ) : undefined
                }
                showIcon
                title="数据集列表加载失败，仍可选择新建专属数据集。"
                type="warning"
              />
            ) : null}
            <Form.Item
              label="关联数据集"
              name="datasetId"
              rules={[{ required: true, message: "请选择关联数据集。" }]}
            >
              <TreeSelect
                aria-label="关联数据集"
                disabled={pending}
                loading={datasetsLoading}
                placeholder="选择已有数据集或新建专属数据集"
                showSearch
                treeData={datasetOptions}
                treeLine
                treeNodeFilterProp="title"
              />
            </Form.Item>
            <div className={styles.fieldHint}>
              目录节点用于分组；任务属于所选数据集的一部分。同一数据集可接收多个任务的数据。
              {mode === "edit" ? " 任务收到首个数据包后不能改关联。" : ""}
            </div>

            {mode === "create" && scope && (
              <>
                <TaskPlanSelector
                  showVersions
                  organizationId={scope.organizationId}
                  value={selection}
                  disabled={pending}
                  onSelectionChange={(value) => {
                    setSelection(value);
                    setCapturePlan(null);
                    setPlanError("");
                    setDirty(true);
                    onFormChanged?.();
                    saveDraft(storageKey, {
                      values: form.getFieldsValue(),
                      selection: value,
                    });
                  }}
                  onChange={setCapturePlan}
                />
                {planError && <Alert type="warning" title={planError} />}
              </>
            )}
            {mode === "edit" && scope && initialTask && (
              <TaskPlanManager
                key={`${scope.organizationId}/${scope.projectId}/${scope.regionCode}/${initialTask.collection_task_id}`}
                scope={scope}
                formRef={planForm}
                disabled={pending}
                onEdited={() => { setDirty(true); setPlanError(""); onFormChanged?.(); }}
                taskId={initialTask.collection_task_id}
                active={initialTask.status === "ACTIVE"}
              />
            )}
            {mode === "edit" && planError && <Alert type="warning" title={planError} />}
            <Form.Item
              label="采集描述（选填）"
              name="collectionDescription"
            >
              <Input.TextArea rows={2} maxLength={2000} showCount
                placeholder="记录这批数据采了什么、覆盖了哪些情况" />
            </Form.Item>
            <Form.List name="dayNotes" rules={[{
              validator: async (_, rows: TaskFormValues["dayNotes"] = []) => {
                const days = rows.map(row => row?.day).filter(Boolean);
                if (new Set(days).size !== days.length) throw new Error("同一天的说明请写在一条记录里。");
              },
            }]}>
              {(fields, { add, remove }, { errors }) => (
                <>
                  {fields.map(field => (
                    <div key={field.key}>
                      <Form.Item name={[field.name, "day"]} label="上传日期"
                        rules={[{ required: true, message: "请选择上传日期。" }]}>
                        <Input type="date" />
                      </Form.Item>
                      <Form.Item name={[field.name, "note"]} label="当日采集记录"
                        rules={[{ required: true, whitespace: true, message: "请填写当日采集记录。" }]}>
                        <Input.TextArea rows={2} maxLength={2000} placeholder="记录采集内容、测试发现或补采原因" />
                      </Form.Item>
                      <Button onClick={() => remove(field.name)}>移除这条记录</Button>
                    </div>
                  ))}
                  <Button onClick={() => add({ day: "", note: "" })}>添加按日采集记录</Button>
                  <Form.ErrorList errors={errors} />
                </>
              )}
            </Form.List>

            <Form.Item
              label="采集场景"
              name="scenario"
              rules={[
                {
                  required: true,
                  whitespace: true,
                  message: "请输入采集场景。",
                },
                { max: 200, message: "采集场景不能超过 200 个字符。" },
              ]}
            >
              <Input.TextArea
                autoComplete="off"
                maxLength={200}
                name="scenario"
                placeholder="描述环境、工位或物料条件…"
                rows={2}
                showCount
              />
            </Form.Item>

            <Form.Item
              label="任务描述"
              name="description"
              extra="新切片会将完整描述作为默认 Tag，覆盖整个 Episode；留空时使用任务名称。可在切片或标注时增删修改。"
              rules={[
                { max: 10_000, message: "任务描述不能超过 10,000 个字符。" },
              ]}
            >
              <Input.TextArea
                aria-label="任务描述"
                autoComplete="off"
                maxLength={10_000}
                name="description"
                placeholder="例如：抓起桌面上的水瓶，放入指定区域，机械臂回到初始位置。"
                rows={3}
                showCount
              />
            </Form.Item>

            <fieldset className={styles.targetFieldset}>
              <legend>采集目标（可选）</legend>
              <div className={styles.targetGrid}>
                <Form.Item
                  label="数据包数量"
                  name="packageCount"
                  rules={[
                    {
                      validator: async (_, value: unknown) => {
                        if (value == null || value === "") return;
                        if (typeof value === "number" && value > 0) return;
                        throw new Error("目标数据包数量必须大于 0。");
                      },
                    },
                  ]}
                >
                  <InputNumber
                    aria-label="目标数据包数量"
                    inputMode="numeric"
                    min={1}
                    name="package_count"
                    placeholder="未设置…"
                    precision={0}
                  />
                </Form.Item>
                <Form.Item
                  label="入库时长目标（小时）"
                  name="durationHours"
                  rules={[
                    {
                      validator: async (_, value: unknown) => {
                        if (value == null || value === "") return;
                        if (typeof value === "number" && value > 0) return;
                        throw new Error("入库时长目标必须大于 0。");
                      },
                    },
                  ]}
                >
                  <InputNumber
                    aria-label="入库时长目标（小时）"
                    inputMode="decimal"
                    min={0.01}
                    name="duration_hours"
                    placeholder="未设置…"
                    precision={2}
                  />
                </Form.Item>
              </div>
              <span className={styles.fieldHint}>
                探索性任务可不设目标；已设置的目标必须大于
                0。目标达成只反映进度事实，不会自动关闭任务。
              </span>
            </fieldset>

            <Form.Item
              extra="可留空；填写 0–100，页面按百分比换算为 0–1 比率。"
              label="质量通过阈值（%）"
              name="qualityThresholdPercent"
              rules={[
                {
                  validator: async (_, value: unknown) => {
                    if (value == null || value === "") return;
                    if (
                      typeof value === "number" &&
                      value >= 0 &&
                      value <= 100
                    ) {
                      return;
                    }
                    throw new Error("质量通过阈值必须在 0–100 之间。");
                  },
                },
              ]}
            >
              <InputNumber
                aria-label="质量通过阈值（%）"
                inputMode="decimal"
                max={100}
                min={0}
                name="quality_threshold_percent"
                placeholder="未设置…"
                precision={2}
                suffix="%"
              />
            </Form.Item>

            <Collapse
              size="small"
              style={{ marginBottom: 16 }}
              items={[
                {
                  key: "governance",
                  label: "采集防抖与分级抽检（选填）",
                  children: (
                    <div>
                      <Form.Item name="enableGovernance" valuePropName="checked">
                        <Checkbox>启用场景多样性检查与分级抽检配置</Checkbox>
                      </Form.Item>
                      <Form.Item noStyle shouldUpdate={(prev, next) => prev.enableGovernance !== next.enableGovernance}>
                        {({ getFieldValue }) =>
                          getFieldValue("enableGovernance") ? (
                            <Space direction="vertical" size={8} style={{ width: "100%" }}>
                              <Form.Item label="当前验收阶段" name="acceptanceStage">
                                <Select
                                  options={[
                                    { label: "试采全检（100% 人工全检 · T+1 反馈）", value: "PILOT_FULL" },
                                    { label: "正式抽检（机检时长 × 抽检通过率结算）", value: "PRODUCTION_SAMPLING" },
                                  ]}
                                />
                              </Form.Item>
                              <Space wrap size={12}>
                                <Form.Item label="抽检比例（%）" name="samplingRatioPercent">
                                  <InputNumber min={1} max={100} precision={1} suffix="%" />
                                </Form.Item>
                                <Form.Item label="最小抽检样本数" name="minSampleCount">
                                  <InputNumber min={1} max={10000} precision={0} suffix="条" />
                                </Form.Item>
                                <Form.Item label="回退全检合格率阈值（%）" name="rollbackThresholdPercent">
                                  <InputNumber min={0} max={100} precision={1} suffix="%" />
                                </Form.Item>
                              </Space>
                              <Space wrap size={12}>
                                <Form.Item label="试采反馈周期（天）" name="pilotSlaDays">
                                  <InputNumber min={1} max={90} precision={0} suffix="天" />
                                </Form.Item>
                                <Form.Item label="正式反馈周期（天）" name="productionSlaDays">
                                  <InputNumber min={1} max={90} precision={0} suffix="天" />
                                </Form.Item>
                                <Form.Item label="同类场地数量上限" name="maxVenuesPerSupplierType">
                                  <InputNumber min={1} max={1000} precision={0} suffix="个" />
                                </Form.Item>
                                <Form.Item label="场景变动步长" name="variationBatchSize">
                                  <InputNumber min={1} max={1000} precision={0} suffix="条" />
                                </Form.Item>
                              </Space>
                              <Form.Item name="disallowPseudoVariation" valuePropName="checked">
                                <Checkbox>禁止仅换桌布/背景板/固定道具桌摆拍</Checkbox>
                              </Form.Item>
                              <Form.Item name="disallowConnectedPhone" valuePropName="checked">
                                <Checkbox>禁止外接设备手机入镜</Checkbox>
                              </Form.Item>
                            </Space>
                          ) : null
                        }
                      </Form.Item>
                    </div>
                  ),
                },
              ]}
            />

            {error ? (
              <Alert
                className={styles.formError}
                role="alert"
                showIcon
                title={errorTitle(error)}
                description={
                  <Space orientation="vertical" size={4}>
                    <span>{captureError(error)}</span>
                    {isDomainError(error) && error.fieldErrors.length > 0 ? (
                      <ul className={styles.fieldErrorList}>
                        {error.fieldErrors.map((fieldError) => (
                          <li key={`${fieldError.path}:${fieldError.code}`}>
                            {fieldError.message}
                          </li>
                        ))}
                      </ul>
                    ) : null}
                    {isDomainError(error) && error.requestId ? (
                      <Typography.Text code translate="no">
                        请求 ID：{error.requestId}
                      </Typography.Text>
                    ) : null}
                    {isDomainError(error) && error.problemCode ? (
                      <Typography.Text code translate="no">
                        问题代码：{error.problemCode}
                      </Typography.Text>
                    ) : null}
                    {isDomainError(error) ? (
                      <span>
                        {error.retryable
                          ? "服务端允许重试。"
                          : "请先核对字段、作用域或资源版本。"}
                      </span>
                    ) : null}
                    {conflict && onReload ? (
                      <Button
                        icon={<RefreshCw aria-hidden="true" size={15} />}
                        size="small"
                        onClick={onReload}
                      >
                        重新加载最新任务
                      </Button>
                    ) : null}
                  </Space>
                }
                type="error"
              />
            ) : null}

            <footer className={styles.drawerFooter}>
              <Button disabled={pending} onClick={requestClose}>
                取消
              </Button>
              <Button htmlType="submit" loading={pending} type="primary">
                {pending
                  ? mode === "create"
                    ? "正在创建…"
                    : "正在保存…"
                  : mode === "create"
                    ? "创建任务"
                    : "保存修改"}
              </Button>
            </footer>
          </Form>
        )}
      </div>

      <Modal
        cancelText="返回编辑"
        okButtonProps={{ danger: true }}
        okText="放弃更改"
        open={discardOpen}
        title="放弃未保存的更改？"
        onCancel={() => setDiscardOpen(false)}
        onOk={() => {
          setDiscardOpen(false);
          setDirty(false);
          if (mode === "create") clearDraft(storageKey);
          onClose();
        }}
      >
        <p>当前表单内容尚未保存，关闭后需要重新填写。</p>
      </Modal>
    </div>
  );
}
