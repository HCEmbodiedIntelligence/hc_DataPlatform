import { useState } from "react";
import { Alert, Button, Tag, Typography } from "antd";
import type { DatasetVersionId } from "../../../entities/dataset-version";
import type { EpisodeId } from "../../../entities/episode";
import {
  useDatasetBootstrapQuery,
  useVersionEpisodesQuery,
  type DatasetListItemVm,
  type EpisodeListItemVm,
} from "../../../features/datasets/api";
import { EpisodeTable } from "../../../features/datasets/components/DatasetTables";
import { CaptureProgressPanel } from "../../../features/collection-tasks/CaptureProgressPanel";
import type {
  CollectionTaskPackage,
  CollectionTaskScope,
} from "../../../features/collection-tasks/api";
import {
  ResourceLabel,
  useResourceLabel,
} from "../../../shared/lib/resource-labels";
import { CursorPager, PageState } from "../../../shared/ui";
import { requestId, stateFromError } from "../datasets-helpers";
import styles from "../styles.module.css";

const packageStatePresentation: Readonly<
  Record<
    CollectionTaskPackage["state"],
    {
      readonly color: string;
      readonly label: string;
      readonly description: string;
    }
  >
> = {
  PENDING_QC: {
    color: "default",
    label: "等待质检",
    description: "尚未产生质检结果",
  },
  PROCESSING: {
    color: "processing",
    label: "处理中",
    description: "正在质检、对齐与入库",
  },
  PUBLISHED: {
    color: "success",
    label: "可视化",
    description: "已生成当前任务数据集的 Episode",
  },
  QUALITY_RISK: {
    color: "warning",
    label: "质量风险",
    description: "需确认质量风险后继续处理",
  },
  QUALITY_REJECTED: {
    color: "error",
    label: "质检拒绝",
    description: "未通过质量门禁",
  },
  TECHNICAL_FAILED: {
    color: "error",
    label: "技术失败",
    description: "处理工作流失败，可修复后重试",
  },
  CANCELLED: {
    color: "default",
    label: "已取消",
    description: "处理任务已取消，原始数据保留",
  },
  RETRY_PENDING: {
    color: "processing",
    label: "等待重试",
    description: "处理遇到临时故障，系统将自动重试",
  },
  DATASET_MISMATCH: {
    color: "warning",
    label: "数据集不匹配",
    description: "数据归属与当前任务指定的数据集不一致",
  },
};

function TaskPackageList({
  items,
  onOpenViewer,
}: Readonly<{
  items: readonly CollectionTaskPackage[];
  onOpenViewer: (item: CollectionTaskPackage) => void;
}>) {
  return (
    <section
      className={styles.taskPackageSection}
      aria-labelledby="task-package-heading"
    >
      <div className={styles.taskPackageHeader}>
        <div>
          <Typography.Title id="task-package-heading" level={2}>
            数据包处理明细
          </Typography.Title>
          <Typography.Paragraph>
            共 {items.length}{" "}
            个接收包；完成质检和处理后即可查看，无需发布数据集版本。
          </Typography.Paragraph>
        </div>
      </div>
      <div
        className={styles.taskPackageTable}
        role="table"
        aria-label="任务数据包处理明细"
      >
        <div className={styles.taskPackageRow} role="row">
          <strong role="columnheader">数据包 / Rollout</strong>
          <strong role="columnheader">机器人</strong>
          <strong role="columnheader">处理状态</strong>
          <strong role="columnheader">结果</strong>
          <strong role="columnheader">操作</strong>
        </div>
        {items.map((item) => {
          const presentation = packageStatePresentation[item.state];
          return (
            <div
              className={styles.taskPackageRow}
              role="row"
              key={item.data_package_id}
            >
              <span role="cell" className={styles.taskPackageIdentity}>
                <ResourceLabel kind="rollout" id={item.rollout_id} />
              </span>
              <span role="cell">
                <ResourceLabel kind="robot" id={item.robot_id} />
              </span>
              <span role="cell">
                <Tag color={presentation.color}>{presentation.label}</Tag>
                <small>{presentation.description}</small>
              </span>
              <span role="cell" className={styles.taskPackageIdentity}>
                <small>QC：{item.qc_outcome ?? "待定"}</small>
                <small>
                  工作流：
                  {item.workflow_stage ?? item.workflow_status ?? "待启动"}
                  {item.error_code ? ` · ${item.error_code}` : ""}
                </small>
              </span>
              <span role="cell">
                <Button
                  type="link"
                  disabled={
                    !item.visualizable ||
                    !item.dataset_id ||
                    !item.version_id ||
                    !item.episode_id
                  }
                  onClick={() => onOpenViewer(item)}
                >
                  {item.visualizable ? "打开 Viewer" : "暂不可视化"}
                </Button>
              </span>
            </div>
          );
        })}
      </div>
    </section>
  );
}

