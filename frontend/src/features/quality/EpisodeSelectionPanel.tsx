import { Alert, Button, Form, Input, Select, Table, Tooltip } from "antd";
import { Layers3, Search } from "lucide-react";
import { type ReactNode, type RefObject, useMemo, useState } from "react";
import { formatMediaDuration } from "../../shared/lib/metric-presentation";
import { readableSourceTitle } from "../../shared/lib/resource-labels";
import { withinTimeRange, type TimeRange } from "../../shared/lib/time-range";
import { TimeRangeFilter } from "../../shared/ui/forms/TimeRangeFilter";
import type { QcEpisodeCandidate } from "./model-qc-api";
import styles from "./EpisodeWorkspace.module.css";

export interface EpisodeStatusTab {
  readonly key: string;
  readonly label: string;
  readonly danger?: boolean;
}

export interface EpisodeFocusFilter {
  readonly kind: string;
  readonly label: string;
  readonly versionIds: readonly string[];
}

const uploadTimeFmt = new Intl.DateTimeFormat("zh-CN", {
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  hour12: false,
});

export function EpisodeSelectionPanel({
  idPrefix,
  items,
  selectedIds,
  onSelectedIdsChange,
  tabs,
  matchTab,
  controlledTab,
  onTabChange,
  hideTabs = false,
  subFilterBar,
  focusFilter,
  onClearFocusFilter,
  statusColumnTitle,
  renderStatus,
  renderSubtitle,
  disabledReason,
  busy = false,
  loading = false,
  sectionRef,
}: Readonly<{
  idPrefix: string;
  items: readonly QcEpisodeCandidate[];
  selectedIds: readonly string[];
  onSelectedIdsChange: (nextIds: string[]) => void;
  tabs: readonly EpisodeStatusTab[];
  matchTab: (item: QcEpisodeCandidate, tabKey: string) => boolean;
  controlledTab?: string;
  onTabChange?: (tabKey: string) => void;
  hideTabs?: boolean;
  subFilterBar?: ReactNode;
  focusFilter?: EpisodeFocusFilter | null;
  onClearFocusFilter?: () => void;
  statusColumnTitle: string;
  renderStatus: (item: QcEpisodeCandidate) => ReactNode;
  renderSubtitle?: (item: QcEpisodeCandidate) => ReactNode;
  disabledReason?: (item: QcEpisodeCandidate) => string | undefined;
  busy?: boolean;
  loading?: boolean;
  sectionRef?: RefObject<HTMLElement | null>;
}>) {
  const [collection, setCollection] = useState<string>();
  const [batches, setBatches] = useState<number[]>([]);
  const [range, setRange] = useState<TimeRange>();
  const [internalTab, setInternalTab] = useState<string>(tabs[0]?.key ?? "all");
  const [search, setSearch] = useState("");
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(10);

  const rawActiveTab = controlledTab ?? internalTab;
  const effectiveTab = tabs.some((tab) => tab.key === rawActiveTab)
    ? rawActiveTab
    : (tabs[0]?.key ?? "all");

  const setActiveTab = (nextKey: string) => {
    if (controlledTab === undefined) {
      setInternalTab(nextKey);
    }
    onTabChange?.(nextKey);
  };

  const collectionGroups = useMemo(() => {
    const map = new Map<string, string>();
    for (const item of items) {
      if (item.collection_task_id) {
        const num =
          item.collection_task_code?.replace(/^0+(?=\d)/u, "") ??
          item.collection_task_id;
        const title = item.collection_task_name?.trim();
        map.set(
          item.collection_task_id,
          title ? `${title} · ${num}` : `任务 ${num}`,
        );
      }
    }
    return map;
  }, [items]);

  const inCollection = useMemo(
    () =>
      items.filter(
        (item) => !collection || item.collection_task_id === collection,
      ),
    [items, collection],
  );

  const batchNumbers = useMemo(() => {
    const batchTimes = new Map<number, string>();
    for (const item of inCollection) {
      for (const upload of item.uploads) {
        const prev = batchTimes.get(upload.batch_number);
        if (upload.uploaded_at && (!prev || upload.uploaded_at > prev)) {
          batchTimes.set(upload.batch_number, upload.uploaded_at);
        }
      }
    }
    return [...batchTimes.keys()].sort((a, b) => b - a);
  }, [inCollection]);

  const term = search.trim().toLowerCase();
  const matchUpload = (upload: QcEpisodeCandidate["uploads"][number]) =>
    (!batches.length || batches.includes(upload.batch_number)) &&
    withinTimeRange(upload.uploaded_at, range);

  const visible = useMemo(() => {
    if (focusFilter) {
      const focusSet = new Set(focusFilter.versionIds);
      return items.filter((item) => focusSet.has(item.data_version_id));
    }
    return inCollection.filter((item) => {
      const searchable = [
        item.label,
        item.collection_task_name,
        item.source_display_name,
        item.source_file_name,
        item.episode_id,
        item.task_id,
        item.dataset_id,
        item.data_version_id,
        item.collection_task_code,
        item.collection_task_id,
        item.collection_task_id
          ? collectionGroups.get(item.collection_task_id)
          : undefined,
      ];
      return (
        (!term ||
          searchable.some(
            (value) =>
              typeof value === "string" && value.toLowerCase().includes(term),
          )) &&
        (!(batches.length || range) || item.uploads.some(matchUpload)) &&
        matchTab(item, effectiveTab)
      );
    });
  }, [
    focusFilter,
    items,
    inCollection,
    collectionGroups,
    term,
    batches,
    range,
    matchTab,
    effectiveTab,
  ]);

  const selectable = visible.filter((item) => !disabledReason?.(item));
  const selectedSet = new Set(selectedIds);
  const unselectedSelectable = selectable.filter(
    (item) => !selectedSet.has(item.data_version_id),
  );
  const hasFilters = Boolean(
    focusFilter ||
      collection ||
      batches.length ||
      range ||
      term ||
      (!hideTabs && effectiveTab !== (tabs[0]?.key ?? "all")),
  );

  function reset() {
    onClearFocusFilter?.();
    setCollection(undefined);
    setBatches([]);
    setRange(undefined);
    if (!hideTabs) {
      setActiveTab(tabs[0]?.key ?? "all");
    }
    setSearch("");
    setPage(1);
  }

  return (
    <section
      ref={sectionRef}
      className={styles.picker}
      aria-labelledby={`${idPrefix}-episode-heading`}
    >
      <div className={styles.sectionHead}>
        <div className={styles.headerPrimary}>
          <h2 id={`${idPrefix}-episode-heading`}>
            <Layers3 aria-hidden="true" size={20} />
            Episode 列表
          </h2>
          {!hideTabs && (
            <div role="group" aria-label="状态筛选" className={styles.tabs}>
              {tabs.map((tab) => (
                <button
                  type="button"
                  key={tab.key}
                  className={tab.danger ? styles.tabDanger : undefined}
                  aria-pressed={!focusFilter && effectiveTab === tab.key}
                  disabled={busy}
                  onClick={() => {
                    onClearFocusFilter?.();
                    setActiveTab(tab.key);
                    setPage(1);
                  }}
                >
                  {tab.label}
                </button>
              ))}
            </div>
          )}
        </div>
        <div className={styles.headerMeta}>
          <span className={styles.matchCount}>
            匹配 <strong>{visible.length}</strong> 项
          </span>
          {hasFilters && (
            <Button type="link" size="small" onClick={reset} disabled={busy}>
              重置筛选
            </Button>
          )}
          <Button
            type="link"
            size="small"
            disabled={busy || !unselectedSelectable.length}
            onClick={() =>
              onSelectedIdsChange([
                ...selectedIds,
                ...unselectedSelectable.map((item) => item.data_version_id),
              ])
            }
          >
            选择全部匹配项
          </Button>
        </div>
      </div>

      {focusFilter && (
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 10 }}
          title={
            <span style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
              <span>{focusFilter.label}</span>
              <Button
                type="link"
                size="small"
                style={{ paddingInline: 0 }}
                onClick={() => {
                  onClearFocusFilter?.();
                  setPage(1);
                }}
              >
                清除定位
              </Button>
            </span>
          }
        />
      )}

      <Form layout="vertical" className={styles.filters}>
        <Form.Item label="关键词搜索" htmlFor={`${idPrefix}-search`}>
          <Input
            id={`${idPrefix}-search`}
            placeholder="搜索任务名、Episode、数据..."
            prefix={<Search size={15} aria-hidden="true" />}
            value={search}
            allowClear
            disabled={busy}
            onChange={(event) => {
              onClearFocusFilter?.();
              setSearch(event.target.value);
              setPage(1);
            }}
          />
        </Form.Item>
        <Form.Item label="采集任务" htmlFor={`${idPrefix}-collection`}>
          <Select
            id={`${idPrefix}-collection`}
            placeholder="全部采集任务"
            showSearch
            optionFilterProp="label"
            allowClear
            value={collection}
            options={Array.from(collectionGroups, ([value, label]) => ({
              value,
              label,
            }))}
            onChange={(value) => {
              onClearFocusFilter?.();
              setCollection(value);
              setBatches([]);
              setPage(1);
            }}
          />
        </Form.Item>
        <Form.Item label="上传批次" htmlFor={`${idPrefix}-batch`}>
          <Select
            id={`${idPrefix}-batch`}
            mode="multiple"
            maxTagCount="responsive"
            placeholder="全部上传批次"
            allowClear
            value={batches}
            options={batchNumbers.map((value) => ({
              value,
              label: `批次 ${value}`,
            }))}
            onChange={(value) => {
              onClearFocusFilter?.();
              setBatches(value);
              setPage(1);
            }}
          />
        </Form.Item>
        <Form.Item label="上传时间">
          <TimeRangeFilter
            label="上传时间"
            range={range}
            onChange={(value) => {
              onClearFocusFilter?.();
              setRange(value);
              setPage(1);
            }}
          />
        </Form.Item>
      </Form>

      {subFilterBar}

      <Table<QcEpisodeCandidate>
        rowKey="data_version_id"
        loading={loading}
        dataSource={visible}
        size="middle"
        scroll={{ x: "max-content" }}
        pagination={{
          current: page,
          pageSize,
          total: visible.length,
          showSizeChanger: true,
          pageSizeOptions: [10, 20, 50, 100],
          onChange: (nextPage, nextSize) => {
            setPage(nextPage);
            setPageSize(nextSize);
          },
          showTotal: (total) => `共 ${total} 条`,
        }}
        rowSelection={{
          selectedRowKeys: [...selectedIds],
          preserveSelectedRowKeys: true,
          onChange: (keys) => onSelectedIdsChange(keys.map(String)),
          getCheckboxProps: (item) => {
            const reason = disabledReason?.(item);
            return {
              disabled: busy || Boolean(reason),
              "aria-label": `选择 ${readableSourceTitle(item.label) ?? item.label}`,
              title: reason,
            };
          },
          renderCell: (_checked, item, _index, originNode) => {
            const reason = disabledReason?.(item);
            return reason ? (
              <Tooltip title={reason}>
                <span style={{ display: "inline-flex" }} title={reason}>
                  {originNode}
                </span>
              </Tooltip>
            ) : (
              originNode
            );
          },
          getTitleCheckboxProps: () => ({
            "aria-label": "选择本页可用 Episode",
          }),
        }}
        columns={[
          {
            title: "Episode",
            key: "episode",
            render: (_, item) => (
              <div className={styles.identity}>
                <strong title={item.label}>
                  {readableSourceTitle(item.label) ?? item.label}
                  {item.duration_sec != null
                    ? ` · ${formatMediaDuration({ durationSec: item.duration_sec })}`
                    : ""}
                </strong>
                {renderSubtitle?.(item)}
              </div>
            ),
          },
          {
            title: "上传批次 / 时间",
            key: "upload",
            render: (_, item) => {
              const uploads = item.uploads.filter(matchUpload);
              const first = uploads[0];
              if (!first) {
                return <span className={styles.muted}>未关联上传记录</span>;
              }
              return (
                <div className={styles.upload}>
                  <span>
                    批次 {first.batch_number}{" "}
                    {uploads.length > 1 && (
                      <Tooltip
                        title={uploads
                          .map(
                            (upload) =>
                              `批次 ${upload.batch_number} · ${uploadTimeFmt.format(new Date(upload.uploaded_at))}`,
                          )
                          .join(" / ")}
                      >
                        <span tabIndex={0}>+{uploads.length - 1}</span>
                      </Tooltip>
                    )}
                  </span>
                  {first.uploaded_at && (
                    <small>{uploadTimeFmt.format(new Date(first.uploaded_at))}</small>
                  )}
                </div>
              );
            },
          },
          {
            title: statusColumnTitle,
            key: "status",
            render: (_, item) => renderStatus(item),
          },
        ]}
      />
    </section>
  );
}
