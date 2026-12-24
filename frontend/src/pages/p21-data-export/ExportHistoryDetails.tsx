import { useState } from "react";
import { Button, Space, Tag, Typography, message } from "antd";
import { FolderOpen } from "lucide-react";
import { openDownloadFolder } from "../../shared/lib/open-download-folder";
import { formatMediaDuration } from "../../shared/lib/metric-presentation";
import {
  decodedFileName,
  readableFallback,
  ResourceLabel,
} from "../../shared/lib/resource-labels";
import type { Scope } from "../../shared/scope/model";
import type {
  ExportItem,
  ExportRecord,
} from "../../features/exports/export-history";
export function ExportContents({
  items,
  raw,
  scope,
}: {
  items: ExportItem[];
  raw?: boolean;
  scope: Scope;
}) {
  const [open, setOpen] = useState(false);
  const [limit, setLimit] = useState(25);
  const datasets = [...new Set(items.map((item) => item.datasetId))];
  const batches = [
    ...new Set(items.flatMap((item) => item.batches ?? [])),
  ].sort((a, b) => a - b);
  return (
    <div style={{ minWidth: 0, overflowWrap: "anywhere" }}>
      <span>数据集 · </span>
      {datasets.slice(0, 3).map((id, index) => (
        <span key={id}>
          {index > 0 && "、"}
          <ResourceLabel kind="dataset" id={id} scope={scope} fallback={id} />
        </span>
      ))}
      {datasets.length > 3 && ` 等 ${datasets.length} 个`}
      {batches.length > 0 && (
        <span>
          {" "}
          · 上传批次 {batches.slice(0, 8).join("、")}
          {batches.length > 8 && ` 等 ${batches.length} 个`}
        </span>
      )}
      <details onToggle={(event) => setOpen(event.currentTarget.open)}>
        <summary style={{ cursor: "pointer" }}>
          {raw ? "查看原始批次明细" : "查看 Episode 明细"}（{items.length}）
        </summary>
        {open && (
          <>
            <ul>
              {items.slice(0, limit).map((item) => (
                <li
                  key={JSON.stringify([item.datasetId, item.id, item.version])}
                >
                  {raw ? (
                    item.id
                  ) : (
                    <ResourceLabel
                      kind="episode"
                      id={item.id}
                      datasetId={item.datasetId}
                      fallback={
                        readableFallback("episode", item.id) === "Episode"
                          ? item.id
                          : undefined
                      }
                      scope={scope}
                    />
                  )}
                  {" · "}
                  <ResourceLabel
                    kind="dataset"
                    id={item.datasetId}
                    fallback={item.datasetId}
                    scope={scope}
                  />
                  {item.version !== undefined && ` · 数据 v${item.version}`}
                  {item.frames !== undefined && ` · ${formatMediaDuration({ frameCount: item.frames })}`}
                  {item.sourceFormat && ` · ${item.sourceFormat.toUpperCase()}`}
                  {item.episodes !== undefined &&
                    ` · ${item.episodes} 条 Episode`}
                  {item.files !== undefined && ` · ${item.files} 个文件`}
                  {item.batches?.length
                    ? ` · 上传批次 ${item.batches.join("、")}`
                    : null}
                  {item.taskId && (
                    <>
                      {" "}
                      · 采集任务{" "}
                      <ResourceLabel
                        kind="collection_task"
                        id={item.taskId}
                        fallback={item.taskId}
                        scope={scope}
                      />
                    </>
                  )}
                  {item.annotationRevision !== undefined &&
                    ` · 标注 v${item.annotationRevision}`}
                </li>
              ))}
            </ul>
            {items.length > limit && (
              <Button size="small" onClick={() => setLimit(limit + 50)}>
                查看更多明细
              </Button>
            )}
          </>
        )}
      </details>
    </div>
  );
}

export interface JobOssExportEntry {
  oss_uri: string;
  filename: string;
  exported_at: string;
}

