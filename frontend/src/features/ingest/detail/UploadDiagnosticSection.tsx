import { useFileDownload } from "../../../shared/lib/use-file-download";
import { useQuery } from "@tanstack/react-query";
import { Button, Space, Typography } from "antd";
import { ArrowLeft } from "lucide-react";
import { useEffect, useMemo } from "react";
import type { RuntimeManifestDiscoveryProjection } from "../../viewer/model/playback/raw-diagnostic-adapter";
import { Link } from "react-router-dom";
import type { useIngestScope } from "../use-ingest-scope";
import {
  createPlaybackClock,
  RawDiagnosticWorkbench,
} from "../../viewer/index";
import { useScopeQueryRevision } from "../../../shared/api/use-scoped-query";
import { loadUploadLogicalPreview } from "./logical-preview";
import {
  formatEffectiveDuration,
  formatStorageSize,
} from "../../../shared/lib/metric-presentation";
import { routes as datasetRoutes } from "../../datasets/model/routing";
import { annotationRoutes } from "../../annotation/routing";
import {
  PageState,
  pageStateForDomainError,
  StatusTag,
} from "../../../shared/ui/index";
import type {
  FormalUploadProcessingStatus,
  FormalQcReport,
  FormalUploadDetail,
  FormalUploadAlignedMediaTarget,
  FormalUploadViewerTarget,
  FormalRawMediaSource,
} from "./client";
import {
  diagnosticBounds,
  diagnosticFindings,
  diagnosticTracks,
  formatDate,
  problemDescription,
  rawCameraStreams,
  statusTone,
  type ResolvedFormalUploadDetail,
} from "./detail-media-helpers";
import styles from "./UploadDetailView.module.css";

const problemDataPath = "/manual/issues";

function BoundaryTrimSummary({
  quality,
}: {
  readonly quality: FormalQcReport;
}) {
  const boundaries = quality.findings.filter(
    (finding) =>
      finding.code === "QC_LEADING_IDLE" || finding.code === "QC_TRAILING_IDLE",
  );
  if (!boundaries.length) return null;
  const start = Math.max(
    quality.start_ns,
    ...boundaries
      .filter((finding) => finding.code === "QC_LEADING_IDLE")
      .map((finding) => finding.end_ns),
  );
  const end = Math.min(
    quality.end_ns,
    ...boundaries
      .filter((finding) => finding.code === "QC_TRAILING_IDLE")
      .map((finding) => finding.start_ns),
  );
  const elapsed = (value: number) =>
    ((value - quality.start_ns) / 1_000_000_000).toFixed(3);
  return (
    <section className={styles.qualityPanel} aria-label="头尾裁剪标注">
      <Typography.Title level={3}>头尾等待段：正常操作</Typography.Title>
      <p>
        {end > start
          ? `共同有效区间：${elapsed(start)}–${elapsed(end)} 秒（相对录制开始）。转换时同步裁剪所有数据通道和视频，并重新从第 0 帧计数。`
          : "各通道没有共同有效区间，需人工判断后再转换。"}
      </p>
      <p>
        原始文件完整保留。中间缺帧在时间轴单独标记，需人工判断，不自动剪掉。
      </p>
    </section>
  );
}

export function ProcessingMediaState({
  session,
  workflow,
  mediaTarget,
  viewerTarget,
  pending,
  error,
  onRefresh,
}: {
  readonly session: FormalUploadDetail["session"];
  readonly workflow: FormalUploadProcessingStatus | undefined;
  readonly mediaTarget: FormalUploadAlignedMediaTarget | null | undefined;
  readonly viewerTarget: FormalUploadViewerTarget | null | undefined;
  readonly pending: boolean;
  readonly error: unknown;
  readonly onRefresh: () => void;
}) {
  if (!session.workflow) {
    return (
      <div className={styles.processingState} role="alert">
        已提交上传缺少持久化处理工作流，无法生成 canonical media。
      </div>
    );
  }
  if (error) {
    return (
      <div className={styles.processingState} role="alert">
        <span>{problemDescription(error)}</span>
        <Button type="default" onClick={onRefresh}>
          重新读取处理状态
        </Button>
      </div>
    );
  }
  if (pending || !workflow) {
    return (
      <output className={styles.processingState} aria-live="polite">
        正在读取上传处理状态…
      </output>
    );
  }
  if (mediaTarget || workflow.episode) {
    const viewerPath = viewerTarget
      ? datasetRoutes.episodeViewer.build({
          datasetId: viewerTarget.datasetId,
          versionId: viewerTarget.versionId,
          episodeId: viewerTarget.episodeId,
        })
      : null;
    return (
      <div className={styles.processingState} role="status" aria-live="polite">
        <span>
          {workflow.episode
            ? `处理完成 · ${workflow.episode.frame_count} 帧 · ${workflow.episode.fps} Hz`
            : `Canonical MP4 与 Lance 引用已提交 · 数据集版本 ${mediaTarget!.datasetVersion}`}
        </span>
        {viewerPath ? (
          <Link className={styles.viewerLink} to={viewerPath}>
            打开完整数据视图
          </Link>
        ) : null}
        <Link
          className={styles.viewerLink}
          to={annotationRoutes.task.build({
            taskId:
              workflow.episode?.annotation_task_id ??
              mediaTarget!.annotationTaskId,
          })}
        >
          打开标注任务
        </Link>
      </div>
    );
  }
  if (workflow.status === "PENDING" || workflow.status === "RUNNING") {
    return (
      <output className={styles.processingState} aria-live="polite">
        后台处理中 · {workflow.stage} · 第 {workflow.attempt} 次尝试
      </output>
    );
  }
  return (
    <div className={styles.processingState} role="alert">
      <span>
        处理结果：{workflow.status}
        {workflow.error_code ? ` · 问题代码 ${workflow.error_code}` : ""}
      </span>
      <Button type="default" onClick={onRefresh}>
        刷新处理状态
      </Button>
    </div>
  );
}