type EpisodeCursor = Readonly<{ after?: string; before?: string }>;

function TaskDatasetEpisodes({
  item,
  collectionTaskId,
  onOpenDataset,
  onInspect,
  onOpenViewer,
}: Readonly<{
  item: DatasetListItemVm;
  collectionTaskId: string;
  onOpenDataset: (item: DatasetListItemVm) => void;
  onInspect: (item: DatasetListItemVm, episode: EpisodeListItemVm) => void;
  onOpenViewer: (item: DatasetListItemVm, episode: EpisodeListItemVm) => void;
}>) {
  const [cursor, setCursor] = useState<
    EpisodeCursor & { versionId?: DatasetVersionId }
  >({});
  const taskLabel = useResourceLabel({
    kind: "collection_task",
    id: collectionTaskId,
  });
  const bootstrap = useDatasetBootstrapQuery(item.datasetId);
  const versionId =
    bootstrap.data?.workingVersionId ??
    bootstrap.data?.suggestedVersionId ??
    item.currentVersion?.versionId;
  const episodes = useVersionEpisodesQuery(
    item.datasetId,
    versionId ?? ("version_pending" as DatasetVersionId),
    {
      collectionTaskId,
      ...(cursor.versionId === versionId
        ? { after: cursor.after, before: cursor.before }
        : {}),
      limit: 50,
    },
    bootstrap.isSuccess && Boolean(versionId),
  );

  const content = bootstrap.isPending ? (
    <PageState state="loading" label={`${item.name} 数据明细`} />
  ) : bootstrap.isError ? (
    <PageState
      state={stateFromError(bootstrap.error)}
      requestId={requestId(bootstrap.error)}
      onRetry={() => void bootstrap.refetch()}
    />
  ) : !versionId ? (
    <PageState
      state="empty"
      title="该数据集暂无可浏览的 Episode"
      description="处理完成后会自动显示，无需手动发布数据集版本。"
    />
  ) : episodes.isPending ? (
    <PageState state="loading" label={`${item.name} 数据明细`} />
  ) : episodes.isError ? (
    <PageState
      state={stateFromError(episodes.error)}
      label={`${item.name} 数据明细`}
      requestId={requestId(episodes.error)}
      onRetry={() => void episodes.refetch()}
    />
  ) : episodes.data.items.length === 0 ? (
    <PageState
      state="empty"
      title="该数据集暂无此任务数据"
      description="数据集已关联到任务，但当前可浏览版本中尚无匹配的数据明细。"
    />
  ) : (
    <>
      <EpisodeTable
        items={episodes.data.items}
        onInspect={(episode) => onInspect(item, episode)}
        onOpenViewer={(episode) => onOpenViewer(item, episode)}
      />
      <CursorPager
        pageInfo={{
          startCursor: episodes.data.pageInfo.before,
          endCursor: episodes.data.pageInfo.after,
          hasPreviousPage: episodes.data.pageInfo.hasPreviousPage,
          hasNextPage: episodes.data.pageInfo.hasNextPage,
        }}
        busy={episodes.isFetching}
        windowLabel={`当前 ${episodes.data.items.length} 条 · 仅限任务 ${taskLabel.data?.label ?? "—"}`}
        onChange={(next) => setCursor({ ...next, versionId })}
      />
    </>
  );

  return (
    <section
      className={styles.taskDatasetSection}
      aria-labelledby={`dataset-${item.datasetId}`}
    >
      <div className={styles.taskDatasetHeader}>
        <div>
          <Typography.Title id={`dataset-${item.datasetId}`} level={2}>
            {item.name}
          </Typography.Title>
          <Typography.Paragraph>
            {versionId ? "当前数据 · 可浏览 Episodes" : "等待上传与处理"}
          </Typography.Paragraph>
        </div>
        <Button onClick={() => onOpenDataset(item)}>打开数据集详情</Button>
      </div>
      {content}
    </section>
  );
}

