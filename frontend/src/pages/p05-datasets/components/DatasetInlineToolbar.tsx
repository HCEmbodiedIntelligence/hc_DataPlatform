import { Button, Input, Popover, Select, Typography } from "antd";
import { RotateCcw, Search, SlidersHorizontal } from "lucide-react";
import { useEffect, useState, type FormEvent } from "react";
import type { DatasetFacetsVm } from "../../../features/datasets/api";
import { ResourceLabel } from "../../../shared/lib/resource-labels";
import type { DatasetsSearch } from "../query-codec";
import { activeDatasetFilterCount } from "./DatasetFilterPanel";
import styles from "../styles.module.css";

type FilterDraft = Readonly<{
  robotModelId: string;
  robotId: string;
  task: string;
  scene: string;
  assetState: string;
  workflowState: string;
  storageClass: string;
  datasetCreatedFrom: string;
  datasetCreatedTo: string;
  sort: DatasetsSearch["sort"];
  limit: DatasetsSearch["limit"];
}>;

const assetStateLabels: Readonly<Record<string, string>> = {
  ready: "已就绪",
  validating: "校验中",
  problem: "存在问题",
  frozen: "已冻结",
  pending_ingest: "待入库",
  unknown: "未知",
};

const storageClassLabels: Readonly<Record<string, string>> = {
  standard: "标准存储",
  ia: "低频存储",
  archive: "归档存储",
};

function draftFromSearch(search: DatasetsSearch): FilterDraft {
  return {
    robotModelId: search.robotModelId ?? "",
    robotId: search.robotId ?? "",
    task: search.task ?? "",
    scene: search.scene ?? "",
    assetState: search.assetState ?? "",
    workflowState: search.workflowState ?? "",
    storageClass: search.storageClass ?? "",
    datasetCreatedFrom: search.datasetCreatedFrom ?? "",
    datasetCreatedTo: search.datasetCreatedTo ?? "",
    sort: search.sort,
    limit: search.limit,
  };
}

function emptyDraft(search: DatasetsSearch): FilterDraft {
  return {
    robotModelId: "",
    robotId: "",
    task: "",
    scene: "",
    assetState: "",
    workflowState: "",
    storageClass: "",
    datasetCreatedFrom: "",
    datasetCreatedTo: "",
    sort: search.sort,
    limit: search.limit,
  };
}

function facetOptions(
  items:
    | readonly { readonly value: string; readonly count: string }[]
    | undefined,
  labels?: Readonly<Record<string, string>>,
) {
  return [
    { label: "全部", value: "" },
    ...(items ?? []).map((item) => ({
      label: `${labels?.[item.value] ?? item.value} (${item.count})`,
      value: item.value,
    })),
  ];
}

const quickStatusPills = [
  { key: "all", label: "全部" },
  { key: "pendingReview", label: "待复核" },
  { key: "returned", label: "需返工" },
  { key: "actionableDraft", label: "有可处理草稿" },
  { key: "ready", label: "已就绪" },
] as const;

