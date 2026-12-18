import { useQuery } from "@tanstack/react-query";
import { Button, Space, Typography } from "antd";
import { Camera, Clock3, FileJson2, RadioTower } from "lucide-react";
import { useEffect, useMemo } from "react";
import { Link } from "react-router-dom";
import { useIngestScope } from "../use-ingest-scope";
import { useCapabilities } from "../../../shared/auth/use-capabilities";
import { useScopeQueryRevision } from "../../../shared/api/use-scoped-query";
import {
  formatEffectiveDuration,
  formatStorageSize,
} from "../../../shared/lib/metric-presentation";
import { safeReturnTo } from "../../../shared/routing/route-registry";
import {
  MetricCard,
  PageHeader,
  PageState,
  pageStateForDomainError,
  StatusTag,
} from "../../../shared/ui/index";
import {
  getFormalUploadProcessingStatus,
  getFormalUploadRawMedia,
  getFormalUploadSessionDetail,
  loadFormalUploadDetail,
  resolveFormalUploadAlignedMediaTarget,
  resolveFormalUploadViewerTarget,
  type FormalUploadDetail,
} from "./client";
import {
  diagnosticBounds,
  formatDate,
  problemDescription,
  type ResolvedFormalUploadDetail,
} from "./detail-media-helpers";
import {
  ManifestDiscoveryPanel,
  ProcessingMediaState,
  RawMediaEvidence,
  UploadDiagnostic,
  type RawMediaView,
  type WorkflowMediaView,
} from "./UploadDiagnosticSection";
import { isDomainError } from "../../../shared/api/domain-error";
import styles from "./UploadDetailView.module.css";

const uploadRecordsPath = "/ingest/uploads/records";
const problemDataPath = "/manual/issues";

function PassedUploadDetail({
  detail,
  rawMedia,
  scope,
  workflowMedia,
}: {
  readonly detail: ResolvedFormalUploadDetail;
  readonly scope: NonNullable<ReturnType<typeof useIngestScope>>;
  readonly workflowMedia: WorkflowMediaView;
  readonly rawMedia: RawMediaView;
}) {
  const discovery = detail.manifest.discovery;
  return (
    <section className={styles.passedPage}>
      <PageHeader
        title="上传详情"
        description="数据清单与自动质检结果均来自当前项目和区域的正式运行时接口。"
        breadcrumbs={[
          { key: "uploads", label: "上传记录", to: uploadRecordsPath },
          { key: "detail", label: detail.session.data_package_id },
        ]}
        metadata={
          <Space wrap>
            <StatusTag status={detail.session.status} tone="info" />
            <StatusTag
              status={detail.quality.status}
              label="自动质检通过"
              tone="success"
            />
          </Space>
        }
      />
      <div className={styles.metrics}>
        <MetricCard
          label="数据包大小"
          icon={<FileJson2 />}
          value={formatStorageSize(detail.manifest.total_file_size)}
          description={detail.session.data_package_id}
        />
        <MetricCard
          label="相机"
          icon={<Camera />}
          value={discovery.cameras.length}
          unit="路"
          description="由数据清单自动发现"
        />
        <MetricCard
          label="Topic"
          icon={<RadioTower />}
          value={discovery.topics.length}
          unit="个"
          description="只读采集事实"
        />
        <MetricCard
          label="记录时长"
          icon={<Clock3 />}
          value={formatEffectiveDuration(detail.quality.duration_ns)}
          description={`${formatDate(detail.manifest.time_range.start_time)} 开始`}
        />
      </div>
      <RawMediaEvidence {...rawMedia} />
      <UploadDiagnostic
        detail={detail}
        rawSourceAvailable={Boolean(rawMedia.source)}
        scope={scope}
        workflowMedia={workflowMedia}
        showContextBar={false}
      />
      <div className={styles.passedGrid}>
        <ManifestDiscoveryPanel manifest={detail.manifest} />
        <section
          className={styles.qualityPanel}
          aria-labelledby="quality-result-title"
        >
          <Typography.Title id="quality-result-title" level={2}>
            自动质检
          </Typography.Title>
          <PageState
            state="empty"
            title="未发现需要诊断的异常"
            description="服务端自动质检结果为 PASS；本页不会提供人工改写结论的入口。"
          />
        </section>
      </div>
    </section>
  );
}

