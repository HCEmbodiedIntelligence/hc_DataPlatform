import { Alert, Button, Modal, Space, Table, Tag } from "antd";
import { Copy, Download } from "lucide-react";
import { useState } from "react";
import styles from "../../features/quality/EpisodeWorkspace.module.css";
import type { BatchHealthReport } from "../../features/quality/model-qc-api";

export function QcReportModal({
  open,
  report,
  onClose,
}: Readonly<{
  open: boolean;
  report: BatchHealthReport | null;
  onClose: () => void;
}>) {
  const [copied, setCopied] = useState(false);

  if (!report) {
    return null;
  }

  const copyMarkdown = async () => {
    try {
      await navigator.clipboard.writeText(report.markdown);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      setCopied(false);
    }
  };

  const downloadMarkdown = () => {
    const blob = new Blob([report.markdown], { type: "text/markdown;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = "model-qc-batch-report.md";
    link.click();
    URL.revokeObjectURL(url);
  };

  return (
    <Modal
      open={open}
      title="批次质检体检报告"
      width={760}
      onCancel={onClose}
      footer={
        <Space>
          <Button
            icon={<Copy size={14} aria-hidden="true" />}
            onClick={() => void copyMarkdown()}
          >
            {copied ? "已复制 Markdown" : "复制 Markdown"}
          </Button>
          <Button
            icon={<Download size={14} aria-hidden="true" />}
            onClick={downloadMarkdown}
          >
            下载 Markdown
          </Button>
          <Button type="primary" onClick={onClose}>
            关闭
          </Button>
        </Space>
      }
    >
      <div className={styles.kpiGrid}>
        <div className={styles.kpiCard}>
          <span>总回合数</span>
          <strong>{report.total_episodes}</strong>
        </div>
        <div className={styles.kpiCard}>
          <span>A-Standard</span>
          <strong>{report.tier_counts["A-Standard"] ?? 0}</strong>
        </div>
        <div className={styles.kpiCard}>
          <span>A-Recovery</span>
          <strong>
            {report.tier_counts["A-Recovery"] ?? 0}{" "}
            <small>({Math.round(report.recovery_ratio * 100)}%)</small>
          </strong>
        </div>
        <div className={styles.kpiCard}>
          <span>Reject / Review</span>
          <strong>
            {report.tier_counts["Reject"] ?? 0} / {report.tier_counts["Review"] ?? 0}
          </strong>
        </div>
      </div>

      {report.recovery_warning && (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 12 }}
          title={report.recovery_warning}
        />
      )}

      {report.top_reject_reasons.length > 0 && (
        <div className={styles.reportSection}>
          <h4>Reject 主要原因</h4>
          <Space wrap>
            {report.top_reject_reasons.map((item) => (
              <Tag key={item.reason} color="error">
                {item.reason} · {item.count}
              </Tag>
            ))}
          </Space>
        </div>
      )}

      {report.static_joints.length > 0 && (
        <div className={styles.reportSection}>
          <h4>零方差死轴预警</h4>
          <Table
            size="small"
            rowKey="index"
            pagination={false}
            dataSource={[...report.static_joints]}
            columns={[
              { title: "索引", dataIndex: "index", key: "index", width: 80 },
              { title: "关节名称", dataIndex: "name", key: "name" },
              {
                title: "标准差 (rad)",
                dataIndex: "std_rad",
                key: "std_rad",
                render: (v: number) => v.toExponential(2),
              },
            ]}
          />
        </div>
      )}

      {report.object_cluster_distribution.length > 0 && (
        <div className={styles.reportSection}>
          <h4>SKU / 物体簇分布</h4>
          <Space wrap>
            {report.object_cluster_distribution.map((item) => (
              <Tag
                key={item.cluster}
                color={item.is_long_tail ? "gold" : "blue"}
              >
                {item.cluster}: {item.count} ({Math.round(item.ratio * 100)}%)
                {item.is_long_tail ? " · 长尾" : ""}
              </Tag>
            ))}
          </Space>
        </div>
      )}

      <div className={styles.reportSection}>
        <h4>Markdown 报告原文</h4>
        <pre className={styles.reportMarkdown}>{report.markdown}</pre>
      </div>
    </Modal>
  );
}
