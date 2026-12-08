import { Button, Input } from "antd";
import {
  ArchiveRestore,
  Check,
  CircleAlert,
  Fingerprint,
  GitPullRequestArrow,
} from "lucide-react";
import type {
  getPlatformOperationsOverview,
  PlatformOperationsBackup,
  PlatformOperationsNode,
  PlatformReleaseHistory,
} from "../../features/platform-operations/api";
import { PageState, StatusTag } from "../../shared/ui";
import {
  formatInstant,
  formatPreflightReason,
  preflightLabels,
  releaseTone,
  roleLabels,
  shortDigest,
  shortReference,
  statusTone,
} from "./formatters";
import styles from "./styles.module.css";

type OperationsOverview = Awaited<
  ReturnType<typeof getPlatformOperationsOverview>
>;

export function ReleaseHistoryPanel({
  history,
  canApprove,
  approvalDrafts,
  approvalError,
  approvingReleaseId,
  onDraftChange,
  onApprove,
}: Readonly<{
  history: PlatformReleaseHistory;
  canApprove: boolean;
  approvalDrafts: Readonly<Record<string, string>>;
  approvalError: string | null;
  approvingReleaseId: string | null;
  onDraftChange: (releaseId: string, value: string) => void;
  onApprove: (releaseId: string, stateVersion: number) => void;
}>) {
  return (
    <section
      className={styles.dataPanel}
      aria-labelledby="release-history-title"
    >
      <div className={styles.sectionHeading}>
        <div>
          <span className={styles.eyebrow}>AUDITED RELEASE TRAIN</span>
          <h2 id="release-history-title">升级历史与人工批准</h2>
        </div>
        <span className={styles.countBadge}>{history.count} 条发布记录</span>
      </div>
      {history.items.length === 0 ? (
        <PageState
          state="empty"
          label="升级历史"
          description="尚未有通过签名预检的目标版本。"
        />
      ) : (
        <div className={styles.releaseHistoryList}>
          {history.items.map((release) => (
            <article
              className={styles.releaseHistoryItem}
              key={release.release_id}
            >
              <div className={styles.releaseHistoryMark} aria-hidden="true">
                <GitPullRequestArrow size={18} />
              </div>
              <div className={styles.releaseHistoryCopy}>
                <div>
                  <strong>{release.release_id}</strong>
                  <span>
                    {release.source_version} → {release.target_version} ·
                    状态修订 r{release.state_version}
                  </span>
                </div>
                <small>
                  最近更新 {formatInstant(release.updated_at)} ·{" "}
                  {release.events.length} 个审计步骤
                </small>
                {canApprove && release.state === "AWAITING_APPROVAL" ? (
                  <div className={styles.approvalRow}>
                    <Input
                      aria-label={`${release.release_id} 批准理由`}
                      maxLength={500}
                      placeholder="填写批准理由（至少 8 个字符）"
                      value={approvalDrafts[release.release_id] ?? ""}
                      onChange={(event) =>
                        onDraftChange(release.release_id, event.target.value)
                      }
                    />
                    <Button
                      loading={approvingReleaseId === release.release_id}
                      onClick={() =>
                        onApprove(release.release_id, release.state_version)
                      }
                      type="primary"
                    >
                      人工批准
                    </Button>
                  </div>
                ) : null}
              </div>
              <StatusTag
                known
                label={release.state.replaceAll("_", " ")}
                status={release.state}
                tone={releaseTone(release.state)}
              />
            </article>
          ))}
        </div>
      )}
      {approvalError ? (
        <p className={styles.filterError} role="alert">
          {approvalError}
        </p>
      ) : null}
    </section>
  );
}

export function ReleaseGateRail({
  preflight,
}: Readonly<{
  preflight: OperationsOverview["upgrade_preflight"];
}>) {
  return (
    <section className={styles.gatePanel} aria-labelledby="upgrade-gate-title">
      <div className={styles.sectionHeading}>
        <div>
          <span className={styles.eyebrow}>RELEASE GATE</span>
          <h2 id="upgrade-gate-title">升级准入链</h2>
        </div>
        <StatusTag
          known
          label={
            preflight.status === "READY"
              ? "允许进入升级窗口"
              : "集群自动升级未就绪"
          }
          status={preflight.status}
          tone={preflight.status === "READY" ? "success" : "warning"}
        />
      </div>
      <p style={{ margin: "0 0 14px", color: "#525d73", fontSize: 13 }}>
        {preflight.status === "READY"
          ? "面向 K8s/Helm 集群自动化滚动升级的前置检查已全部通过。"
          : "此门禁仅控制 K8s/Helm 集群自动化滚动升级；在单机或 PAI-DSW 运行模式下部分检查未就绪，不影响日常数据接入、标注、导出及平台业务运行。"}
      </p>
      <ol className={styles.gateRail}>
        {preflight.checks.map((check, index) => (
          <li
            className={styles.gateStep}
            data-status={check.status}
            key={check.code}
          >
            <span className={styles.stepIndex}>
              {String(index + 1).padStart(2, "0")}
            </span>
            <span className={styles.stepIcon} aria-hidden="true">
              {check.status === "PASS" ? (
                <Check size={16} />
              ) : (
                <CircleAlert size={16} />
              )}
            </span>
            <span className={styles.stepCopy}>
              <strong>{preflightLabels[check.code]}</strong>
              <small title={check.reason_code}>
                {formatPreflightReason(check.reason_code)}
              </small>
            </span>
          </li>
        ))}
      </ol>
    </section>
  );
}

