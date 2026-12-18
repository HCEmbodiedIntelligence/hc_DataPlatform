import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Alert, Button, Card, Select, Space, Tag } from "antd";
import { ArrowRight } from "lucide-react";
import { Link, useLocation } from "react-router-dom";
import type { Scope } from "../../shared/scope/model";
import { formatMediaDuration } from "../../shared/lib/metric-presentation";
import { decodedFileName, readableSourceTitle } from "../../shared/lib/resource-labels";
import { loadEpisodeOverview } from "../../features/datasets/episodes/episode-detail";
import { loadEpisodeAnnotationTracks } from "../../features/datasets/episodes/episode-annotations";
import { isDatasetId } from "../../entities/dataset";
import { isDatasetVersionId } from "../../entities/dataset-version";
import { isEpisodeId } from "../../entities/episode";
import { routes } from "../../features/datasets/model/routing";
import type { Sample } from "./api";
import styles from "./styles.module.css";

export function SampleCard({
  title,
  sample,
  scope,
  canReadTags,
}: {
  title: string;
  sample: Sample;
  scope: Scope;
  canReadTags: boolean;
}) {
  const location = useLocation();
  const data = sample.data;
  const [task, setTask] = useState<string>();
  const overview = useQuery({
    queryKey: [
      "trace-overview",
      scope,
      data?.data_version_id,
      canReadTags,
      task,
    ],
    enabled: Boolean(data),
    queryFn: ({ signal }) =>
      loadEpisodeOverview(scope, data!, { annotationTaskId: task }, signal),
  });
  const info = overview.data;
  const ann = info?.annotation;
  const tags = useQuery({
    queryKey: [
      "trace-tags",
      scope,
      data?.data_version_id,
      ann?.current_revision,
    ],
    enabled: Boolean(
      canReadTags && ann?.availability === "AVAILABLE" && ann.current_revision,
    ),
    queryFn: ({ signal }) =>
      loadEpisodeAnnotationTracks(
        scope,
        info!,
        "0",
        String(Math.max(1, Math.round(info!.duration_seconds * 1e9))),
        signal,
      ),
  });
  const labels = [
    ...new Set(
      tags.data?.tracks.flatMap((track) => track.segments.map((s) => s.label)),
    ),
  ];
  const id = data?.identity;
  const version = sample.viewer_version_id;
  const playback =
    id &&
    isDatasetId(id.dataset_id) &&
    isEpisodeId(id.episode_id) &&
    isDatasetVersionId(version)
      ? routes.episodeViewer.build({
          datasetId: id.dataset_id,
          episodeId: id.episode_id,
          versionId: version,
          returnTo: location.pathname + location.search,
        })
      : null;
  return (
    <Card
      size="small"
      title={title}
      extra={
        playback && (
          <Link className={styles.playbackCta} to={playback}>
            打开同步回放 <ArrowRight size={14} aria-hidden="true" />
          </Link>
        )
      }
    >
      {overview.isFetching && !info && <p role="status">正在读取样本…</p>}
      {overview.error && (
        <Alert
          className={styles.notice}
          type="error"
          showIcon
          title="样本详情读取失败"
          description={`${overview.error.message}。仍可查看下方基础标识信息或点击重试重新加载。`}
          action={
            <Button
              size="small"
              loading={overview.isFetching}
              onClick={() => void overview.refetch()}
            >
              重试
            </Button>
          }
        />
      )}
      {overview.error && !info && data && (
        <dl className={`${styles.facts} ${styles.degradedFacts}`}>
          <dt>数据集</dt>
          <dd>{id?.dataset_id}</dd>
          <dt>时长</dt>
          <dd>{formatMediaDuration({ frameCount: data.frame_count })}</dd>
          <dt>数据版本 ID</dt>
          <dd>{data.data_version_id}</dd>
        </dl>
      )}
      {info && (
        <div className={styles.sampleBody}>
          <div className={styles.sampleHeadline}>
            <strong>
              {readableSourceTitle(info.display_name) ?? decodedFileName(info.display_name)}
            </strong>
            {data && (
              <details className={styles.sampleIdDisclosure}>
                <summary>样本标识 · v{data.version}</summary>
                <code>{id?.episode_id}</code>
              </details>
            )}
          </div>
          <div className={styles.sampleSummaryGrid}>
            <div className={styles.summaryCell}>
              <span className={styles.summaryLabel}>任务与指令</span>
              <strong className={styles.summaryValue}>
                {info.task.instructions.filter(Boolean).join("；") || "未记录"}
              </strong>
            </div>
            <div className={styles.summaryCell}>
              <span className={styles.summaryLabel}>质检结论</span>
              <div className={styles.summaryValue}>
                {
                  {
                    PASS: <Tag color="success">通过</Tag>,
                    RISK: <Tag color="warning">风险</Tag>,
                    REJECT: <Tag color="error">拒绝</Tag>,
                    UNKNOWN: <Tag>暂无报告</Tag>,
                  }[info.quality.status]
                }
              </div>
            </div>
            <div className={styles.summaryCell}>
              <span className={styles.summaryLabel}>时长与视频路数</span>
              <strong className={styles.summaryValue}>
                {formatMediaDuration({ durationSeconds: info.duration_seconds })} · {info.camera_stream_count} 路视频
              </strong>
              <small className={styles.summarySub}>{info.recording_date}</small>
            </div>
            <div className={styles.summaryCell}>
              <span className={styles.summaryLabel}>人工标签</span>
              <div className={styles.summaryValue}>
                {canReadTags &&
                  ann &&
                  (ann.task_options.length > 1 ||
                    ann.availability === "SELECTION_REQUIRED") && (
                    <Select
                      aria-label={title + "标注任务"}
                      size="small"
                      placeholder="选择标注任务"
                      value={ann.task_id ?? undefined}
                      onChange={setTask}
                      options={ann.task_options.map((t) => ({
                        value: t.task_id,
                        label: t.task_id,
                      }))}
                    />
                  )}
                {!canReadTags || ann?.availability === "FORBIDDEN" ? (
                  "无标注读取权限"
                ) : ann?.availability === "SELECTION_REQUIRED" ? (
                  "请选择标注任务"
                ) : !ann?.current_revision ? (
                  "无已保存标注"
                ) : tags.isError ? (
                  <Alert
                    type="warning"
                    showIcon
                    title="Tag 读取失败"
                    description={tags.error.message}
                    action={
                      <Button
                        size="small"
                        loading={tags.isFetching}
                        onClick={() => void tags.refetch()}
                      >
                        重试
                      </Button>
                    }
                  />
                ) : tags.isPending ? (
                  "正在读取 Tag…"
                ) : labels.length ? (
                  <Space size={4} wrap>
                    {labels.map((label) => (
                      <Tag key={label}>{label}</Tag>
                    ))}
                  </Space>
                ) : (
                  "此修订没有 Tag"
                )}
              </div>
            </div>
          </div>
          {!playback && <p className={styles.summarySub}>此版本暂无可用的同步回放入口。</p>}
        </div>
      )}
    </Card>
  );
}