export interface RawMediaView {
  readonly source: FormalRawMediaSource | undefined;
  readonly pending: boolean;
  readonly error: unknown;
  readonly onRefresh: () => void;
  readonly authorizeDownload: (signal: AbortSignal) => Promise<FormalRawMediaSource>;
}

export function RawMediaEvidence({
  source,
  pending,
  error,
  onRefresh,
  authorizeDownload,
}: RawMediaView) {
  const download = useFileDownload(source?.sha256 ?? "");
  if (!source && !pending && !error) return null;
  const extension = source?.format === "MCAP" ? "mcap"
    : ({ "application/zip": "zip", "application/x-tar": "tar", "application/gzip": "tar.gz" } as Record<string, string>)[source?.media_type ?? ""] ?? "bundle";
  return (
    <section
      className={styles.rawSource}
      aria-labelledby="raw-media-source-title"
    >
      <div>
        <span>RAW EVIDENCE</span>
        <h2 id="raw-media-source-title">原始 MCAP 证据源</h2>
      </div>
      {pending ? (
        <output aria-live="polite">正在取得受权 Raw 源…</output>
      ) : null}
      {error ? (
        <div className={styles.rawSourceError} role="alert">
          <span>{problemDescription(error)}</span>
          <Button type="default" onClick={onRefresh}>
            重新获取受权链接
          </Button>
        </div>
      ) : null}
      {source ? (
        <div className={styles.rawSourceAction}>
          <span>
            已授权 · {formatStorageSize(source.byte_length)} · 至
            {formatDate(source.expires_at)} 有效
          </span>
          <Button className={styles.rawSourceLink} loading={Boolean(download.pending)}
            onClick={() => void download.save(`raw-${source.sha256.slice(0, 12)}.${extension}`,
              async (signal) => {
                const fresh = await authorizeDownload(signal);
                return { url: fresh.download_url, size_bytes: fresh.byte_length };
              })}>
            {source.format === "MCAP" ? "下载 Raw MCAP" : "下载原始采集包"}
          </Button>
          {download.error && <span role="alert">{download.error.message}</span>}
          <Button type="text" onClick={onRefresh}>
            刷新链接
          </Button>
        </div>
      ) : null}
    </section>
  );
}

export interface WorkflowMediaView {
  readonly job: FormalUploadProcessingStatus | undefined;
  readonly target: FormalUploadAlignedMediaTarget | null | undefined;
  readonly viewer: FormalUploadViewerTarget | null | undefined;
  readonly pending: boolean;
  readonly error: unknown;
  readonly onRefresh: () => void;
}