export interface TaskDatasetWorkspaceProps {
  collectionTaskId: string;
  collectionTaskScope: CollectionTaskScope | null;
  canReadUpload: boolean;
  taskDatasets: readonly DatasetListItemVm[];
  taskPackages: readonly CollectionTaskPackage[];
  visualizablePackageCount: number;
  querySuccess: boolean;
  packageQueryPending: boolean;
  packageQueryError: boolean;
  onRetryPackages: () => void;
  onOpenTaskPackageViewer: (item: CollectionTaskPackage) => void;
  onOpenDataset: (item: DatasetListItemVm) => void;
  onInspectEpisode: (item: DatasetListItemVm, episode: EpisodeListItemVm) => void;
  onOpenEpisodeViewer: (
    item: DatasetListItemVm,
    episode: EpisodeListItemVm,
  ) => void;
}

export function TaskDatasetWorkspace({
  collectionTaskId,
  collectionTaskScope,
  canReadUpload,
  taskDatasets,
  taskPackages,
  visualizablePackageCount,
  querySuccess,
  packageQueryPending,
  packageQueryError,
  onRetryPackages,
  onOpenTaskPackageViewer,
  onOpenDataset,
  onInspectEpisode,
  onOpenEpisodeViewer,
}: TaskDatasetWorkspaceProps) {
  return (
    <div className={styles.taskDatasetWorkspace}>
      {collectionTaskScope && canReadUpload ? (
        <CaptureProgressPanel
          scope={collectionTaskScope}
          taskId={collectionTaskId}
        />
      ) : null}
      {taskPackages.length > 0 ? (
        <Alert
          type="info"
          showIcon
          title={
            packageQueryPending
              ? "正在读取任务数据包明细"
              : `任务接收 ${taskPackages.length} 个数据包，其中 ${visualizablePackageCount} 个已可视化`
          }
          description={`下方列出全部接收包及处理状态，并按 ${taskDatasets.length} 个关联数据集展示已处理的 Episode，无需手动发布版本。`}
        />
      ) : null}
      {packageQueryError ? (
        <Alert
          type="warning"
          showIcon
          title="数据包明细加载失败"
          description="已处理的 Episode 仍可浏览；可重试读取接收包的处理状态。"
          action={<Button onClick={onRetryPackages}>重试</Button>}
        />
      ) : taskPackages.length > 0 ? (
        <TaskPackageList
          items={taskPackages}
          onOpenViewer={onOpenTaskPackageViewer}
        />
      ) : null}
      {taskDatasets.map((item) => (
        <TaskDatasetEpisodes
          key={item.datasetId}
          item={item}
          collectionTaskId={collectionTaskId}
          onOpenDataset={onOpenDataset}
          onInspect={onInspectEpisode}
          onOpenViewer={onOpenEpisodeViewer}
        />
      ))}
      {querySuccess && taskDatasets.length === 0 ? (
        <PageState
          state="empty"
          title="该任务尚无关联数据集"
          description="上方仍会保留全部接收包；待质检和处理完成后，可视化入口会自动出现。"
        />
      ) : null}
    </div>
  );
}
