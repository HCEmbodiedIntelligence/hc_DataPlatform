import { Input, Select } from "antd";
import { Database, Radio, TriangleAlert } from "lucide-react";
import type { Dispatch, ReactNode, SetStateAction } from "react";
import { FilterToolbar } from "../../../shared/ui";
import {
  compactFilterSummary,
  sourceSummaryValue,
  type FilterDraft,
} from "../external-helpers";
import type { DataSourcesSearch } from "../query-codec";
import styles from "../styles.module.css";

function SourceMetricTile({
  eyebrow,
  label,
  value,
  detail,
  icon,
  tone = "default",
}: Readonly<{
  eyebrow: string;
  label: string;
  value: ReactNode;
  detail: string;
  icon: ReactNode;
  tone?: "default" | "success" | "warning";
}>) {
  const toneClass =
    tone === "success"
      ? styles.sourceMetricSuccess
      : tone === "warning"
        ? styles.sourceMetricWarning
        : "";
  return (
    <section
      className={`${styles.sourceMetric} ${toneClass}`}
      aria-label={label}
    >
      <span className={styles.sourceMetricIcon} aria-hidden="true">
        {icon}
      </span>
      <div className={styles.sourceMetricCopy}>
        <span className={styles.sourceMetricEyebrow}>{eyebrow}</span>
        <h2>{label}</h2>
        <strong>{value}</strong>
        <span className={styles.sourceMetricDetail}>{detail}</span>
      </div>
    </section>
  );
}

export function ExternalSourcesSummaryBar({
  summaryState,
  sourceSummary,
}: {
  summaryState: "loading" | "ready" | "unknown" | "error";
  sourceSummary?: {
    readonly totalCount: string;
    readonly onlineCount: string;
    readonly abnormalCount: string;
  };
}) {
  return (
          summaryState === "ready" && sourceSummary && Number(sourceSummary.totalCount) === 0 ? (
            <div className={styles.externalZeroBar} role="status">
              <span>
                外部连接器 <strong>0</strong> 台（在线 0 · 停用 0 · 异常 0）— 当前项目未配置外部数据源，可通过右侧「新建外部数据源」接入，或直接使用数据上传。
              </span>
            </div>
          ) : (
          <div
            className={`${styles.sourceMetricStrip} ${styles.externalMetrics}`}
          >
            <SourceMetricTile
              eyebrow="连接器"
              label="连接器总数"
              value={sourceSummaryValue(
                sourceSummary?.totalCount,
                summaryState,
              )}
              detail="已接入连接器"
              icon={<Database size={30} strokeWidth={1.65} />}
            />
            <SourceMetricTile
              eyebrow="连通状态"
              label="已观测连接"
              value={sourceSummaryValue(
                sourceSummary?.onlineCount,
                summaryState,
              )}
              detail="凭据存储检查不代表设备在线"
              icon={<Radio size={30} strokeWidth={1.65} />}
              tone="success"
            />
            <SourceMetricTile
              eyebrow="异常告警"
              label="需处理连接"
              value={sourceSummaryValue(
                sourceSummary?.abnormalCount,
                summaryState,
              )}
              detail="需要人工处理"
              icon={<TriangleAlert size={30} strokeWidth={1.65} />}
              tone="warning"
            />
          </div>
          )

  );
}

export function ExternalSourcesFilterBar({
  activeFilterCount,
  search,
  draft,
  setDraft,
  applySearch,
  resetFilters,
}: {
  activeFilterCount: number;
  search: DataSourcesSearch;
  draft: FilterDraft;
  setDraft: Dispatch<SetStateAction<FilterDraft>>;
  applySearch: (changes: Partial<DataSourcesSearch>) => void;
  resetFilters: () => void;
}) {
  return (
          <FilterToolbar
            label="数据源筛选"
            collapsible
            collapseOnApply
            activeFilterCount={activeFilterCount}
            collapsedSummary={compactFilterSummary(search)}
            onApply={() =>
              applySearch({
                q: draft.q || undefined,
                sourceType: draft.sourceType ? [draft.sourceType] : [],
                administrativeState: draft.administrativeState
                  ? [draft.administrativeState]
                  : [],
                connectivity: draft.connectivity ? [draft.connectivity] : [],
                credentialState: draft.credentialState
                  ? [draft.credentialState]
                  : [],
                sort: draft.sort,
                limit: draft.limit,
              })
            }
            onReset={resetFilters}
          >
            <label className={styles.filterField}>
              <span>搜索</span>
              <Input
                value={draft.q}
                placeholder="名称或稳定 ID"
                allowClear
                onChange={(event) =>
                  setDraft((current) => ({ ...current, q: event.target.value }))
                }
              />
            </label>
            <label className={styles.filterField}>
              <span>连接器</span>
              <Select
                value={draft.sourceType}
                options={[
                  { label: "全部", value: "" },
                  { label: "边缘代理", value: "EDGE_AGENT" },
                  { label: "OSS 导入", value: "OSS_IMPORT" },
                ]}
                onChange={(sourceType) =>
                  setDraft((current) => ({ ...current, sourceType }))
                }
              />
            </label>
            <label className={styles.filterField}>
              <span>启用状态</span>
              <Select
                value={draft.administrativeState}
                options={[
                  { label: "全部", value: "" },
                  { label: "已启用", value: "ENABLED" },
                  { label: "已停用", value: "DISABLED" },
                ]}
                onChange={(administrativeState) =>
                  setDraft((current) => ({ ...current, administrativeState }))
                }
              />
            </label>
            <label className={styles.filterField}>
              <span>连通状态</span>
              <Select
                value={draft.connectivity}
                options={[
                  { label: "全部", value: "" },
                  { label: "在线", value: "ONLINE" },
                  { label: "降级", value: "DEGRADED" },
                  { label: "离线", value: "OFFLINE" },
                  { label: "认证失败", value: "AUTH_FAILED" },
                  { label: "配置错误", value: "CONFIG_ERROR" },
                ]}
                onChange={(connectivity) =>
                  setDraft((current) => ({ ...current, connectivity }))
                }
              />
            </label>
            <details>
              <summary>更多筛选</summary>
              <label className={styles.filterField}>
                <span>凭据状态</span>
                <Select
                  value={draft.credentialState}
                  options={[
                    { label: "全部", value: "" },
                    { label: "已配置", value: "CONFIGURED" },
                    { label: "缺失", value: "MISSING" },
                    { label: "待轮换", value: "ROTATION_DUE" },
                    { label: "已过期", value: "EXPIRED" },
                    { label: "已撤销", value: "REVOKED" },
                    { label: "无效", value: "INVALID" },
                  ]}
                  onChange={(credentialState) =>
                    setDraft((current) => ({ ...current, credentialState }))
                  }
                />
              </label>
            </details>
          </FilterToolbar>

  );
}