export function DatasetInlineToolbar({
  search,
  facets,
  countLabel,
  disabled = false,
  busy = false,
  onApply,
  onReset,
}: Readonly<{
  search: DatasetsSearch;
  facets?: DatasetFacetsVm;
  countLabel: string;
  disabled?: boolean;
  busy?: boolean;
  onApply: (changes: Partial<DatasetsSearch>) => void;
  onReset: () => void;
}>) {
  const [searchText, setSearchText] = useState(search.q ?? "");
  const [draft, setDraft] = useState(() => draftFromSearch(search));
  const [popoverOpen, setPopoverOpen] = useState(false);
  const activeCount = activeDatasetFilterCount(search);

  useEffect(() => {
    setSearchText(search.q ?? "");
    setDraft(draftFromSearch(search));
  }, [search]);

  const activePillKey = search.workflowState
    ? search.workflowState
    : search.assetState === "ready"
      ? "ready"
      : "all";

  const applyAdvanced = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (disabled) return;
    onApply({
      robotModelId: draft.robotModelId || undefined,
      robotId: draft.robotId || undefined,
      task: draft.task.trim() || undefined,
      scene: draft.scene.trim() || undefined,
      assetState: (draft.assetState ||
        undefined) as DatasetsSearch["assetState"],
      workflowState: (draft.workflowState ||
        undefined) as DatasetsSearch["workflowState"],
      storageClass: (draft.storageClass ||
        undefined) as DatasetsSearch["storageClass"],
      datasetCreatedFrom: draft.datasetCreatedFrom || undefined,
      datasetCreatedTo: draft.datasetCreatedTo || undefined,
      sort: draft.sort,
      limit: draft.limit,
    });
    setPopoverOpen(false);
  };

  const advancedContent = (
    <form
      className={styles.popoverFilterForm}
      aria-label="筛选条件"
      onSubmit={applyAdvanced}
    >
      <div className={styles.popoverFilterGrid}>
        <label className={styles.filterField}>
          <span>机器人型号</span>
          <Select
            value={draft.robotModelId}
            options={facetOptions(facets?.robotModels)}
            disabled={disabled}
            onChange={(robotModelId) =>
              setDraft((current) => ({ ...current, robotModelId }))
            }
          />
        </label>
        <label className={styles.filterField}>
          <span>机器人</span>
          <Select
            value={draft.robotId}
            options={[
              { label: "全部", value: "" },
              ...(facets?.robots ?? []).map((item) => ({
                value: item.value,
                label: (
                  <>
                    <ResourceLabel kind="robot" id={item.value} /> ({item.count}
                    )
                  </>
                ),
              })),
            ]}
            disabled={disabled}
            onChange={(robotId) =>
              setDraft((current) => ({ ...current, robotId }))
            }
          />
        </label>
        <label className={styles.filterField}>
          <span>采集任务</span>
          <Select
            aria-label="采集任务"
            value={draft.task}
            options={[
              { label: "全部", value: "" },
              ...(facets?.tasks ?? []).map((item) => ({
                value: item.value,
                label: (
                  <>
                    <ResourceLabel kind="collection_task" id={item.value} /> (
                    {item.count})
                  </>
                ),
              })),
            ]}
            disabled={disabled}
            onChange={(task) => setDraft((current) => ({ ...current, task }))}
          />
        </label>
        <label className={styles.filterField}>
          <span>场景</span>
          <Select
            value={draft.scene}
            options={facetOptions(facets?.scenes)}
            disabled={disabled}
            onChange={(scene) => setDraft((current) => ({ ...current, scene }))}
          />
        </label>
        <label className={styles.filterField}>
          <span>资产状态</span>
          <Select
            value={draft.assetState}
            options={facetOptions(facets?.assetStates, assetStateLabels)}
            disabled={disabled}
            onChange={(assetState) =>
              setDraft((current) => ({ ...current, assetState }))
            }
          />
        </label>
        <label className={styles.filterField}>
          <span>处理状态</span>
          <Select
            value={draft.workflowState}
            disabled={disabled}
            options={[
              { label: "全部", value: "" },
              { label: "待复核", value: "pendingReview" },
              { label: "需返工", value: "returned" },
              { label: "有可处理草稿", value: "actionableDraft" },
            ]}
            onChange={(workflowState) =>
              setDraft((current) => ({ ...current, workflowState }))
            }
          />
        </label>
        <label className={styles.filterField}>
          <span>存储层级</span>
          <Select
            value={draft.storageClass}
            options={facetOptions(facets?.storageClasses, storageClassLabels)}
            disabled={disabled}
            onChange={(storageClass) =>
              setDraft((current) => ({ ...current, storageClass }))
            }
          />
        </label>
        <label className={styles.filterField}>
          <span>创建起始日期</span>
          <Input
            type="date"
            value={draft.datasetCreatedFrom}
            disabled={disabled}
            onChange={(event) =>
              setDraft((current) => ({
                ...current,
                datasetCreatedFrom: event.target.value,
              }))
            }
          />
        </label>
        <label className={styles.filterField}>
          <span>创建结束日期</span>
          <Input
            type="date"
            value={draft.datasetCreatedTo}
            disabled={disabled}
            onChange={(event) =>
              setDraft((current) => ({
                ...current,
                datasetCreatedTo: event.target.value,
              }))
            }
          />
        </label>
        <label className={styles.filterField}>
          <span>稳定排序</span>
          <Select
            value={draft.sort}
            disabled={disabled}
            options={[
              { label: "最近活动", value: "activityDesc" },
              { label: "最近创建", value: "createdDesc" },
              { label: "名称", value: "nameAsc" },
            ]}
            onChange={(sort) => setDraft((current) => ({ ...current, sort }))}
          />
        </label>
        <label className={styles.filterField}>
          <span>每页数量</span>
          <Select
            value={draft.limit}
            disabled={disabled}
            options={[20, 50, 100].map((limit) => ({
              label: String(limit),
              value: limit,
            }))}
            onChange={(limit) => setDraft((current) => ({ ...current, limit }))}
          />
        </label>
      </div>
      <div className={styles.filterActions}>
        <Button
          type="default"
          icon={<RotateCcw aria-hidden="true" size={14} />}
          disabled={disabled}
          onClick={() => {
            setSearchText("");
            setDraft(emptyDraft(search));
            onReset();
          }}
        >
          重置
        </Button>
        <Button
          type="primary"
          htmlType="submit"
          loading={busy}
          disabled={disabled}
        >
          应用筛选
        </Button>
      </div>
    </form>
  );

  return (
    <div className={styles.inlineToolbar}>
      <div className={styles.resultsTitleGroup}>
        <Typography.Title level={2}>数据集列表</Typography.Title>
        <span className={styles.datasetCount} aria-live="polite">
          {countLabel}
        </span>
      </div>
      <div className={styles.inlineControls}>
        <Input
          aria-label="数据集名称搜索"
          placeholder="搜索数据集名称"
          prefix={<Search size={15} aria-hidden="true" />}
          allowClear
          disabled={disabled}
          value={searchText}
          className={styles.inlineSearch}
          onChange={(event) => {
            const value = event.target.value;
            setSearchText(value);
            if (!value && search.q) {
              onApply({ q: undefined });
            }
          }}
          onPressEnter={() => {
            onApply({ q: searchText.trim() || undefined });
          }}
        />
        <div role="group" aria-label="快捷状态筛选" className={styles.quickPills}>
          {quickStatusPills.map((pill) => {
            const active = activePillKey === pill.key;
            return (
              <button
                key={pill.key}
                type="button"
                aria-pressed={active}
                disabled={disabled}
                className={styles.quickPill}
                onClick={() => {
                  if (pill.key === "all") {
                    onApply({ workflowState: undefined, assetState: undefined });
                  } else if (pill.key === "ready") {
                    onApply({ workflowState: undefined, assetState: "ready" });
                  } else {
                    onApply({
                      workflowState: pill.key,
                      assetState: undefined,
                    });
                  }
                }}
              >
                {pill.label}
              </button>
            );
          })}
        </div>
        <Popover
          trigger="click"
          placement="bottomRight"
          open={popoverOpen}
          onOpenChange={(next) => {
            if (!disabled) setPopoverOpen(next);
          }}
          content={advancedContent}
        >
          <Button
            icon={<SlidersHorizontal aria-hidden="true" size={14} />}
            aria-expanded={popoverOpen}
            disabled={disabled}
          >
            {activeCount > 0 ? `高级筛选（${activeCount}）` : "高级筛选"}
          </Button>
        </Popover>
      </div>
    </div>
  );
}
