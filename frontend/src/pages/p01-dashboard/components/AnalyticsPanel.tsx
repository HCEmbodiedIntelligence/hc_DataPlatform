import { Tooltip } from "antd";
import { CheckCircle2 } from "lucide-react";
import type { DashboardAnalytics, DashboardWindow } from "../../../features/dashboard/api/client";
import { formatMediaDuration } from "../../../shared/lib/metric-presentation";
import { qualityFindingText } from "../../../shared/lib/quality-presentation";
import styles from "./AnalyticsPanel.module.css";

const number = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 2 });
const percent = new Intl.NumberFormat("zh-CN", { style: "percent", maximumFractionDigits: 1 });
const palette = ["#2563EB", "#0EA5E9", "#10B981", "#F59E0B", "#6366F1", "#94A3B8"];
const outcomeColors: Record<string, string> = { PASS: "#10B981", REJECT: "#EF4444", RISK: "#F59E0B" };
const outcomeNames: Record<string, string> = { PASS: "通过", REJECT: "失败", RISK: "风险" };

function QualityHealthCard({ data }: { data?: DashboardAnalytics }) {
  const outcomes = Object.entries(data?.outcomes ?? {}).filter(([, n]) => n > 0).sort((a, b) => b[1] - a[1]);
  const total = outcomes.reduce((sum, [, n]) => sum + n, 0);
  const reports = data?.reports ?? {};
  let running = 0;
  const entries = total ? outcomes : Object.keys(outcomeNames).map((key): [string, number] => [key, 0]);
  const arcs = outcomes.map(([key, n]) => {
    const from = running;
    running += n;
    return `${outcomeColors[key]} ${(100 * from) / total}% ${(100 * running) / total}%`;
  });
  const affected = data?.affected_packages ?? 0;
  const issueEntries = Object.entries(data?.issues ?? {}).sort((a, b) => b[1] - a[1]);

  return (
    <section className={styles.card}>
      <div className={styles.header}>
        <div>
          <h2>质检健康度</h2>
          <p>每个数据包取时段内最严重结果；同一包多类问题每类计一次。</p>
        </div>
      </div>
      <div className={styles.healthGrid}>
        <div>
          <h3 className={styles.subHeading}>质检结果占比</h3>
          <div className={styles.breakdown}>
            <div className={styles.ring} aria-hidden="true" style={total ? { background: `conic-gradient(${arcs.join(",")})` } : undefined}>
              <div><strong>{number.format(total)}</strong><small>个数据包</small></div>
            </div>
            <ul>
              {entries.map(([key, n]) => (
                <li key={key}>
                  <i style={{ background: outcomeColors[key] }} />
                  <span>{outcomeNames[key] ?? key}</span>
                  <strong>{number.format(n)}{total ? ` · ${percent.format(n / total)}` : " 个"}</strong>
                </li>
              ))}
            </ul>
          </div>
          <p className={styles.reportMeta}>
            录制报告 {number.format(reports.recording ?? 0)} 份 · Episode 报告 {number.format(reports.episode ?? 0)} 份
            {reports.rollout ? ` · 数据包报告 ${number.format(reports.rollout)} 份` : ""}
          </p>
        </div>
        <div className={styles.issueSide}>
          <h3 className={styles.subHeading}>质检问题分类占比</h3>
          <strong>有问题的数据包 {number.format(affected)} 个</strong>
          {affected ? (
            <ul className={styles.issueList}>
              {issueEntries.map(([code, n], index) => {
                const title = qualityFindingText(code).title;
                return (
                  <li key={code}>
                    <span title={code}>{title && title !== "数据质量异常" ? title : code}</span>
                    <strong>{number.format(n)} 个 · {percent.format(n / affected)}</strong>
                    <div aria-hidden="true">
                      <i style={{ width: `${(100 * n) / affected}%`, background: palette[index % palette.length] }} />
                    </div>
                  </li>
                );
              })}
            </ul>
          ) : (
            <div className={styles.emptyHealthState} role="status" aria-label="质检问题分类占比，0 类问题">
              <CheckCircle2 size={20} aria-hidden="true" />
              <strong>全部通过</strong>
              <span>0 类问题 · 本时段零异常</span>
            </div>
          )}
        </div>
      </div>
    </section>
  );
}

export function AnalyticsPanel({ data, window }: { data?: DashboardAnalytics; window: DashboardWindow }) {
  const startMs = Date.parse(window.from);
  const rangeMs = Date.parse(window.to) - startMs;
  const hourly = rangeMs <= 86_400_000;
  const stride = hourly ? 3_600_000 : 86_400_000;
  const buckets = data?.buckets.length
    ? data.buckets
    : Array.from({ length: Math.ceil(rangeMs / stride) }, (_, i) => ({
        start: new Date(startMs + i * stride).toISOString(),
        episodes: 0,
        frames: 0,
        seconds: 0,
      }));
  const episodes = buckets.reduce((sum, b) => sum + b.episodes, 0);
  const seconds = buckets.reduce((sum, b) => sum + b.seconds, 0);
  const label = (start: string) =>
    new Date(start).toLocaleString("zh-CN", hourly ? { hour: "2-digit", minute: "2-digit", hour12: false } : { month: "numeric", day: "numeric" });
  const peak = Math.max(0, ...buckets.map((b) => b.episodes));
  const step = Math.max(1, Math.ceil(peak / 3));
  const intervals = Math.max(1, Math.ceil(peak / step));
  const maximum = intervals * step;
  return (
    <div className={styles.grid}>
      <section className={styles.card}>
        <div className={styles.header}>
          <div>
            <h2>入库 Episode 趋势</h2>
            <p>已入库 Episode · 按采集开始时间{hourly ? "每小时" : "每 24 小时"}汇总</p>
          </div>
          <div className={styles.inlineStats}>
            <div className={styles.statChip}><span>入库条数</span><strong>{number.format(episodes)} 条</strong></div>
            <div className={styles.statChip}><span>总时长</span><strong>{seconds > 0 ? formatMediaDuration({ durationSec: seconds }) : "0 秒"}</strong></div>
          </div>
        </div>
        <div className={styles.plot} role="group" aria-label="入库 Episode 条数趋势">
          <div className={styles.axis}>
            {Array.from({ length: intervals + 1 }, (_, i) => <span key={i}>{number.format(maximum - i * step)} 条</span>)}
          </div>
          <div className={styles.bars} data-zero={peak === 0 || undefined} style={{ backgroundSize: `100% ${100 / intervals}%` }}>
            {buckets.map((b, i) => {
              const end = buckets[i + 1]?.start ?? window.to;
              const tip = `${new Date(b.start).toLocaleString("zh-CN")} 至 ${new Date(end).toLocaleString("zh-CN")} · ${number.format(b.episodes)} 条 · ${number.format(b.seconds)} 秒`;
              return (
                <Tooltip key={b.start} title={tip} trigger={["hover", "focus"]}>
                  <div className={styles.column} tabIndex={0} aria-label={tip}>
                    <i style={{ height: `${(100 * b.episodes) / maximum}%` }} />
                    {(i === 0 || i === buckets.length - 1 || (i % Math.ceil(buckets.length / 5) === 0 && i < buckets.length - 2)) && <small>{label(b.start)}</small>}
                  </div>
                </Tooltip>
              );
            })}
          </div>
        </div>
      </section>
      <QualityHealthCard data={data} />
    </div>
  );
}