function PendingQualityUploadDetail({
  detail,
  rawMedia,
  workflowMedia,
  onRefreshQuality,
}: {
  readonly detail: FormalUploadDetail;
  readonly workflowMedia: WorkflowMediaView;
  readonly onRefreshQuality: () => void;
  readonly rawMedia: RawMediaView;
}) {
  const discovery = detail.manifest.discovery;
  return (
    <section className={styles.passedPage}>
      <PageHeader
        title="上传详情"
        description="上传内容已接收，后台正在处理，质检结果尚未生成。"
        breadcrumbs={[
          { key: "uploads", label: "上传记录", to: uploadRecordsPath },
          { key: "detail", label: detail.session.data_package_id },
        ]}
        metadata={
          <Space wrap>
            <StatusTag status={detail.session.status} tone="info" />
            <StatusTag status="PENDING" label="等待质检结果" tone="info" />
          </Space>
        }
      />
      <div className={styles.metrics}>
        <MetricCard
          label="数据包大小"
          icon={<FileJson2 />}
          value={formatStorageSize(detail.manifest.total_file_size)}
          description={detail.session.data_package_id}
        />
        <MetricCard
          label="相机"
          icon={<Camera />}
          value={discovery.cameras.length}
          unit="路"
          description="由数据清单自动发现"
        />
        <MetricCard
          label="Topic"
          icon={<RadioTower />}
          value={discovery.topics.length}
          unit="个"
          description="只读采集事实"
        />
        <MetricCard
          label="记录开始"
          icon={<Clock3 />}
          value={formatDate(detail.manifest.time_range.start_time)}
          description="等待自动质检计算时长"
        />
      </div>
      <ProcessingMediaState
        session={detail.session}
        workflow={workflowMedia.job}
        mediaTarget={workflowMedia.target}
        viewerTarget={workflowMedia.viewer}
        pending={workflowMedia.pending}
        error={workflowMedia.error}
        onRefresh={workflowMedia.onRefresh}
      />
      <RawMediaEvidence {...rawMedia} />
      <div className={styles.passedGrid}>
        <ManifestDiscoveryPanel manifest={detail.manifest} />
        <section
          className={styles.qualityPanel}
          aria-labelledby="quality-result-title"
        >
          <Typography.Title id="quality-result-title" level={2}>
            自动质检
          </Typography.Title>
          <PageState
            state="empty"
            label="自动质检"
            title="自动质检报告尚未生成"
            description="上传详情已可查看；报告生成后本页会自动刷新。"
            onRetry={onRefreshQuality}
            retryLabel="刷新质检状态"
          />
        </section>
      </div>
    </section>
  );
}

export interface UploadDetailViewProps {
  readonly uploadId: string;
  readonly pathname: string;
  readonly returnTo: string | null;
}

