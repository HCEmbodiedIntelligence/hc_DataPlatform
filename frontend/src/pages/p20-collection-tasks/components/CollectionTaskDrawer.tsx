import {
  Alert,
  AutoComplete,
  Button,
  Form,
  Input,
  InputNumber,
  Modal,
  Select,
  Skeleton,
  TreeSelect,
  Typography,
} from "antd";
import type { InputRef } from "antd";
import { X } from "lucide-react";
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
import type {
  AssignableDataset,
  CollectionTask,
  CollectionTaskScope,
  CreateCollectionTask,
} from "../../../features/collection-tasks/api";
import styles from "../styles.module.css";
import type { SetTaskPlan } from "../../../features/capture-schemes/model/contracts";
import {
  TaskPlanSelector,
  type TaskPlanSelection,
} from "../../../features/capture-schemes/components/associations/TaskPlanSelector";
import {
  clearDraft,
  draftKey,
  readDraft,
  saveDraft,
} from "../../../features/capture-schemes/model/navigation";
import { TaskPlanManager, type TaskPlanForm } from "../../../features/capture-schemes/components/associations/TaskPlanManager";
import {
  NEW_DATASET_VALUE,
  commandFromValues,
  datasetTreeData,
  drawerErrorState,
  fieldNames,
  initialValues,
  type TaskFormValues,
} from "./collection-task-drawer-helpers";

const STANDARD_QC_CRITERIA_TEMPLATE = [
  "1. 起始姿态：双臂处于视野外或标准待机位，目标物完整可见且未被遮挡。",
  "2. 成功判据：目标物按要求完成操作并稳定放置于指定区域，结束时手部已撤离。",
  "3. A-Recovery 恢复定义：中途出现抓偏、打滑或掉落，但人工接管重新抓起并最终成功完成任务（重点保留）。",
  "4. Reject 禁止项：未完成任务、半途开录、严重遮挡/失焦、无关人员或手机入镜。",
].join("\n");
import {
  CollectionTaskDrawerErrorAlert,
  CollectionTaskGovernanceSection,
} from "./CollectionTaskDrawerExtras";

const ADVANCED_SECTION_FIELDS = new Set<string>([
  "parentTaskSpecId",
  "skuQuotas",
  "collectionDescription",
  "dayNotes",
  "description",
  "enableGovernance",
  "acceptanceStage",
  "samplingRatioPercent",
  "minSampleCount",
  "rollbackThresholdPercent",
  "pilotSlaDays",
  "productionSlaDays",
  "maxVenuesPerSupplierType",
  "variationBatchSize",
  "minBackgroundObjects",
  "disallowPseudoVariation",
  "disallowConnectedPhone",
]);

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
  readonly availableTasks?: readonly CollectionTask[];
  readonly onClose: () => void;
  readonly onReload?: () => void;
  readonly onReloadDatasets?: () => void;
  readonly onFormChanged?: () => void;
  readonly onSubmit: (command: CreateCollectionTask) => Promise<void>;
}


