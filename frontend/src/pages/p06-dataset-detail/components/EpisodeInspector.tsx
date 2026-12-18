import { Button, Typography } from "antd";
import { X, Eye } from "lucide-react";
import type { EpisodeListItemVm } from "../../../features/datasets/api";
import {
  episodeInclusionLabel,
  episodeReviewPresentation,
  episodeSuccessPresentation,
} from "../../../features/datasets/episodes/episode-presentation";
import { ResourceLabel } from "../../../shared/lib/resource-labels";
import { CopyableId, StatusTag } from "../../../shared/ui";
import styles from "../styles.module.css";

export function EpisodeInspector({
  episode,
  onClose,
  onOpenViewer,
}: Readonly<{
  episode: EpisodeListItemVm;
  onClose: () => void;
  onOpenViewer: (episode: EpisodeListItemVm) => void;
}>) {
  const success = episodeSuccessPresentation(episode.successState);
  const review = episodeReviewPresentation(
    episode.reviewStatus,
    episode.reviewFindingCount,
  );
  return (
    <div className={styles.drawerBody}>
      <header className={styles.inspectorHero}>
        <span className={styles.episodeOrdinal}>#{episode.ordinal + 1}</span>
        <div>
          <span>选中 Episode</span>
          <Typography.Title level={3}>
            Episode #{episode.ordinal + 1}
          </Typography.Title>
        </div>
        <Button
          className={styles.inspectorCloseButton}
          type="text"
          icon={<X aria-hidden="true" size={18} />}
          aria-label="关闭 Episode 详情"
          onClick={onClose}
        />
      </header>
      <section
        className={styles.inspectorStatusGrid}
        aria-label="Episode 有效性状态"
      >
        <div>
          <span>处理结果</span>
          <StatusTag
            status={episode.successState}
            label={success.label}
            tone={success.tone}
            known={success.known}
          />
        </div>
        <div>
          <span>复核结果</span>
          <StatusTag
            status={episode.reviewStatus}
            label={review.label}
            tone={review.tone}
            known={review.known}
          />
        </div>
      </section>
      <dl>
        <dt>任务</dt>
        <dd>
          <ResourceLabel kind="collection_task" id={episode.task} />
        </dd>
        <dt>机器人</dt>
        <dd>
          {episode.robotId ? (
            <ResourceLabel kind="robot" id={episode.robotId} />
          ) : (
            "未绑定"
          )}
        </dd>
        <dt>存储区域</dt>
        <dd>{episode.storageRegionCode ?? "未知"}</dd>
        <dt>版本纳入</dt>
        <dd>{episodeInclusionLabel(episode.included)}</dd>
      </dl>
      <details>
        <summary>技术信息</summary>
        <CopyableId value={episode.episodeId} label="Episode ID" />
        <CopyableId value={episode.selectedRevisionId} label="Revision ID" />
        <CopyableId value={episode.versionId} label="Version ID" />
      </details>
      <div className={styles.drawerActions}>
        <Button
          type="primary"
          icon={<Eye size={16} />}
          block
          onClick={() => onOpenViewer(episode)}
        >
          打开只读 Viewer
        </Button>
      </div>
    </div>
  );
}
