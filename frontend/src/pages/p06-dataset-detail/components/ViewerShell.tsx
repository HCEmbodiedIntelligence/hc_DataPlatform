import { DiscardReportedPackage } from "../../../features/cleaning/DiscardReportedPackage";
import type { ManualIssueListItem } from "../../../entities/manual-issue";
import { manualIssuesQueryCodec } from "../../../features/cleaning/routing";
import { useManualIssue, useManualIssues } from "../../../features/cleaning/api";
import { DataTraceLink } from "../../../features/datasets/components/DataTraceLink";
import { ResourceLabel } from "../../../shared/lib/resource-labels";
import { describeEpisodeRobotPreview } from "../../../features/datasets/episodes/robot-preview-provenance";
import { useEffect, useMemo, useRef, useState } from "react";
import { Alert, Button, Card, Drawer, Tooltip, Typography } from "antd";
import { ArrowLeft, Check, Copy, Database, FolderOpen } from "lucide-react";
import { useNavigate, useParams, useSearchParams } from "react-router-dom";
import { isDatasetId, type DatasetId } from "../../../entities/dataset";
import {
  isDatasetVersionId,
  type DatasetVersionId,
} from "../../../entities/dataset-version";
import { isEpisodeId, type EpisodeId } from "../../../entities/episode";
import {
  SynchronizedEpisodeWorkbench,
  CameraViewToolbar,
  formatCameraDisplayName,
  isDepthStream,
  selectCameraStreams,
  usePlaybackClock,
} from "../../../features/viewer";
import { useViewerEpisodeQuery } from "../../../features/datasets/api";
import { RegionState } from "../../../features/datasets/components/RegionState";
import { datasetRegionStateForError } from "../../../features/datasets/components/error-state";
import { routes } from "../../../features/datasets/model/routing";
import { useCapabilities } from "../../../shared/auth/use-capabilities";
import { useShellStore } from "../../../shared/scope/shell-store";
import { PageState } from "../../../shared/ui";
import { useLogicalRobotScene } from "../../../features/datasets/episodes/hooks/use-logical-robot-scene";
import { assetEpisodeViewerQueryCodec } from "../model/query-codec";
import { EpisodeDetailPanel } from "./EpisodeDetailPanel";
import { reviewDataReference } from "../../../features/datasets/episodes/data-reviews";
import { selectRobotActionStream } from "../../../features/viewer/model/streams/robot-action-stream";
import { selectEpisodeJointStream } from "../../../features/datasets/episodes/logical-viewer";
import { useLogicalViewer } from "../../../features/datasets/episodes/hooks/use-logical-viewer";
import { useEpisodeAnnotations } from "../model/use-episode-annotations";
import { EpisodeTagSummary } from "./EpisodeTagSummary";
import styles from "../styles.module.css";

const invalidDataset = "dataset_invalid" as DatasetId;
const invalidVersion = "version_invalid" as DatasetVersionId;
const invalidEpisode = "episode_invalid" as EpisodeId;

function decimalSecondsToNs(value: string): string | null {
  if (!/^(0|[1-9][0-9]*)(\.[0-9]{1,9})?$/.test(value)) return null;
  const [seconds = "0", fraction = ""] = value.split(".");
  return (
    BigInt(seconds) * 1_000_000_000n +
    BigInt(fraction.padEnd(9, "0") || "0")
  ).toString();
}