export function UploadDiagnostic({
  detail,
  rawSourceAvailable,
  scope,
  workflowMedia,
  returnTo = problemDataPath,
  problemDataContext = false,
  showContextBar = true,
}: {
  readonly detail: ResolvedFormalUploadDetail;
  readonly rawSourceAvailable: boolean;
  readonly scope: NonNullable<ReturnType<typeof useIngestScope>>;
  readonly workflowMedia: WorkflowMediaView;
  readonly returnTo?: string;
  readonly problemDataContext?: boolean;
  readonly showContextBar?: boolean;
}) {
  const authorizationRevision = useScopeQueryRevision();
  const logical = useQuery({
    queryKey: [
      "ingest",
      "logical-preview",
      scope,
      workflowMedia.job,
      authorizationRevision,
    ],
    enabled: Boolean(workflowMedia.job?.episode),
    queryFn: ({ signal }) =>
      loadUploadLogicalPreview(scope, workflowMedia.job!, signal),
    staleTime: 0,
    retry: false,
  });
  const bounds = useMemo(
    () => diagnosticBounds(detail.quality),
    [detail.quality.end_ns, detail.quality.start_ns],
  );
  const clock = useMemo(() => createPlaybackClock(bounds), [bounds]);
  useEffect(() => () => clock.dispose(), [clock]);

  const manifest = detail.manifest
    .discovery as RuntimeManifestDiscoveryProjection;
  const findings = useMemo(
    () => diagnosticFindings(detail.quality),
    [detail.quality],
  );
  const tracks = useMemo(
    () => diagnosticTracks(detail.quality),
    [detail.quality],
  );
  const mediaStreamsByTopic = useMemo(
    () =>
      rawCameraStreams(
        manifest,
        clock,
        rawSourceAvailable,
        detail,
        scope,
        workflowMedia.job,
        workflowMedia.target,
        logical.isError ? [] : logical.data?.streams,
      ),
    [
      clock,
      detail,
      manifest,
      rawSourceAvailable,
      scope,
      workflowMedia.job,
      workflowMedia.target,
      logical.data,
      logical.isError,
    ],
  );

  return (
    <>
      {showContextBar ? (
        <div className={styles.contextBar}>
          <Link to={returnTo}>
            <ArrowLeft aria-hidden="true" size={16} />
            返回问题数据
          </Link>
          <Space wrap>
            <StatusTag
              status={detail.session.status}
              label={`上传：${detail.session.status}`}
              tone="info"
            />
            <StatusTag
              status={detail.quality.status}
              label={`自动质检：${detail.quality.status}`}
              tone={statusTone(detail.quality.status)}
            />
          </Space>
        </div>
      ) : null}
      <ProcessingMediaState
        session={detail.session}
        workflow={workflowMedia.job}
        mediaTarget={workflowMedia.target}
        viewerTarget={workflowMedia.viewer}
        pending={workflowMedia.pending}
        error={workflowMedia.error}
        onRefresh={workflowMedia.onRefresh}
      />
      <BoundaryTrimSummary quality={detail.quality} />
      {logical.isError ? (
        <PageState
          state={pageStateForDomainError(logical.error)}
          label="固定数据预览"
          description={problemDescription(logical.error)}
          onRetry={() => void logical.refetch()}
        />
      ) : null}
      <RawDiagnosticWorkbench
        id={`upload-diagnostic:${detail.session.session_id ?? detail.session.rollout_id}`}
        title="Raw 诊断"
        description={
          problemDataContext
            ? "问题数据 / 自动质检异常 / Raw 证据诊断"
            : "采集记录 / 数据包诊断 / 自动质检证据"
        }
        clock={clock}
        manifest={manifest}
        mediaStreamsByTopic={mediaStreamsByTopic}
        collectionItems={[
          {
            id: detail.session.data_package_id,
            label: detail.session.data_package_id,
            description: `机器人 ${detail.manifest.identifiers.robot_id}`,
            status: `自动质检 ${detail.quality.status}`,
            statusTone:
              detail.quality.status === "PASS"
                ? "success"
                : detail.quality.status === "RISK"
                  ? "warning"
                  : "error",
            facts: [
              {
                label: "开始",
                value: formatDate(detail.manifest.time_range.start_time),
              },
              {
                label: "结束",
                value: formatDate(detail.manifest.time_range.end_time),
              },
              {
                label: "时长",
                value: formatEffectiveDuration(detail.quality.duration_ns),
              },
              { label: "相机", value: `${manifest.cameras.length} 路` },
              { label: "来源", value: "数据清单" },
            ],
          },
        ]}
        selectedCollectionItemId={detail.session.data_package_id}
        findings={findings}
        signalTracks={tracks}
        commands={{
          preserveEvidence: {
            invoke:
              typeof navigator !== "undefined" && navigator.clipboard
                ? () => navigator.clipboard.writeText(window.location.href)
                : undefined,
            disabledReason:
              typeof navigator !== "undefined" && navigator.clipboard
                ? undefined
                : "当前浏览器不允许复制页面证据链接。",
          },
        }}
      />
    </>
  );
}

export function ManifestDiscoveryPanel({
  manifest,
}: {
  readonly manifest: FormalUploadDetail["manifest"];
}) {
  const discovery = manifest.discovery;
  return (
    <section
      className={styles.factPanel}
      aria-labelledby="manifest-facts-title"
    >
      <header>
        <Typography.Title id="manifest-facts-title" level={2}>
          数据清单发现
        </Typography.Title>
        <span>只读</span>
      </header>
      {discovery.cameras.length ? (
        <ul className={styles.discoveryList}>
          {discovery.cameras.map((camera) => (
            <li key={`${camera.camera_id}:${camera.topic}`}>
              <strong>{camera.camera_id}</strong>
              <code title={camera.topic}>{camera.topic}</code>
              <span>{camera.encoding ?? "编码未声明"}</span>
            </li>
          ))}
        </ul>
      ) : (
        <PageState
          state="empty"
          title="数据清单未声明相机"
          description="这是有效的 0 相机发现结果；Topic 清单仍按原始事实保留。"
        />
      )}
      <details className={styles.topicDetails}>
        <summary>查看 {discovery.topics.length} 个 Topic</summary>
        <ul>
          {discovery.topics.map((topic) => (
            <li key={topic.name}>
              <code>{topic.name}</code>
              <span>{topic.required ? "必需" : "可选"}</span>
            </li>
          ))}
        </ul>
      </details>
    </section>
  );
}
