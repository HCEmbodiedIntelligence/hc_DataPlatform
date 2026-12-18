import { Button, Modal, Typography } from "antd";
import type { DatasetId } from "../../../entities/dataset";
import {
  isDatasetVersionId,
  type DatasetVersionId,
} from "../../../entities/dataset-version";
import type { EpisodeId } from "../../../entities/episode";
import {
  useEpisodeRevisionHistoryQuery,
  useEpisodeRevisionQuery,
} from "../../../features/datasets/api";
import { RegionState } from "../../../features/datasets/components/RegionState";
import { datasetRegionStateForError } from "../../../features/datasets/components/error-state";
import { routes } from "../../../features/datasets/model/routing";
import { formatEffectiveDuration } from "../../../shared/lib/metric-presentation";
import { EntityDrawer } from "../../../shared/ui";
import styles from "../styles.module.css";
import {
  EpisodeRevisionHistoryTable,
  RevisionStreamTable,
  VersionCursorPager,
} from "./VersionDetailTables";

export function RevisionInspectorDrawer({
  revisionId,
  revision,
  onClose,
}: Readonly<{
  revisionId: string | undefined;
  revision: ReturnType<typeof useEpisodeRevisionQuery>;
  onClose: () => void;
}>) {
  return (
    <EntityDrawer
      open={Boolean(revisionId)}
      title={<Typography.Title level={2}>Revision Inspector</Typography.Title>}
      loading={revision.isPending}
      onClose={onClose}
    >
      {revision.isError ? (
        <RegionState
          state={datasetRegionStateForError(revision.error)}
          onRetry={() => void revision.refetch()}
        />
      ) : revision.data ? (
        <div className={styles.drawerBody}>
          <dl>
            <dt>Revision</dt>
            <dd>
              <code>{revisionId}</code>
            </dd>
            <dt>Episode</dt>
            <dd>{revision.data.episode_id}</dd>
            <dt>Ordinal</dt>
            <dd>{revision.data.ordinal}</dd>
            <dt>时长</dt>
            <dd>{formatEffectiveDuration(revision.data.duration_ns)}</dd>
            <dt>SHA-256</dt>
            <dd>{revision.data.content_sha256.slice(0, 16)}…</dd>
          </dl>
          <RevisionStreamTable items={revision.data.streams} />
        </div>
      ) : null}
    </EntityDrawer>
  );
}

export function EpisodeHistoryModal({
  historyEpisodeId,
  history,
  datasetId,
  returnTo,
  onChangeCursor,
  onClose,
  onNavigate,
}: Readonly<{
  historyEpisodeId: EpisodeId | null;
  history: ReturnType<typeof useEpisodeRevisionHistoryQuery>;
  datasetId: DatasetId;
  returnTo: string;
  onChangeCursor: (cursor: { after?: string; before?: string }) => void;
  onClose: () => void;
  onNavigate: (to: string) => void;
}>) {
  return (
    <Modal
      open={historyEpisodeId !== null}
      title={
        historyEpisodeId
          ? `Episode 版本历史 · ${historyEpisodeId}`
          : "Episode 版本历史"
      }
      footer={null}
      onCancel={onClose}
      width={1000}
    >
      {history.isPending ? (
        <RegionState state="first-loading" />
      ) : history.isError ? (
        <RegionState
          state={datasetRegionStateForError(history.error)}
          onRetry={() => void history.refetch()}
        />
      ) : history.data?.items.length === 0 ? (
        <RegionState
          state="empty"
          message="该 Episode 尚无可见的跨版本历史。"
        />
      ) : history.data ? (
        <>
          <EpisodeRevisionHistoryTable
            items={history.data.items}
            onOpenViewer={(item) => {
              onClose();
              onNavigate(
                routes.episodeViewer.build({
                  datasetId,
                  versionId: item.versionId,
                  episodeId: item.episodeId,
                  returnTo,
                }),
              );
            }}
          />
          <VersionCursorPager
            page={history.data}
            busy={history.isFetching}
            onChange={onChangeCursor}
          />
        </>
      ) : null}
    </Modal>
  );
}

export function VersionDiffModal({
  open,
  versionId,
  compareTo,
  pending,
  onConfirm,
  onCancel,
}: Readonly<{
  open: boolean;
  versionId: DatasetVersionId;
  compareTo: string;
  pending: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}>) {
  return (
    <Modal
      open={open}
      title="确认创建版本 Diff Job"
      closable={!pending}
      mask={{ closable: false }}
      onCancel={() => {
        if (!pending) onCancel();
      }}
      footer={[
        <Button key="cancel" disabled={pending} onClick={onCancel}>
          取消
        </Button>,
        <Button
          key="confirm"
          type="primary"
          loading={pending}
          disabled={!isDatasetVersionId(compareTo) || compareTo === versionId}
          onClick={onConfirm}
        >
          确认创建 Diff Job
        </Button>,
      ]}
    >
      <Typography.Paragraph>
        <code>{versionId}</code> → <code>{compareTo}</code>
      </Typography.Paragraph>
    </Modal>
  );
}