export function EpisodeViewerShell() {
  const raw = useParams();
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const search = assetEpisodeViewerQueryCodec.parse(params);
  const capabilities = useCapabilities();
  const scope = useShellStore((state) => state.scope);
  const valid =
    isDatasetId(raw.datasetId) &&
    isDatasetVersionId(raw.versionId) &&
    isEpisodeId(raw.episodeId);
  const datasetId = valid ? (raw.datasetId as DatasetId) : invalidDataset;
  const versionId = valid
    ? (raw.versionId as DatasetVersionId)
    : invalidVersion;
  const episodeId = valid ? (raw.episodeId as EpisodeId) : invalidEpisode;
  const query = useViewerEpisodeQuery(
    datasetId,
    versionId,
    episodeId,
    valid && capabilities.has("episode.read"),
  );
  const [dataInfoOpen, setDataInfoOpen] = useState(false);
  const [dataInfoTab, setDataInfoTab] = useState("playback");
  const [cameraView, setCameraView] = useState("__all__");
  const [showDepth, setShowDepth] = useState(false);

  const revision = query.data?.revision;
  const reviewTarget = useMemo(() => {
    try {
      return {
        data: reviewDataReference(
          revision?.streams.flatMap((stream) =>
            stream.package_binding ? [stream.package_binding.data] : [],
          ) ?? [],
        ),
        error: null,
      };
    } catch (error) {
      return {
        data: null,
        error: error instanceof Error ? error.message : "数据版本绑定异常。",
      };
    }
  }, [revision]);
  const startNs = revision?.started_at_ns ?? "0";
  const endNs = revision
    ? (BigInt(revision.started_at_ns) + BigInt(revision.duration_ns)).toString()
    : "1";
  const clock = usePlaybackClock(
    startNs,
    BigInt(endNs) > BigInt(startNs) ? endNs : (BigInt(startNs) + 1n).toString(),
    `${datasetId}:${versionId}:${episodeId}`,
  );
  useEffect(() => {
    if (!search.t) return;
    const value = decimalSecondsToNs(search.t);
    if (value !== null) clock.seek(value);
  }, [clock, search.t]);
  const canReadReports = valid && capabilities.has("manual_issue.read");
  const reported = useManualIssue(search.issueId, canReadReports && !!search.issueId);
  const episodeReports = useManualIssues({
    ...manualIssuesQueryCodec.parse(""), datasetId, versionId, episodeId, limit: 100,
  }, canReadReports && !search.issueId);
  const matchesRevision = (issue: Pick<ManualIssueListItem, "source" | "scope">) =>
    canReadReports && !!scope && issue.scope.organizationId === scope.organizationId &&
    issue.scope.projectId === scope.projectId && issue.scope.regionCode === scope.regionCode &&
    !!revision && issue.source.episodeId === episodeId && issue.source.datasetId === datasetId &&
    issue.source.versionId === versionId && issue.source.revisionId === revision.revision_id &&
    BigInt(issue.source.startNs) >= BigInt(startNs) && BigInt(issue.source.endNs) <= BigInt(endNs);
  const selectedIssue = search.issueId && reported.data && matchesRevision(reported.data) ? reported.data : undefined;
  const visibleReports = search.issueId ? (selectedIssue ? [selectedIssue] : []) :
    (episodeReports.data?.items ?? []).filter(matchesRevision);
  const focused = useRef<{clock: typeof clock; id: string} | null>(null);
  useEffect(() => {
    if (!selectedIssue) { focused.current = null; return; }
    if (focused.current?.clock === clock && focused.current.id === selectedIssue.id) return;
    clock.seek(selectedIssue.source.startNs);
    focused.current = {clock, id: selectedIssue.id};
  }, [clock, selectedIssue]);
  const issueTrack = visibleReports.length ? [{
    id: "reported-issue", label: "上报问题",
    segments: visibleReports.map(issue => ({id: issue.id, label: issue.note || "上报问题",
      startNs: issue.source.startNs, endNs: issue.source.endNs,
      tone: "issue" as const, activatePlayback: true})),
  }] : [];
  const elapsed = (value: string) => (Number(BigInt(value) - BigInt(startNs)) / 1e9).toFixed(3);
  const annotations = useEpisodeAnnotations({
    scope,
    data: reviewTarget.data,
    canRead:
      valid &&
      capabilities.has("episode.read") &&
      capabilities.has("dataset_version.read"),
    canReadAnnotations: capabilities.has("annotation_task.read"),
    startNs,
    endNs,
  });

  const logical = useLogicalViewer(
    revision,
    query.data?.bootstrap.snapshotToken,
    capabilities.has("episode.read"),
  );
  const streams = logical.streams;
  const cameras = useMemo(
    () =>
      streams.filter(
        (stream) => stream.modality === "rgb" || stream.modality === "depth",
      ),
    [streams],
  );
  const hasDepthCameras = useMemo(
    () => cameras.some(isDepthStream),
    [cameras],
  );
  const cameraStreams = useMemo(
    () => selectCameraStreams(cameras, cameraView, clock, { showDepth }),
    [cameras, cameraView, clock, showDepth],
  );
  const jointAngleStream = useMemo(
    () => selectEpisodeJointStream(streams),
    [streams],
  );
  const { robotScene, robotSceneUnavailableReason } = useLogicalRobotScene(
    logical.robotTarget,
    selectRobotActionStream(streams),
    capabilities.has("episode.read")
      ? (query.data?.episode.robotId ?? null)
      : null,
    describeEpisodeRobotPreview(query.data?.episode.robotId ?? null),
  );
  const [versionCopied, setVersionCopied] = useState(false);
  useEffect(() => {
    setCameraView("__all__");
    setShowDepth(false);
    setDataInfoOpen(false);
    setVersionCopied(false);
  }, [datasetId, versionId, episodeId]);

  if (!valid)
    return (
      <div className={styles.page} data-page-id="P06">
        <PageState
          state="not-found"
          description="URL 中的 Dataset、Version 或 Episode 稳定 ID 无效。"
        />
      </div>
    );
  if (capabilities.loading)
    return (
      <div className={styles.page} data-page-id="P06">
        <PageState state="loading" label="只读 Episode Viewer" />
      </div>
    );
  if (capabilities.failed || !capabilities.has("episode.read"))
    return (
      <div className={styles.page} data-page-id="P06">
        <PageState
          state="forbidden"
          description="只读 Viewer 需要 episode.read。"
        />
      </div>
    );
  if (query.isPending)
    return (
      <div className={styles.page} data-page-id="P06">
        <PageState state="loading" label="只读 Episode Viewer" />
      </div>
    );
  if (query.isError)
    return (
      <div className={styles.page} data-page-id="P06">
        <RegionState
          state={datasetRegionStateForError(query.error)}
          message={
            query.error instanceof Error ? query.error.message : undefined
          }
          onRetry={() => void query.refetch()}
        />
      </div>
    );

  const fallback = routes.datasetDetail.build({
    datasetId,
    tab: "episodes",
    versionId,
  });
  const returnTo = search.returnTo ?? fallback;
  return (
    <div
      className={styles.page}
      data-page-id="P06"
      data-page-kind="episode-viewer"
      data-navigation-owner-page-id="P06"
    >
      {logical.isPending && <Alert type="info" title="正在读取固定数据快照…" />}
      {logical.error && (
        <Alert
          type="error"
          title="固定数据读取失败"
          description={logical.error.message}
          action={
            <Button onClick={() => void logical.refetch()}>重新读取</Button>
          }
        />
      )}
      {logical.data?.snapshot.streams.some((stream) => !stream.temporal) && (
        <Alert
          type="info"
          title="此快照包含独立样本"
          description="独立样本没有时间轴，不能在同步回放中显示。"
        />
      )}
      <SynchronizedEpisodeWorkbench
        adapter={{
          id: `episode-${episodeId}`,
          title: `Episode ${query.data!.episode.ordinal + 1} · 数据查看`,
          mode: "published-readonly",
          readOnly: true,
          clock,
          cameraStreams,
          ...(robotScene
            ? { robotScene: { ...robotScene, clock } }
            : { robotSceneUnavailableReason }),
          collectionItems: [],
          findings: [],
          actions: [],
          timelineTracks: [...issueTrack, ...annotations.tracks],
          timelineDisabled: false,
        }}
        jointAngleStream={jointAngleStream}
        numericStreams={streams}
        jointAngleUnavailableReason="当前 Episode 未提供可读取的关节角数据。"
        slots={{
          workspaceToolbar: () => (
            <div className={styles.viewerToolbar}>
              <Button
                size="small"
                icon={<ArrowLeft size={14} aria-hidden="true" />}
                onClick={() => void navigate(returnTo)}
              >
                {returnTo.startsWith("/manual/issues") ? "返回问题数据" : returnTo.startsWith("/data-trace?") ? "返回数据回溯" : "返回数据集"}
              </Button>
              <Tooltip title={versionCopied ? `已复制 ${versionId}` : `点击复制完整版本 ID：${versionId}`}>
                <button
                  type="button"
                  className={styles.versionCopyPill}
                  onClick={() => {
                    void navigator.clipboard?.writeText(versionId).then(() => {
                      setVersionCopied(true);
                      window.setTimeout(() => setVersionCopied(false), 1800);
                    }).catch(() => undefined);
                  }}
                >
                  <span>
                    {versionId.length > 20
                      ? `${versionId.slice(0, 11)}…${versionId.slice(-6)}`
                      : versionId}
                  </span>
                  {versionCopied ? <Check size={12} aria-hidden="true" /> : <Copy size={12} aria-hidden="true" />}
                </button>
              </Tooltip>
              {reviewTarget.data && (
                <DataTraceLink identifier={reviewTarget.data.data_version_id} />
              )}
              <Button
                size="small"
                icon={<Database size={13} aria-hidden="true" />}
                onClick={() => {
                  setDataInfoTab("playback");
                  setDataInfoOpen(true);
                }}
              >
                数据信息
              </Button>
              {capabilities.has("upload.read") && reviewTarget.data && (
                <Button
                  size="small"
                  icon={<FolderOpen size={13} aria-hidden="true" />}
                  onClick={() => {
                    setDataInfoTab("original-files");
                    setDataInfoOpen(true);
                  }}
                >
                  原始文件
                </Button>
              )}
            </div>
          ),
          mediaHeader: () => (
            <CameraViewToolbar
              view={cameraView}
              cameras={cameras.map((camera) => ({
                id: camera.id,
                label: formatCameraDisplayName(camera),
              }))}
              visibleStreams={cameraStreams}
              onViewChange={setCameraView}
              hasDepthCameras={hasDepthCameras}
              showDepth={showDepth}
              onShowDepthChange={setShowDepth}
            />
          ),
          timelineTools: () => <>
            {visibleReports.map(issue => <Alert key={issue.id} type="warning"
              title={issue.note || "上报问题"}
              description={`问题片段 ${elapsed(issue.source.startNs)}–${elapsed(issue.source.endNs)} 秒`}
              action={<><Button onClick={() => clock.seek(issue.source.startNs)}>跳到问题起点</Button> <DiscardReportedPackage issue={issue}/></>}
            />)}
            {search.issueId && !selectedIssue && <span role="status">{reported.isFetching ? "正在加载上报…" : "无法定位此上报，请核对访问权限和数据版本。"}</span>}
            <EpisodeTagSummary annotations={annotations} />
          </>,
        }}
      />
      <Drawer
        title={reviewTarget.data ? "Episode 详情" : "数据信息"}
        size="large"
        styles={{ wrapper: { maxWidth: "100vw" } }}
        open={dataInfoOpen}
        onClose={() => setDataInfoOpen(false)}
      >
        {!reviewTarget.data && (
          <>
            <Typography.Paragraph>
              <ResourceLabel
                kind="episode"
                id={episodeId}
                datasetId={datasetId}
              />
            </Typography.Paragraph>
            <Typography.Paragraph>
              <details>
                <summary>技术信息</summary>Revision{" "}
                <code>{revision!.revision_id}</code>
              </details>
            </Typography.Paragraph>
          </>
        )}
        {reviewTarget.error && (
          <Alert type="error" title={reviewTarget.error} />
        )}
        {dataInfoOpen && reviewTarget.data && scope && (
          <EpisodeDetailPanel
            key={`${scope.organizationId}:${scope.projectId}:${scope.regionCode}:${reviewTarget.data.data_version_id}:${dataInfoTab}`}
            initialTab={dataInfoTab}
            scope={scope}
            data={reviewTarget.data}
            canRead={capabilities.has("dataset_version.read")}
            canReview={capabilities.has("dataset_version.review")}
            canDownload={capabilities.has("export.download")}
            canCreate={capabilities.has("export.create")}
            canReadOriginal={capabilities.has("upload.read")}
            returnToPlayback={() => setDataInfoOpen(false)}
          />
        )}
        {!reviewTarget.data && (
          <div className={styles.streamList}>
            {streams.map((stream) => (
              <Card key={stream.id} size="small" className={styles.streamItem}>
                <strong>{stream.displayName}</strong>
                <code>{stream.id}</code>
              </Card>
            ))}
          </div>
        )}
      </Drawer>
    </div>
  );
}

export default EpisodeViewerShell;