export function JobOssPaths({
  ossExports = [],
  artifactOssUri,
}: {
  ossExports?: readonly JobOssExportEntry[];
  artifactOssUri?: string | null;
}) {
  const exportedUris = new Set(ossExports.map((item) => item.oss_uri));
  const showArtifact = Boolean(artifactOssUri && !exportedUris.has(artifactOssUri));
  if (!ossExports.length && !showArtifact) return null;
  return (
    <div
      style={{
        display: "grid",
        gap: 4,
        margin: "4px 0",
        padding: "6px 8px",
        borderRadius: 6,
        background: "var(--hc-color-surface-subtle, #f8fafc)",
        border: "1px solid var(--hc-color-border-subtle, #e2e8f0)",
        fontSize: 12,
        minWidth: 0,
      }}
    >
      {ossExports.map((item) => (
        <div
          key={item.oss_uri}
          style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 6, minWidth: 0 }}
        >
          <Tag color="blue" style={{ marginInlineEnd: 0 }}>持久化 OSS</Tag>
          <time dateTime={item.exported_at} style={{ color: "var(--hc-color-text-secondary, #64748b)" }}>
            {new Date(item.exported_at).toLocaleString("zh-CN")}
          </time>
          <code style={{ fontFamily: "ui-monospace, SFMono-Regular, Menlo, monospace", fontSize: 11, overflowWrap: "anywhere", wordBreak: "break-all" }}>
            {item.oss_uri}
          </code>
          <Typography.Text
            copyable={{ text: item.oss_uri, tooltips: ["复制 OSS 地址", "已复制"] }}
          >
            OSS 地址
          </Typography.Text>
        </div>
      ))}
      {showArtifact && artifactOssUri ? (
        <div style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 6, minWidth: 0 }}>
          <Tag style={{ marginInlineEnd: 0 }}>归档 OSS</Tag>
          <code style={{ fontFamily: "ui-monospace, SFMono-Regular, Menlo, monospace", fontSize: 11, overflowWrap: "anywhere", wordBreak: "break-all" }}>
            {artifactOssUri}
          </code>
          <Typography.Text
            copyable={{ text: artifactOssUri, tooltips: ["复制归档 OSS 路径", "已复制"] }}
          >
            归档路径
          </Typography.Text>
        </div>
      ) : null}
    </div>
  );
}

export function ExportReceipt({
  record,
  scope,
  showContents = true,
}: {
  record: ExportRecord;
  scope: Scope;
  showContents?: boolean;
}) {
  const { uri, created, items, filename, format, selectedBatches } = record;
  const raw = record.source === "raw";
  const resolvedFilename = filename ?? (uri && decodedFileName(uri));
  return (
    <div style={{ minWidth: 0, overflowWrap: "anywhere" }}>
      {showContents && items && (
        <strong>
          {format} · {items.length} {raw ? "个原始批次" : "条 Episode"}
        </strong>
      )}
      <div>
        <Space wrap size="small">
          <time dateTime={new Date(created).toISOString()}>
            {new Date(created).toLocaleString("zh-CN")}
          </time>
          <span title={uri}>{resolvedFilename}</span>
          {uri ? (
            <>
              <code
                style={{
                  fontFamily: "ui-monospace, SFMono-Regular, Menlo, monospace",
                  fontSize: 11,
                  overflowWrap: "anywhere",
                  wordBreak: "break-all",
                }}
              >
                {uri}
              </code>
              <Typography.Text
                copyable={{ text: uri, tooltips: ["复制 OSS 地址", "已复制"] }}
              >
                OSS 地址
              </Typography.Text>
            </>
          ) : (
            <>
              <span>下载 ZIP</span>
              <Button
                type="link"
                size="small"
                style={{ paddingInline: 0 }}
                icon={<FolderOpen size={13} aria-hidden="true" />}
                onClick={() => {
                  void openDownloadFolder(resolvedFilename || undefined).then((result) => {
                    if (!result.opened) message.info(result.hint);
                  });
                }}
              >
                打开文件夹
              </Button>
            </>
          )}
        </Space>
      </div>
      {selectedBatches?.length ? (
        <div>筛选批次 · {selectedBatches.join("、")}</div>
      ) : null}
      {showContents && items && <ExportContents items={items} raw={raw} scope={scope} />}
    </div>
  );
}