export function CollectionTaskDrawer({
  availableTasks = [],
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
  const advancedDetailsRef = useRef<HTMLDetailsElement>(null);
  const [savingForm, setSavingForm] = useState(false);
  const pending = parentPending || savingForm;
  const datasetOptions = useMemo(
    () => datasetTreeData(datasets, initialTask?.dataset_id),
    [datasets, initialTask?.dataset_id],
  );
  const existingFingerprints = useMemo(() => {
    const unique = new Set<string>();
    for (const t of availableTasks) {
      const fp = t.target?.scene_fingerprint?.trim();
      if (fp) unique.add(fp);
    }
    return Array.from(unique).sort((a, b) => a.localeCompare(b));
  }, [availableTasks]);
  const watchedDatasetId = Form.useWatch("datasetId", form);
  const watchedSceneFingerprint = Form.useWatch("sceneFingerprint", form);
  const conflictingFingerprints = useMemo(() => {
    const fp = (watchedSceneFingerprint ?? "").trim();
    if (!fp || !watchedDatasetId || watchedDatasetId === NEW_DATASET_VALUE) {
      return [];
    }
    const conflicts = new Set<string>();
    for (const t of availableTasks) {
      if (t.collection_task_id === initialTask?.collection_task_id) continue;
      if (t.status === "CANCELLED") continue;
      if (t.dataset_id !== watchedDatasetId) continue;
      const otherFp = t.target?.scene_fingerprint?.trim();
      if (otherFp && otherFp !== fp) conflicts.add(otherFp);
    }
    return Array.from(conflicts).sort((a, b) => a.localeCompare(b));
  }, [availableTasks, initialTask?.collection_task_id, watchedDatasetId, watchedSceneFingerprint]);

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
    initialTask?.model_instruction_zh,
    initialTask?.model_instruction_en,
    initialTask?.qc_criteria,
    initialTask?.parent_task_spec_id,
    initialTask?.name,
    initialTask?.quality_threshold,
    initialTask?.governance,
    initialTask?.scenario,
    initialTask?.target?.duration_seconds,
    initialTask?.target?.package_count,
    initialTask?.target?.a_recovery_target_ratio,
    initialTask?.target?.scene_fingerprint,
    initialTask?.target?.sku_quotas,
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
              if (
                errorFields.some((field) =>
                  ADVANCED_SECTION_FIELDS.has(String(field.name[0])),
                ) &&
                advancedDetailsRef.current
              ) {
                advancedDetailsRef.current.open = true;
              }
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
              label="场景 / 标定指纹 (scene_fingerprint)"
              name="sceneFingerprint"
              extra="用于防止不同标定/桌面条件混库；可下拉复用项目内已有指纹。"
              rules={[{ max: 256, message: "指纹长度不能超过 256 个字符。" }]}
            >
              <AutoComplete
                allowClear
                options={existingFingerprints.map((fp) => ({ value: fp, label: fp }))}
                filterOption={(input, option) =>
                  (option?.value ?? "").toLowerCase().includes(input.trim().toLowerCase())
                }
              >
                <Input
                  aria-label="场景或标定指纹"
                  maxLength={256}
                  placeholder="例如：x1l-siteA-calib-202612（可选择复用已有指纹）"
                />
              </AutoComplete>
            </Form.Item>
            {conflictingFingerprints.length > 0 ? (
              <Alert
                data-testid="scene-fingerprint-conflict-alert"
                showIcon
                style={{ marginBottom: 16 }}
                type="warning"
                title="标定指纹与所选数据集冲突"
                description={`所选数据集已绑定指纹「${conflictingFingerprints.join("、")}」，与当前填写不一致。换标定或调整桌面后请新建专属数据集。`}
              />
            ) : null}

            <fieldset className={styles.targetFieldset}>
              <legend>模型指令（唯一真相源，写入 tasks.parquet）</legend>
              <Form.Item
                label="模型指令（中文）"
                name="modelInstructionZh"
                rules={[{ max: 2000, message: "中文模型指令不能超过 2,000 个字符。" }]}
              >
                <Input.TextArea
                  aria-label="模型指令（中文）"
                  autoComplete="off"
                  maxLength={2000}
                  placeholder="例如：抓起桌面上的目标包体并翻转后稳定放入指定区域。"
                  rows={2}
                  showCount
                />
              </Form.Item>
              <Form.Item
                label="模型指令（英文 / EN）"
                name="modelInstructionEn"
                extra="训 π₀.₅ / VLA 建议填写，仅训 ACT 可留空；导出 LeRobot v3.0 时默认英文优先写入 meta/tasks.parquet（导出页可切换中文优先）。"
                rules={[{ max: 2000, message: "英文模型指令不能超过 2,000 个字符。" }]}
              >
                <Input.TextArea
                  aria-label="模型指令（英文 / EN）"
                  autoComplete="off"
                  maxLength={2000}
                  placeholder="e.g. Pick up the target parcel, flip it over, and place it stably in the zone."
                  rows={2}
                  showCount
                />
              </Form.Item>
            </fieldset>

            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8, marginBottom: 4 }}>
              <span style={{ fontSize: 13, fontWeight: 500 }}>采集 / 质检判据</span>
              <Button
                size="small"
                type="link"
                onClick={() => {
                  const curr = (form.getFieldValue("qcCriteria") ?? "").trim();
                  const next = curr
                    ? curr.includes("1. 起始姿态：")
                      ? curr
                      : `${curr}\n\n${STANDARD_QC_CRITERIA_TEMPLATE}`
                    : STANDARD_QC_CRITERIA_TEMPLATE;
                  form.setFieldValue("qcCriteria", next);
                  setDirty(true);
                  onFormChanged?.();
                  if (mode === "create") {
                    saveDraft(storageKey, {
                      values: form.getFieldsValue(),
                      selection,
                    });
                  }
                }}
              >
                填入 4 段标准判据模板
              </Button>
            </div>
            <Form.Item
              name="qcCriteria"
              extra="model_qc 语义质检（L3 VLM）留空时将自动读取本任务判据与上方模型指令。"
              rules={[{ max: 10_000, message: "采集/质检判据不能超过 10,000 个字符。" }]}
            >
              <Input.TextArea
                aria-label="采集 / 质检判据"
                autoComplete="off"
                maxLength={10_000}
                placeholder="例如：双臂从视野外进入，目标物需完整翻转放置；若中途滑落但重抓成功则标 A-Recovery 重点保留。"
                rows={4}
                showCount
              />
            </Form.Item>

            <fieldset className={styles.targetFieldset}>
              <legend>采集目标（可选）</legend>
              <div className={styles.targetGrid}>
                <Form.Item
                  label="目标成片数（Episode）"
                  name="packageCount"
                  extra="按切片入库后的单条 Episode 数统计；连续录制任务按预计切出的成片数填写，或留空仅以入库时长目标追踪。"
                  rules={[
                    {
                      validator: async (_, value: unknown) => {
                        if (value == null || value === "") return;
                        if (typeof value === "number" && value > 0) return;
                        throw new Error("目标成片数必须大于 0。");
                      },
                    },
                  ]}
                >
                  <InputNumber
                    aria-label="目标成片数（Episode）"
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
              <div className={styles.targetGrid} style={{ marginTop: 12 }}>
                <Form.Item
                  label="A-Recovery 目标占比（%）"
                  name="aRecoveryTargetPercent"
                  extra="供 model_qc 体检报告自动预警，建议 15%–30%。"
                  rules={[
                    {
                      validator: async (_, value: unknown) => {
                        if (value == null || value === "") return;
                        if (typeof value === "number" && value >= 0 && value <= 100) return;
                        throw new Error("A-Recovery 目标占比必须在 0–100 之间。");
                      },
                    },
                  ]}
                >
                  <InputNumber
                    aria-label="A-Recovery 目标占比（%）"
                    min={0}
                    max={100}
                    precision={1}
                    placeholder="例如：20"
                    suffix="%"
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

            <details ref={advancedDetailsRef} data-testid="advanced-config-section" style={{ marginBottom: 16 }}>
              <summary style={{ cursor: "pointer", fontWeight: 500, marginBottom: 12 }}>
                高级配置（父任务、SKU 配额、排期/运营备注、分级抽检等）
              </summary>
              <div style={{ paddingLeft: 2 }}>
                <Form.Item
                  label="父任务（DAgger 增量补采来源，可选）"
                  name="parentTaskSpecId"
                  extra="仅 DAgger / 增量补采任务需要关联基线父任务，保存后可在「数据回溯」中查看完整谱系。"
                >
                  <Select
                    allowClear
                    showSearch
                    optionFilterProp="label"
                    placeholder="无（基线任务）"
                    options={availableTasks
                      .filter((t) => t.collection_task_id !== initialTask?.collection_task_id)
                      .map((t) => ({
                        value: t.collection_task_id,
                        label: `#${t.task_code.replace(/^0+(?=\d)/u, "")} · ${t.name}`,
                      }))}
                  />
                </Form.Item>

                <div style={{ marginBottom: 16 }}>
                  <div style={{ fontSize: 13, fontWeight: 500, marginBottom: 6 }}>
                    结构化 SKU 配额表（可选）
                  </div>
                  <Form.List
                    name="skuQuotas"
                    rules={[
                      {
                        validator: async (_, rows: TaskFormValues["skuQuotas"] = []) => {
                          const seen = new Set<string>();
                          for (const row of rows ?? []) {
                            const key = (row?.sku ?? "").trim().toLowerCase();
                            if (!key) continue;
                            if (seen.has(key)) throw new Error(`SKU "${row.sku}" 重复，请合并配额。`);
                            seen.add(key);
                          }
                        },
                      },
                    ]}
                  >
                    {(fields, { add, remove }, { errors }) => (
                      <>
                        {fields.map((field) => (
                          <div
                            key={field.key}
                            style={{
                              display: "grid",
                              gridTemplateColumns: "minmax(0, 1.3fr) 110px minmax(0, 1fr) auto",
                              gap: 8,
                              marginBottom: 8,
                              alignItems: "start",
                            }}
                          >
                            <Form.Item
                              name={[field.name, "sku"]}
                              rules={[{ required: true, whitespace: true, message: "请填写 SKU" }]}
                              style={{ marginBottom: 0 }}
                            >
                              <Input placeholder="SKU 名称" maxLength={128} />
                            </Form.Item>
                            <Form.Item
                              name={[field.name, "targetEpisodes"]}
                              rules={[{ required: true, type: "number", min: 1, message: ">=1" }]}
                              style={{ marginBottom: 0 }}
                            >
                              <InputNumber min={1} max={1_000_000} precision={0} placeholder="目标条数" />
                            </Form.Item>
                            <Form.Item
                              name={[field.name, "notes"]}
                              style={{ marginBottom: 0 }}
                            >
                              <Input placeholder="备注（选填）" maxLength={500} />
                            </Form.Item>
                            <Button
                              type="text"
                              danger
                              onClick={() => remove(field.name)}
                              aria-label="删除 SKU 配额"
                            >
                              移除
                            </Button>
                          </div>
                        ))}
                        <Button size="small" onClick={() => add({ sku: "", targetEpisodes: 50, notes: "" })}>
                          + 添加 SKU 配额
                        </Button>
                        <Form.ErrorList errors={errors} />
                      </>
                    )}
                  </Form.List>
                </div>

                <Form.Item
                  label="排期 / 运营备注（选填）"
                  name="collectionDescription"
                >
                  <Input.TextArea rows={2} maxLength={2000} showCount
                    placeholder="记录排期计划、这批数据采了什么或覆盖了哪些情况" />
                </Form.Item>
                <Form.List name="dayNotes" rules={[{
                  validator: async (_, rows: TaskFormValues["dayNotes"] = []) => {
                    const days = (rows ?? [])
                      .filter((row) => Boolean(row?.day?.trim()) && Boolean(row?.note?.trim()))
                      .map((row) => row.day.trim());
                    if (new Set(days).size !== days.length) throw new Error("同一天的说明请写在一条记录里。");
                  },
                }]}>
                  {(fields, { add, remove }, { errors }) => (
                    <>
                      {fields.map(field => (
                        <div key={field.key}>
                          <Form.Item name={[field.name, "day"]} label="上传日期">
                            <Input type="date" />
                          </Form.Item>
                          <Form.Item name={[field.name, "note"]} label="当日采集记录"
                            rules={[{ max: 2000, message: "当日采集记录不能超过 2,000 个字符。" }]}>
                            <Input.TextArea rows={2} maxLength={2000} placeholder="记录采集内容、测试发现或补采原因" />
                          </Form.Item>
                          <Button onClick={() => remove(field.name)}>移除这条记录</Button>
                        </div>
                      ))}
                      <Button style={{ marginBottom: 16 }} onClick={() => add({ day: "", note: "" })}>添加按日采集记录</Button>
                      <Form.ErrorList errors={errors} />
                    </>
                  )}
                </Form.List>

                <CollectionTaskGovernanceSection />

                {initialTask?.description ? (
                  <Form.Item
                    label="历史任务描述（兼容旧版）"
                    name="description"
                    rules={[{ max: 10_000, message: "任务描述不能超过 10,000 个字符。" }]}
                  >
                    <Input.TextArea rows={2} maxLength={10_000} showCount />
                  </Form.Item>
                ) : null}
              </div>
            </details>

            <CollectionTaskDrawerErrorAlert
              error={error}
              conflict={conflict}
              onReload={onReload}
            />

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