export function ReleaseIdentityPanel({
  overview,
}: Readonly<{
  overview: OperationsOverview;
}>) {
  const release = overview.release;
  return (
    <section className={styles.releasePanel} aria-labelledby="release-title">
      <div className={styles.releaseMark} aria-hidden="true">
        <Fingerprint size={27} />
      </div>
      <div className={styles.releaseIdentity}>
        <span className={styles.eyebrow}>CURRENT RELEASE</span>
        <h2 id="release-title">{release.release_id}</h2>
        <p>
          平台 {release.semantic_version} · Chart {release.chart_version} · Git{" "}
          {release.git_commit.slice(0, 10)}
        </p>
      </div>
      <dl className={styles.releaseFacts}>
        <div>
          <dt>发布清单</dt>
          <dd title={release.release_manifest_digest}>
            {shortDigest(release.release_manifest_digest)}
          </dd>
        </div>
        <div>
          <dt>迁移清单</dt>
          <dd title={release.migration_manifest_digest}>
            {shortDigest(release.migration_manifest_digest)}
          </dd>
        </div>
        <div>
          <dt>观测时间</dt>
          <dd>{formatInstant(overview.observed_at)}</dd>
        </div>
      </dl>
    </section>
  );
}

export function NodesPanel({
  nodes,
}: Readonly<{ nodes: readonly PlatformOperationsNode[] }>) {
  return (
    <section className={styles.dataPanel} aria-labelledby="nodes-title">
      <div className={styles.sectionHeading}>
        <div>
          <span className={styles.eyebrow}>RUNTIME FLEET</span>
          <h2 id="nodes-title">节点收敛</h2>
        </div>
        <span className={styles.countBadge}>{nodes.length} 个进程</span>
      </div>
      {nodes.length === 0 ? (
        <PageState
          state="empty"
          label="平台节点"
          description="尚未收到平台进程心跳。"
        />
      ) : (
        <div className={styles.tableViewport}>
          <table className={styles.operationsTable}>
            <thead>
              <tr>
                <th>角色</th>
                <th>匿名节点</th>
                <th>版本</th>
                <th>配置修订</th>
                <th>最后心跳</th>
                <th>状态</th>
              </tr>
            </thead>
            <tbody>
              {nodes.map((node) => (
                <tr key={node.node_ref}>
                  <td>
                    <strong>{roleLabels[node.role]}</strong>
                  </td>
                  <td>
                    <code>{shortReference(node.node_ref)}</code>
                  </td>
                  <td title={node.release_manifest_digest}>
                    {node.release_id}
                  </td>
                  <td>r{node.applied_config_revision}</td>
                  <td>{formatInstant(node.last_heartbeat_at)}</td>
                  <td>
                    <StatusTag
                      known
                      label={
                        node.stale
                          ? "心跳过期"
                          : node.readiness === "ready"
                            ? "就绪"
                            : "未就绪"
                      }
                      status={node.stale ? "STALE" : node.readiness}
                      tone={
                        node.stale || node.readiness === "not_ready"
                          ? "danger"
                          : node.readiness === "ready"
                            ? "success"
                            : "warning"
                      }
                    />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

export function BackupsPanel({
  backups,
}: Readonly<{ backups: readonly PlatformOperationsBackup[] }>) {
  return (
    <section className={styles.dataPanel} aria-labelledby="backups-title">
      <div className={styles.sectionHeading}>
        <div>
          <span className={styles.eyebrow}>RECOVERY ANCHORS</span>
          <h2 id="backups-title">备份目录与验证</h2>
        </div>
        <span className={styles.countBadge}>最近 {backups.length} 份</span>
      </div>
      {backups.length === 0 ? (
        <PageState
          state="empty"
          label="备份目录"
          description="当前环境尚无可用备份目录项。"
        />
      ) : (
        <div className={styles.backupList}>
          {backups.map((backup) => (
            <article className={styles.backupItem} key={backup.backup_ref}>
              <div className={styles.backupIcon} aria-hidden="true">
                <ArchiveRestore size={20} />
              </div>
              <div className={styles.backupCopy}>
                <div>
                  <strong>{shortReference(backup.backup_ref)}</strong>
                  <span>
                    {backup.mode === "portable" ? "可移植备份" : "快照备份"}
                  </span>
                </div>
                <small>
                  完成于 {formatInstant(backup.backup_completed_at)} · 发布清单{" "}
                  {shortDigest(backup.release_manifest_sha256)}
                </small>
              </div>
              <StatusTag
                known
                status={backup.status}
                label={backup.status.replaceAll("_", " ")}
                tone={statusTone(backup.status)}
              />
            </article>
          ))}
        </div>
      )}
    </section>
  );
}
