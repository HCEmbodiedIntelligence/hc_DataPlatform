import { Alert, Space, Tag } from "antd";
import { ArrowRight, CheckCircle2, ShieldAlert } from "lucide-react";
import { Link } from "react-router-dom";
import { annotationRoutes } from "../../../features/annotation/routing";
import type { DashboardAnalytics } from "../../../features/dashboard/api/client";
import {
  formatModelQcReason,
  formatModelQcReasonList,
  MODEL_QC_TIER_META,
} from "../../../features/quality/model-qc-labels";
import { ProportionalBar } from "../../../shared/ui";
import styles from "./ModelQcOverviewCard.module.css";

const countFmt = new Intl.NumberFormat("zh-CN");
const pctFmt = new Intl.NumberFormat("zh-CN", {
  style: "percent",
  maximumFractionDigits: 1,
});

export function ModelQcOverviewCard({
  summary,
}: Readonly<{
  summary?: DashboardAnalytics["model_qc"];
}>) {
  const total = summary?.total_checked ?? 0;
  const standard = summary?.passed_standard ?? 0;
  const recovery = summary?.passed_recovery ?? 0;
  const review = summary?.review ?? 0;
  const rejected = summary?.rejected ?? 0;
  const rejectReasons = Object.entries(summary?.reject_reasons ?? {})
    .filter(([, count]) => count > 0)
    .sort((a, b) => b[1] - a[1]);
  const recentRejected = summary?.recent_rejected ?? [];
  const maxReasonCount = Math.max(1, ...rejectReasons.map(([, n]) => n));

  const segments =
    total > 0
      ? [
          { key: "standard", label: "合格（标准）", value: standard, color: "#10B981" },
          { key: "recovery", label: "合格（含纠错）", value: recovery, color: "#06B6D4" },
          { key: "review", label: "待复核", value: review, color: "#F59E0B" },
          { key: "reject", label: "不合格", value: rejected, color: "#EF4444" },
        ]
      : [{ key: "empty", label: "暂无", value: 1, color: "#E2E8F0" }];

  return (
    <section className={styles.card} aria-label="模型质检概况">
      <div className={styles.header}>
        <div>
          <h2>模型质检概况</h2>
          <p>按每条 Episode 最新一次模型语义质检结果汇总；不合格数据不会自动删除。</p>
        </div>
        <div className={styles.headerLinks}>
          {rejected > 0 && (
            <Link className={styles.dangerLink} to="/model-qc?tab=checked&result=Reject">
              查看不合格明细（{countFmt.format(rejected)}）
              <ArrowRight size={13} aria-hidden="true" />
            </Link>
          )}
          <Link className={styles.link} to="/model-qc?tab=report">
            查看质检报告
            <ArrowRight size={13} aria-hidden="true" />
          </Link>
        </div>
      </div>

      {total === 0 ? (
        <div className={styles.emptyState}>
          <span>当前尚未执行模型语义质检。</span>
          <Link to="/model-qc">前往模型质检</Link>
        </div>
      ) : (
        <div className={styles.grid}>
          <div className={styles.col}>
            <h3 className={styles.subHeading}>质检结论分布（已检 {countFmt.format(total)} 条）</h3>
            <ProportionalBar height={6} ariaLabel="模型质检结论分布" segments={segments} />
            <div className={styles.tierGrid}>
              <Link className={styles.tierStat} to="/model-qc?tab=checked&result=A-Standard">
                <span>
                  <i style={{ background: "#10B981" }} />
                  {MODEL_QC_TIER_META["A-Standard"].label}
                </span>
                <strong>{countFmt.format(standard)}</strong>
              </Link>
              <Link className={styles.tierStat} to="/model-qc?tab=checked&result=A-Recovery">
                <span>
                  <i style={{ background: "#06B6D4" }} />
                  {MODEL_QC_TIER_META["A-Recovery"].label}
                </span>
                <strong>{countFmt.format(recovery)}</strong>
              </Link>
              <Link className={styles.tierStat} to="/model-qc?tab=checked&result=Review">
                <span>
                  <i style={{ background: "#F59E0B" }} />
                  {MODEL_QC_TIER_META.Review.label}
                </span>
                <strong>{countFmt.format(review)}</strong>
              </Link>
              <Link
                className={`${styles.tierStat} ${rejected > 0 ? styles.tierStatDanger : ""}`}
                to="/model-qc?tab=checked&result=Reject"
              >
                <span>
                  <i style={{ background: "#EF4444" }} />
                  {MODEL_QC_TIER_META.Reject.label}
                </span>
                <strong>{countFmt.format(rejected)}</strong>
              </Link>
            </div>
          </div>

          <div className={`${styles.col} ${styles.colBorder}`}>
            <h3 className={styles.subHeading}>拒绝原因分布（中文）</h3>
            {rejectReasons.length === 0 ? (
              <div className={styles.allPass}>
                <CheckCircle2 size={18} aria-hidden="true" />
                <span>暂无不合格原因记录</span>
              </div>
            ) : (
              <ul className={styles.reasonList}>
                {rejectReasons.slice(0, 6).map(([code, n]) => (
                  <li key={code}>
                    <div className={styles.reasonHead}>
                      <span>{formatModelQcReason(code)}</span>
                      <strong>
                        {countFmt.format(n)} 条
                        {rejected > 0 ? ` · ${pctFmt.format(n / rejected)}` : ""}
                      </strong>
                    </div>
                    <div className={styles.reasonTrack} aria-hidden="true">
                      <i style={{ width: `${Math.max(5, (100 * n) / maxReasonCount)}%` }} />
                    </div>
                  </li>
                ))}
              </ul>
            )}
          </div>

          <div className={`${styles.col} ${styles.colBorder}`}>
            <h3 className={styles.subHeading}>最近不合格（已拒绝）数据</h3>
            {recentRejected.length === 0 ? (
              <div className={styles.allPass}>
                <CheckCircle2 size={18} aria-hidden="true" />
                <span>当前无不合格 Episode</span>
              </div>
            ) : (
              <ul className={styles.rejectList}>
                {recentRejected.slice(0, 5).map((item) => {
                  const labels = formatModelQcReasonList(item.reasons);
                  return (
                    <li key={item.data_version_id}>
                      <div className={styles.rejectTitleRow}>
                        <ShieldAlert size={13} aria-hidden="true" className={styles.rejectIcon} />
                        <strong>{item.label}</strong>
                      </div>
                      <Space wrap size={[4, 4]} style={{ marginTop: 4 }}>
                        {labels.length > 0 ? (
                          labels.map((label) => (
                            <Tag key={label} color="error" style={{ marginInlineEnd: 0 }}>
                              {label}
                            </Tag>
                          ))
                        ) : (
                          <Tag color="error" style={{ marginInlineEnd: 0 }}>
                            不合格
                          </Tag>
                        )}
                      </Space>
                      {item.reasoning && (
                        <small className={styles.reasoning}>{item.reasoning}</small>
                      )}
                      <div className={styles.rejectLinks}>
                        {item.task_id && (
                          <Link to={annotationRoutes.task.build({ taskId: item.task_id })}>
                            查看回放
                          </Link>
                        )}
                        <Link to="/model-qc?tab=checked&result=Reject">去处理</Link>
                      </div>
                    </li>
                  );
                })}
              </ul>
            )}
            {rejected > 5 && (
              <Alert
                type="warning"
                showIcon={false}
                style={{ marginTop: 8, padding: "4px 10px", fontSize: 12 }}
                title={
                  <span>
                    另有 {countFmt.format(rejected - 5)} 条不合格数据，
                    <Link to="/model-qc?tab=checked&result=Reject">点击查看全部</Link>
                  </span>
                }
              />
            )}
          </div>
        </div>
      )}
    </section>
  );
}