export default function UploadDetailView({
  uploadId,
  pathname,
  returnTo,
}: UploadDetailViewProps) {
  const stableId =
    uploadId.trim() && !["latest", "current"].includes(uploadId)
      ? uploadId
      : null;
  const requestedReturnTo = safeReturnTo(returnTo);
  const problemDataReturnTo =
    requestedReturnTo &&
    new URL(requestedReturnTo, "https://application.invalid").pathname ===
      problemDataPath
      ? requestedReturnTo
      : problemDataPath;
  const problemDataContext =
    pathname.startsWith(`${problemDataPath}/raw-diagnostic/`) ||
    requestedReturnTo === problemDataReturnTo;
  const scopeSnapshot = useIngestScope();
  const scope = useMemo(
    () => (scopeSnapshot ? { ...scopeSnapshot } : null),
    [
      scopeSnapshot?.organizationId,
      scopeSnapshot?.projectId,
      scopeSnapshot?.regionCode,
    ],
  );
  const capabilities = useCapabilities();
  const authorizationRevision = useScopeQueryRevision();
  const canReadQuality = capabilities.has("upload.read");
  const canReadSession = canReadQuality || capabilities.has("role.collector");
  const summary = useQuery({
    queryKey: ["p04-upload-summary", scope?.organizationId, scope?.projectId, scope?.regionCode, stableId, authorizationRevision],
    enabled: Boolean(scope && stableId && canReadSession),
    queryFn: ({ signal }) => getFormalUploadSessionDetail(scope!, stableId!, signal),
    refetchInterval: (query) =>
      query.state.data && !["RAW_COMMITTED", "CANCELLED", "FAILED"].includes(query.state.data.status) ? 3_000 : false,
  });
  const session = summary.isError ? undefined : summary.data;
  const canReadFile = (capability: string) => capabilities.has(capability) ||
    Boolean(session?.dataset_id && capabilities.has(`${capability}/dataset:${session.dataset_id}`));
  const canReadManifest = canReadFile("dataset_version.download_manifest");
  const canReadRaw = canReadFile("dataset_version.download_raw");
  const detail = useQuery<FormalUploadDetail>({
    queryKey: [
      "p04-formal-upload-detail",
      scope?.organizationId,
      authorizationRevision,
      scope?.projectId,
      scope?.regionCode,
      stableId,
    ],
    enabled: Boolean(scope && stableId && canReadSession && session && canReadManifest),
    staleTime: 10_000,
    refetchInterval: (query) =>
      canReadQuality && query.state.data?.quality === null ? 3_000 : false,
    queryFn: ({ signal }) => {
      if (!scope || !stableId) throw new Error("UPLOAD_SCOPE_UNAVAILABLE");
      return loadFormalUploadDetail(scope, stableId, signal, session, canReadQuality);
    },
  });
  const rawMediaSessionId = session?.session_id;
  const rawMedia = useQuery({
    queryKey: [
      "p04-raw-media-source",
      scope?.organizationId,
      authorizationRevision,
      scope?.projectId,
      scope?.regionCode,
      rawMediaSessionId,
    ],
    enabled:
      Boolean(scope) &&
      canReadSession && canReadRaw &&
      session?.status === "RAW_COMMITTED" &&
      Boolean(rawMediaSessionId),
    staleTime: 0,
    queryFn: ({ signal }) => {
      if (!scope || !rawMediaSessionId) {
        throw new Error("UPLOAD_RAW_MEDIA_SCOPE_OR_SESSION_UNAVAILABLE");
      }
      return getFormalUploadRawMedia(scope, rawMediaSessionId, signal);
    },
  });
  const workflowSession = session;
  const workflowId = workflowSession?.workflow?.workflow_id;
  const workflow = useQuery({
    queryKey: [
      "p04-ingest-workflow",
      authorizationRevision,
      scope?.organizationId,
      scope?.projectId,
      scope?.regionCode,
      workflowId,
    ],
    enabled: Boolean(
      scope && workflowSession && workflowId && canReadSession,
    ),
    staleTime: 0,
    queryFn: async ({ signal }) => {
      if (!scope || !workflowSession || !workflowId) {
        throw new Error("UPLOAD_WORKFLOW_SCOPE_OR_SESSION_UNAVAILABLE");
      }
      const job = await getFormalUploadProcessingStatus(
        scope,
        workflowSession,
        signal,
      );
      return {
        job,
        target: resolveFormalUploadAlignedMediaTarget(workflowSession, job),
        viewer: resolveFormalUploadViewerTarget(workflowSession, job),
      };
    },
    refetchInterval: (query) => {
      const status = query.state.data?.job.status;
      return status === "PENDING" || status === "RUNNING" ? 1_000 : false;
    },
  });

  if (!stableId) {
    return (
      <div className={styles.statePage}>
        <PageState
          state="not-found"
          label="上传详情"
          description="请从上传记录打开一个确定的会话 ID。"
          action={<Button href={uploadRecordsPath}>返回上传记录</Button>}
        />
      </div>
    );
  }
  if (!scope) {
    return (
      <div className={styles.statePage}>
        <PageState
          state="feature-unavailable"
          label="上传详情"
          description="请先在顶部选择项目和区域。"
        />
      </div>
    );
  }
  if (capabilities.loading) {
    return (
      <div className={styles.statePage}>
        <PageState state="loading" label="上传详情" layout="workbench" />
      </div>
    );
  }
  if (!canReadSession) {
    return (
      <div className={styles.statePage}>
        <PageState
          state="forbidden"
          label="上传详情"
          description="当前会话没有读取上传记录的 capability。"
        />
      </div>
    );
  }
  const active = session && canReadManifest ? detail : summary;
  if (active.isPending) {
    return (
      <div className={styles.statePage}>
        <PageState state="loading" label="上传详情" layout="workbench" />
      </div>
    );
  }
  if (active.isError) {
    const error = active.error;
    return (
      <div className={styles.statePage}>
        <PageState
          state={pageStateForDomainError(error)}
          label="上传详情"
          description={problemDescription(error)}
          requestId={isDomainError(error) ? error.requestId : null}
          onRetry={() => void active.refetch()}
          retryLabel={
            isDomainError(error) && error.retryable
              ? "按服务端提示重试"
              : "重新加载"
          }
          action={<Button href={uploadRecordsPath}>返回上传记录</Button>}
        />
      </div>
    );
  }

  const workflowMedia: WorkflowMediaView = {
    job: workflow.data?.job,
    target: workflow.data?.target,
    viewer: workflow.data?.viewer,
    pending: Boolean(workflowId) && workflow.isPending,
    error: workflow.error,
    onRefresh: () => void workflow.refetch(),
  };
  const rawMediaView = {
    authorizeDownload: (signal: AbortSignal) => {
      if (!scope || !rawMediaSessionId || !canReadRaw) throw new Error("当前会话没有原始文件下载权限。");
      return getFormalUploadRawMedia(scope, rawMediaSessionId, signal);
    },
    source: canReadRaw ? rawMedia.data : undefined,
    pending: canReadRaw && rawMedia.isFetching,
    error: canReadRaw ? rawMedia.error : null,
    onRefresh: () => void rawMedia.refetch(),
  };

  if (!session) return null;
  if (!canReadManifest || !canReadQuality || !detail.data) {
    return (
      <div className={styles.page}>
        <PageHeader title="上传详情" breadcrumbs={[
          { key: "uploads", label: "上传记录", to: uploadRecordsPath },
          { key: "detail", label: session.data_package_id },
        ]} metadata={<StatusTag status={session.status} tone="info" />} />
        <MetricCard label="数据包大小" value={formatStorageSize(session.expected_size)} description={session.data_package_id} />
        {workflow.data && <p role="status">处理结果：{workflow.data.job.status} · {workflow.data.job.stage} {workflow.data.job.error_code}</p>}
        {workflow.isError && <p role="alert">{problemDescription(workflow.error)}</p>}
        {canReadManifest && detail.data && <ManifestDiscoveryPanel manifest={detail.data.manifest} />}
        <RawMediaEvidence {...rawMediaView} />
      </div>
    );
  }

  if (detail.data.quality === null) {
    return (
      <div className={styles.page}>
        <PendingQualityUploadDetail
          detail={detail.data}
          workflowMedia={workflowMedia}
          rawMedia={rawMediaView}
          onRefreshQuality={() => void detail.refetch()}
        />
      </div>
    );
  }

  const resolvedDetail: ResolvedFormalUploadDetail = {
    ...detail.data,
    quality: detail.data.quality,
  };

  return (
    <div className={styles.page}>
      {resolvedDetail.quality.status === "PASS" ? (
        <PassedUploadDetail
          detail={resolvedDetail}
          scope={scope}
          workflowMedia={workflowMedia}
          rawMedia={rawMediaView}
        />
      ) : (
        <>
          <RawMediaEvidence {...rawMediaView} />
          <UploadDiagnostic
            detail={resolvedDetail}
            rawSourceAvailable={Boolean(rawMediaView.source)}
            scope={scope}
            workflowMedia={workflowMedia}
            returnTo={problemDataReturnTo}
            problemDataContext={problemDataContext}
          />
        </>
      )}
    </div>
  );
}
