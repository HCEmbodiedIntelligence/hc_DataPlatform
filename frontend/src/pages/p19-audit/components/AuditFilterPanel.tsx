import { Button, Input, Select } from "antd";
import { SlidersHorizontal } from "lucide-react";
import { useMemo, useState } from "react";
import {
  auditOutcomeLabel,
  auditRiskLabel,
  canonicalAuditEventNames,
  describeAuditEvent,
  type CanonicalAuditEventName,
} from "../../../features/audit/event-catalog";
import type { AuditSearch } from "../../../features/audit/routing";
import styles from "../styles.module.css";

const outcomeFilterValues = ["SUCCEEDED", "DENIED", "FAILED", "PARTIAL"] as const;
const riskFilterValues = ["LOW", "MEDIUM", "HIGH", "CRITICAL"] as const;

function toLocalDateTimeInput(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso.slice(0, 16);
  const pad = (value: number) => String(value).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

export function AuditFilterPanel({
  search,
  availableEventNames,
  onChange,
}: Readonly<{
  search: AuditSearch;
  availableEventNames?: readonly string[];
  onChange: (patch: Partial<AuditSearch>) => void;
}>) {
  const hasAdvanced = Boolean(
    search.actorId.length ||
      search.resourceType.length ||
      search.resourceId ||
      search.riskLevel.length ||
      search.requestId,
  );
  const [advancedOpen, setAdvancedOpen] = useState(hasAdvanced);

  const eventOptions = useMemo(() => {
    const names = availableEventNames?.length
      ? [...new Set([...availableEventNames, ...canonicalAuditEventNames])]
      : canonicalAuditEventNames;
    return [
      { label: "全部事件", value: "" },
      ...names.map((name) => ({
        label: `${describeAuditEvent(name).label} (${name})`,
        value: name,
      })),
    ];
  }, [availableEventNames]);

  const advancedCount = [
    search.actorId.length > 0,
    search.resourceType.length > 0,
    Boolean(search.resourceId),
    search.riskLevel.length > 0,
    Boolean(search.requestId),
  ].filter(Boolean).length;

  return (
    <form
      className={styles.filterPanel}
      aria-label="审计日志筛选"
      onSubmit={(event) => event.preventDefault()}
    >
      <div className={styles.filterPrimaryRow}>
        <label className={styles.filterField}>
          <span>开始（含）</span>
          <Input
            type="datetime-local"
            value={toLocalDateTimeInput(search.from)}
            onChange={(event) => {
              const value = new Date(event.target.value);
              if (Number.isFinite(value.getTime()))
                onChange({ from: value.toISOString() });
            }}
          />
        </label>
        <label className={styles.filterField}>
          <span>结束（不含）</span>
          <Input
            type="datetime-local"
            value={toLocalDateTimeInput(search.to)}
            onChange={(event) => {
              const value = new Date(event.target.value);
              if (Number.isFinite(value.getTime()))
                onChange({ to: value.toISOString() });
            }}
          />
        </label>
        <label className={styles.filterField}>
          <span>事件类型</span>
          <Select
            showSearch
            allowClear
            optionFilterProp="label"
            value={search.eventName[0] ?? ""}
            options={eventOptions}
            onChange={(eventName) =>
              onChange({
                eventName: eventName
                  ? [eventName as CanonicalAuditEventName]
                  : [],
              })
            }
          />
        </label>
        <label className={styles.filterField}>
          <span>结果</span>
          <Select
            value={search.result[0] ?? ""}
            options={[
              { label: "全部结果", value: "" },
              ...outcomeFilterValues.map((value) => ({
                label: auditOutcomeLabel(value),
                value,
              })),
            ]}
            onChange={(result) =>
              onChange({
                result: result ? [result as AuditSearch["result"][number]] : [],
              })
            }
          />
        </label>
        <Button
          type="default"
          className={styles.advancedToggle}
          icon={<SlidersHorizontal aria-hidden="true" size={14} />}
          aria-expanded={advancedOpen}
          onClick={() => setAdvancedOpen((open) => !open)}
        >
          高级筛选{advancedCount > 0 ? ` (${advancedCount})` : ""}
        </Button>
      </div>
      {advancedOpen ? (
        <div className={styles.filterAdvancedRow}>
          <label className={styles.filterField}>
            <span>操作人 ID</span>
            <Input
              placeholder="输入操作人 ID"
              value={search.actorId[0] ?? ""}
              onChange={(event) =>
                onChange({
                  actorId: event.target.value ? [event.target.value] : [],
                })
              }
            />
          </label>
          <label className={styles.filterField}>
            <span>目标类型</span>
            <Input
              placeholder="输入目标类型"
              value={search.resourceType[0] ?? ""}
              onChange={(event) =>
                onChange({
                  resourceType: event.target.value
                    ? [event.target.value.toUpperCase()]
                    : [],
                })
              }
            />
          </label>
          <label className={styles.filterField}>
            <span>目标 ID</span>
            <Input
              placeholder="输入目标对象 ID"
              value={search.resourceId ?? ""}
              onChange={(event) =>
                onChange(
                  event.target.value
                    ? { resourceId: event.target.value }
                    : { resourceId: undefined },
                )
              }
            />
          </label>
          <label className={styles.filterField}>
            <span>风险</span>
            <Select
              value={search.riskLevel[0] ?? ""}
              options={[
                { label: "全部风险", value: "" },
                ...riskFilterValues.map((value) => ({
                  label: auditRiskLabel(value),
                  value,
                })),
              ]}
              onChange={(riskLevel) =>
                onChange({
                  riskLevel: riskLevel
                    ? [riskLevel as AuditSearch["riskLevel"][number]]
                    : [],
                })
              }
            />
          </label>
          <label className={styles.filterField}>
            <span>请求 ID</span>
            <Input
              placeholder="输入请求 ID"
              value={search.requestId ?? ""}
              onChange={(event) =>
                onChange(
                  event.target.value
                    ? { requestId: event.target.value }
                    : { requestId: undefined },
                )
              }
            />
          </label>
        </div>
      ) : null}
    </form>
  );
}
