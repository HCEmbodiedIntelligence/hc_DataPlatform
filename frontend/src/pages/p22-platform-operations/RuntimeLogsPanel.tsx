import type { UseQueryResult } from "@tanstack/react-query";
import { Button, Input, Select } from "antd";
import { FileSearch } from "lucide-react";
import type { FormEvent } from "react";
import type {
  PlatformLogEvent,
  queryPlatformRuntimeLogs,
} from "../../features/platform-operations/api";
import { errorState } from "../../features/platform-operations/error-state";
import { PageState, StatusTag } from "../../shared/ui";
import {
  correlationOptions,
  formatInstant,
  serviceLabels,
  serviceOptions,
  severityOptions,
  severityTone,
  shortReference,
  type LogFilterForm,
} from "./formatters";
import styles from "./styles.module.css";

type LogsPage = Awaited<ReturnType<typeof queryPlatformRuntimeLogs>>;

function LogEventRow({ event }: Readonly<{ event: PlatformLogEvent }>) {
  const correlation =
    event.operation_id ?? event.workflow_id ?? event.request_id;
  return (
    <article className={styles.logRow}>
      <time dateTime={event.timestamp}>{formatInstant(event.timestamp)}</time>
      <StatusTag
        known
        status={event.severity}
        tone={severityTone(event.severity)}
      />
      <span className={styles.logService}>{serviceLabels[event.service]}</span>
      <code className={styles.eventCode}>{event.event_code}</code>
      <span className={styles.logDetail}>
        {event.http_method && event.route
          ? `${event.http_method} ${event.route}`
          : (event.error_type ?? "结构化运行事件")}
      </span>
      <span className={styles.logCorrelation} title={correlation ?? undefined}>
        {correlation ? shortReference(correlation) : "—"}
      </span>
    </article>
  );
}

export function RuntimeLogsPanel({
  form,
  filterError,
  logs,
  onFormChange,
  onSubmit,
}: Readonly<{
  form: LogFilterForm;
  filterError: string | null;
  logs: UseQueryResult<LogsPage>;
  onFormChange: (next: LogFilterForm) => void;
  onSubmit: (event: FormEvent<HTMLFormElement>) => void;
}>) {
  return (
    <section className={styles.logsPanel} aria-labelledby="logs-title">
      <div className={styles.sectionHeading}>
        <div>
          <span className={styles.eyebrow}>CENTRAL LOG SEARCH</span>
          <h2 id="logs-title">结构化运行日志</h2>
        </div>
        <span className={styles.safeQueryNote}>
          <FileSearch aria-hidden="true" size={15} /> 固定过滤器 · 不接受 LogQL
        </span>
      </div>

      <form className={styles.logFilters} onSubmit={onSubmit}>
        <label>
          <span>开始时间</span>
          <Input
            aria-label="日志开始时间"
            type="datetime-local"
            value={form.occurredFrom}
            onChange={(event) =>
              onFormChange({ ...form, occurredFrom: event.target.value })
            }
          />
        </label>
        <label>
          <span>结束时间</span>
          <Input
            aria-label="日志结束时间"
            type="datetime-local"
            value={form.occurredTo}
            onChange={(event) =>
              onFormChange({ ...form, occurredTo: event.target.value })
            }
          />
        </label>
        <label>
          <span>服务</span>
          <Select
            aria-label="日志服务"
            options={[...serviceOptions]}
            value={form.service}
            onChange={(value) => onFormChange({ ...form, service: value })}
          />
        </label>
        <label>
          <span>级别</span>
          <Select
            aria-label="日志级别"
            options={[...severityOptions]}
            value={form.severity}
            onChange={(value) => onFormChange({ ...form, severity: value })}
          />
        </label>
        <label>
          <span>事件代码</span>
          <Input
            aria-label="日志事件代码"
            maxLength={128}
            placeholder="例如 PLATFORM.READY"
            value={form.eventCode}
            onChange={(event) =>
              onFormChange({
                ...form,
                eventCode: event.target.value.toUpperCase(),
              })
            }
          />
        </label>
        <label className={styles.correlationField}>
          <span>关联标识</span>
          <span className={styles.compoundField}>
            <Select
              aria-label="日志关联类型"
              options={[...correlationOptions]}
              value={form.correlationKind}
              onChange={(value) =>
                onFormChange({ ...form, correlationKind: value })
              }
            />
            <Input
              aria-label="日志关联值"
              maxLength={253}
              placeholder="输入精确 ID"
              value={form.correlationValue}
              onChange={(event) =>
                onFormChange({
                  ...form,
                  correlationValue: event.target.value,
                })
              }
            />
          </span>
        </label>
        <Button htmlType="submit" type="primary">
          检索日志
        </Button>
      </form>
      {filterError ? (
        <p className={styles.filterError} role="alert">
          {filterError}
        </p>
      ) : null}

      {logs.isPending ? (
        <PageState state="loading" label="结构化运行日志" />
      ) : logs.isError ? (
        <PageState
          state={errorState(logs.error)}
          label="结构化运行日志"
          description="版本、节点和备份状态仍可使用；中央日志检索当前不可用。"
          onRetry={() => void logs.refetch()}
        />
      ) : logs.data.items.length === 0 ? (
        <PageState state="filtered-empty" label="结构化运行日志" />
      ) : (
        <div className={styles.logResults} aria-live="polite">
          <div className={styles.logSummary}>
            <span>返回 {logs.data.count} 条结构化事件</span>
            <span>
              {logs.data.truncated ? "结果已截断，请缩小窗口" : "结果完整"}
            </span>
          </div>
          <div className={styles.logHeader} aria-hidden="true">
            <span>时间</span>
            <span>级别</span>
            <span>服务</span>
            <span>事件</span>
            <span>安全详情</span>
            <span>关联</span>
          </div>
          <div className={styles.logList}>
            {logs.data.items.map((event, index) => (
              <LogEventRow
                event={event}
                key={`${event.timestamp}-${event.event_code}-${index}`}
              />
            ))}
          </div>
        </div>
      )}
    </section>
  );
}
