import { captureProblemLabels } from "../../../features/capture-schemes/model/presentation";
import { Alert, Button, Empty, Flex, Skeleton, Tag, Typography } from "antd";
import { Bot, KeyRound, Trash2, UploadCloud } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { createMutationIntentKey } from "../../../features/ingest/mutation-machine";
import { useSuccessfulVolume } from "../../../features/robot-ingest/onboarding";
import type { IngestScope } from "../../../entities/data-source";
import {
  useDeleteRobotIdentity,
  useDeleteRobotCredential,
  useIssueRobotCredential,
  useRevealRobotCredential,
  useRevokeRobotCredential,
  useRobotAttemptHistory,
  useRobotCredentialHistory,
  useRobotIdentities,
  useRobotIdentityDetail,
  useRobotIdentityMutation,
  useRobotStatistics,
  useRobotUploadHistory,
} from "../../../features/robot-ingest/api";
import type {
  IssuedRobotCredential,
  RobotIdentity,
} from "../../../features/robot-ingest/model";
import { useScopedRobots } from "../../../features/robots/api/hooks";
import { routes } from "../../../features/ingest/routing";
import { formatStorageSize } from "../../../shared/lib/metric-presentation";
import { RobotIdentityModals } from "./RobotIdentityModals";
import {
  AuthChain,
  draftFrom,
  errorMessage,
  formatDuration,
  Metric,
  shortDate,
  StatusDot,
  type PolicyDraft,
} from "./robot-identity-helpers";
import styles from "../styles.module.css";

export function RobotIdentityConsole({
  scope,
  canRead,
  canManage,
  identityId,
}: {
  readonly scope: IngestScope | null;
  readonly canRead: boolean;
  readonly canManage: boolean;
  readonly identityId?: string;
}) {
  const identities = useRobotIdentities(scope, canRead && !identityId);
  const organizationRobots = useScopedRobots(scope?.organizationId ?? null, {
    lifecycle_status: "ACTIVE",
  });
  const [selectedIdentityId, setSelectedIdentityId] = useState<string | null>(
    null,
  );
  const [createOpen, setCreateOpen] = useState(false);
  const [createRobotId, setCreateRobotId] = useState<string | null>(null);
  const [createFormats, setCreateFormats] = useState<readonly string[]>([
    "LEROBOT_V3",
    "CAPTURE_BUNDLE",
    "MCAP",
  ]);
  const [policyDraft, setPolicyDraft] = useState<PolicyDraft | null>(null);
  const [credentialMode, setCredentialMode] = useState<
    "issue" | "rotate" | null
  >(null);
  const [credentialExpiry, setCredentialExpiry] = useState("");
  const [credentialKey, setCredentialKey] = useState(createMutationIntentKey);
  const openCredential = (mode: "issue" | "rotate") => {
    setCredentialKey(createMutationIntentKey());
    setCredentialMode(mode);
  };
  const [issuedCredential, setIssuedCredential] =
    useState<IssuedRobotCredential | null>(null);
  const [copied, setCopied] = useState(false);
  const [stateConfirmation, setStateConfirmation] = useState(false);
  const [deleteTarget, setDeleteTarget] = useState<{
    readonly identity: RobotIdentity;
    readonly scope: IngestScope;
  } | null>(null);
  const [revokeCredentialId, setRevokeCredentialId] = useState<string | null>(
    null,
  );
  const [deleteCredentialId, setDeleteCredentialId] = useState<string | null>(
    null,
  );
  const credentialGeneration = useRef(0);

  const list = identities.data?.items ?? [];
  const boundRobotIds = new Set(list.map((identity) => identity.robot_id));
  const availableRobots = (organizationRobots.data?.items ?? []).filter(
    (robot) => !boundRobotIds.has(robot.id),
  );
  const selectedFromList =
    list.find(
      (identity) => identity.ingest_identity_id === selectedIdentityId,
    ) ??
    list[0] ??
    null;
  const effectiveIdentityId =
    identityId ?? selectedFromList?.ingest_identity_id ?? null;
  const detail = useRobotIdentityDetail(scope, effectiveIdentityId, canRead);
  const selectedIdentity = detail.data?.data ?? selectedFromList;
  const robotId = selectedIdentity?.robot_id ?? null;

  // These independent facts intentionally start together; React Query deduplicates them.
  const credentials = useRobotCredentialHistory(
    scope,
    effectiveIdentityId,
    canRead,
  );
  const uploads = useRobotUploadHistory(scope, robotId, canRead);
  const attempts = useRobotAttemptHistory(scope, robotId, canRead);
  const statistics = useRobotStatistics(scope, robotId, canRead);
  const todayStatistics = useSuccessfulVolume(
    scope,
    robotId,
    canRead && Boolean(robotId),
  );

  const createIdentity = useRobotIdentityMutation("create");
  const updateIdentity = useRobotIdentityMutation("update");
  const enableIdentity = useRobotIdentityMutation("enable");
  const disableIdentity = useRobotIdentityMutation("disable");
  const deleteIdentity = useDeleteRobotIdentity();
  const issueCredential = useIssueRobotCredential();
  const revokeCredential = useRevokeRobotCredential();
  const revealCredential = useRevealRobotCredential();
  const deleteCredential = useDeleteRobotCredential();
  useEffect(() => {
    setIssuedCredential(null);
    setDeleteCredentialId(null);
    setCopied(false);
    credentialGeneration.current++;
    return () => {
      credentialGeneration.current++;
    };
  }, [scope?.organizationId, scope?.projectId, effectiveIdentityId, canManage]);

  const enabledCount = list.filter(
    (identity) => identity.state === "ENABLED",
  ).length;
  const rejectedAttempts = (attempts.data?.items ?? []).filter(
    (attempt) => attempt.outcome === "REJECTED" || attempt.outcome === "FAILED",
  );
  const activeError =
    createIdentity.error ??
    updateIdentity.error ??
    enableIdentity.error ??
    disableIdentity.error ??
    issueCredential.error ??
    revokeCredential.error ??
    revealCredential.error;

  function closeCredential() {
    credentialGeneration.current++;
    setIssuedCredential(null);
    setCredentialMode(null);
    setCredentialExpiry("");
    setCopied(false);
    issueCredential.reset();
    revealCredential.reset();
  }

  if (!scope || !canRead) return null;

  return (
    <section
      className={styles.robotIdentityConsole}
      aria-label={identityId ? "机器人上传设置" : undefined}
      aria-labelledby={identityId ? undefined : "robot-identity-title"}
    >
      {!identityId && (
        <header className={styles.robotIdentityHeader}>
          <div>
            <span className={styles.robotIdentityKicker}>
              ROBOT AUTHENTICATION
            </span>
            <h2 id="robot-identity-title">
              <Bot size={21} aria-hidden="true" />
              机器人上传身份
            </h2>
            <p>
              身份归属组织，不永久绑定项目；每次上传由 collection_task_id
              解析项目、数据集与 Region。
            </p>
          </div>
          <Flex gap="small" align="center" wrap="wrap">
            <Tag color="blue">{enabledCount} 个已启用</Tag>
            {canManage ? (
              <Button
                type="primary"
                icon={<KeyRound size={16} aria-hidden="true" />}
                onClick={() => {
                  createIdentity.reset();
                  setCreateRobotId(null);
                  setCreateOpen(true);
                }}
              >
                新建身份
              </Button>
            ) : null}
          </Flex>
        </header>
      )}

      {!identityId && <AuthChain identity={selectedIdentity} />}

      {identityId && detail.isError ? (
        <Alert
          type="error"
          title="上传设置暂不可用"
          description={errorMessage(detail.error)}
          action={<Button onClick={() => void detail.refetch()}>重试</Button>}
        />
      ) : identityId && detail.isPending ? (
        <Skeleton active paragraph={{ rows: 3 }} />
      ) : !identityId && identities.isError ? (
        <Alert
          type="error"
          showIcon
          title="机器人上传身份暂不可用"
          description={errorMessage(identities.error)}
          action={
            <Button onClick={() => void identities.refetch()}>重试</Button>
          }
        />
      ) : !identityId && identities.isPending ? (
        <Skeleton active paragraph={{ rows: 3 }} />
      ) : !identityId && list.length === 0 ? (
        <Empty
          image={Empty.PRESENTED_IMAGE_SIMPLE}
          description="当前组织还没有机器人上传身份"
        >
          {canManage ? (
            <Button type="primary" onClick={() => setCreateOpen(true)}>
              创建第一个身份
            </Button>
          ) : null}
        </Empty>
      ) : (
        <div
          className={styles.robotIdentityWorkspace}
          style={identityId ? { gridTemplateColumns: "1fr" } : undefined}
        >
          {!identityId && (
            <div
              className={styles.robotIdentityList}
              role="list"
              aria-label="机器人身份"
            >
              {list.map((identity) => {
                const selected =
                  identity.ingest_identity_id === effectiveIdentityId;
                return (
                  <button
                    type="button"
                    role="listitem"
                    className={selected ? styles.robotIdentitySelected : ""}
                    key={identity.ingest_identity_id}
                    onClick={() =>
                      setSelectedIdentityId(identity.ingest_identity_id)
                    }
                  >
                    <span className={styles.robotAvatar} aria-hidden="true">
                      <Bot size={19} />
                    </span>
                    <span className={styles.robotIdentityName}>
                      <strong>
                        {identity.display_name || identity.robot_id}
                      </strong>
                      <code>{identity.robot_id}</code>
                    </span>
                    <span className={styles.robotIdentityListState}>
                      <StatusDot active={identity.state === "ENABLED"} />
                      {identity.state === "ENABLED" ? "启用" : "停用"}
                    </span>
                  </button>
                );
              })}
            </div>
          )}

          {selectedIdentity ? (
            <div className={styles.robotIdentityDetail}>
              <header className={styles.robotDetailHeader}>
                <div>
                  <strong>
                    {selectedIdentity.display_name || selectedIdentity.robot_id}
                  </strong>
                  <code>{selectedIdentity.ingest_identity_id}</code>
                </div>
                {canManage ? (
                  <Flex gap="small" wrap="wrap">
                    <Button
                      size="small"
                      onClick={() =>
                        setPolicyDraft(draftFrom(selectedIdentity))
                      }
                    >
                      格式与策略
                    </Button>
                    <Button
                      size="small"
                      danger={selectedIdentity.state === "ENABLED"}
                      onClick={() => setStateConfirmation(true)}
                    >
                      {selectedIdentity.state === "ENABLED" ? "停用" : "启用"}
                    </Button>
                    <Button
                      size="small"
                      danger
                      icon={<Trash2 size={14} aria-hidden="true" />}
                      onClick={() => {
                        deleteIdentity.reset();
                        setDeleteTarget({ identity: selectedIdentity, scope });
                      }}
                    >
                      移除上传身份
                    </Button>
                  </Flex>
                ) : null}
              </header>

              <div className={styles.robotFactGrid}>
                <div>
                  <span>最近认证</span>
                  <strong>
                    {shortDate(selectedIdentity.last_authenticated_at)}
                  </strong>
                </div>
                <div>
                  <span>最近设备通信</span>
                  <strong>{shortDate(selectedIdentity.last_seen_at)}</strong>
                </div>
                <div>
                  <span>最近上传</span>
                  <strong>{shortDate(selectedIdentity.last_upload_at)}</strong>
                </div>
                <div>
                  <span>允许格式</span>
                  <strong>
                    {selectedIdentity.allowed_formats.join(" · ")}
                  </strong>
                </div>
              </div>

              {statistics.isError && (
                <Alert
                  type="error"
                  title="上传统计暂不可用"
                  action={
                    <Button onClick={() => void statistics.refetch()}>
                      重试
                    </Button>
                  }
                />
              )}
              <section
                className={styles.robotStats}
                aria-label="机器人上传统计"
              >
                <Metric
                  label="上传批次"
                  value={String(statistics.data?.upload_batch_count ?? "—")}
                />
                <Metric
                  label="成功 Raw"
                  value={String(statistics.data?.committed_raw_count ?? "—")}
                />
                <Metric
                  label="技术失败"
                  value={String(
                    statistics.data?.technical_failure_count ?? "—",
                  )}
                />
                <Metric
                  label="Episode"
                  value={String(statistics.data?.episode_count ?? "—")}
                />
                <Metric
                  label="合格 Episode"
                  value={String(statistics.data?.qc_pass_count ?? "—")}
                />
                <Metric
                  label="风险 / 不合格"
                  value={
                    statistics.data
                      ? String(
                          statistics.data.qc_risk_count +
                            statistics.data.qc_reject_count,
                        )
                      : "—"
                  }
                />
                <Metric
                  label="今日成功上传量 · Asia/Shanghai"
                  value={
                    todayStatistics.isError
                      ? "暂不可用"
                      : todayStatistics.data
                        ? formatStorageSize(
                            String(todayStatistics.data.raw_bytes),
                          )
                        : "—"
                  }
                />
                <Metric
                  label="累计 Raw 数据量"
                  value={
                    statistics.data
                      ? formatStorageSize(String(statistics.data.raw_bytes))
                      : "—"
                  }
                />
                <Metric
                  label="QC 合格率"
                  value={
                    statistics.data?.qualified_rate == null
                      ? "未评估"
                      : `${(statistics.data.qualified_rate * 100).toFixed(1)}%`
                  }
                />
                <Metric
                  label="帧 / 样本"
                  value={
                    statistics.data
                      ? `${statistics.data.frame_count} / ${statistics.data.sample_count}`
                      : "—"
                  }
                />
                <Metric
                  label="总采集时长"
                  value={
                    statistics.data
                      ? formatDuration(statistics.data.capture_duration_ns)
                      : "—"
                  }
                />
              </section>

              <div className={styles.robotDetailColumns}>
                <section className={styles.robotDetailSection}>
                  <header>
                    <span>
                      <KeyRound size={15} aria-hidden="true" />
                      平台凭据
                    </span>
                    {canManage ? (
                      <Flex gap={4}>
                        <Button
                          type="link"
                          size="small"
                          onClick={() => openCredential("issue")}
                        >
                          生成上传凭据
                        </Button>
                        <Button
                          type="link"
                          size="small"
                          onClick={() => openCredential("rotate")}
                        >
                          更换上传凭据
                        </Button>
                      </Flex>
                    ) : null}
                  </header>
                  <div className={styles.credentialHistory}>
                    {(credentials.data ?? []).map((credential) => (
                      <div key={credential.credential_id}>
                        <span>
                          <code>v{credential.credential_version}</code>
                          <small>{credential.token_prefix}…</small>
                        </span>
                        <span>
                          <Tag
                            color={
                              credential.state === "ACTIVE"
                                ? "green"
                                : "default"
                            }
                          >
                            {
                              {
                                ACTIVE: "有效",
                                REVOKED: "已撤销",
                                EXPIRED: "已过期",
                              }[credential.state]
                            }
                          </Tag>
                          {canManage && credential.state === "ACTIVE" && (
                            <Button
                              type="link"
                              size="small"
                              loading={revealCredential.isPending}
                              onClick={() => {
                                const generation = credentialGeneration.current;
                                revealCredential.mutate(
                                  {
                                    scope,
                                    identityId:
                                      selectedIdentity.ingest_identity_id,
                                    credentialId: credential.credential_id,
                                  },
                                  {
                                    onSuccess: (value) => {
                                      if (
                                        generation ===
                                        credentialGeneration.current
                                      ) {
                                        setCopied(false);
                                        setIssuedCredential(value);
                                      }
                                    },
                                  },
                                );
                              }}
                            >
                              查看凭据
                            </Button>
                          )}
                          {canManage && credential.state === "ACTIVE" ? (
                            <Button
                              type="link"
                              danger
                              size="small"
                              onClick={() =>
                                setRevokeCredentialId(credential.credential_id)
                              }
                            >
                              撤销
                            </Button>
                          ) : null}
                          {canManage && credential.state !== "ACTIVE" && (
                            <Button
                              type="link"
                              danger
                              size="small"
                              onClick={() => {
                                deleteCredential.reset();
                                setDeleteCredentialId(credential.credential_id);
                              }}
                            >
                              删除凭据
                            </Button>
                          )}
                        </span>
                      </div>
                    ))}
                    {credentials.isError && (
                      <Alert
                        type="error"
                        title="凭据状态暂不可用"
                        action={
                          <Button onClick={() => void credentials.refetch()}>
                            重试
                          </Button>
                        }
                      />
                    )}
                    {!credentials.isPending &&
                    !credentials.isError &&
                    (credentials.data?.length ?? 0) === 0 ? (
                      <Typography.Text type="secondary">
                        暂无凭据
                      </Typography.Text>
                    ) : null}
                  </div>
                </section>

                <section className={styles.robotDetailSection}>
                  <header>
                    <span>
                      <UploadCloud size={15} aria-hidden="true" />
                      当前项目近期上传
                    </span>
                    <Button
                      type="link"
                      size="small"
                      href={`${routes.uploadRecords.build()}?robotId=${encodeURIComponent(selectedIdentity.robot_id)}`}
                    >
                      打开记录
                    </Button>
                  </header>
                  <div className={styles.robotUploadHistory}>
                    {(uploads.data?.items ?? []).slice(0, 5).map((upload) => (
                      <div key={upload.upload_id}>
                        <span>
                          <code>{upload.target.collection_task_id}</code>
                          <small>
                            {upload.source_format} ·{" "}
                            {shortDate(upload.created_at)}
                          </small>
                        </span>
                        <Tag
                          color={
                            upload.state === "COMMITTED" ? "green" : "blue"
                          }
                        >
                          {upload.state}
                        </Tag>
                      </div>
                    ))}
                    {uploads.isError && (
                      <Alert
                        type="error"
                        title="上传记录暂不可用"
                        action={
                          <Button onClick={() => void uploads.refetch()}>
                            重试
                          </Button>
                        }
                      />
                    )}
                    {!uploads.isPending &&
                    !uploads.isError &&
                    (uploads.data?.items.length ?? 0) === 0 ? (
                      <Typography.Text type="secondary">
                        暂无上传
                      </Typography.Text>
                    ) : null}
                  </div>
                </section>
              </div>

              {rejectedAttempts.length > 0 ? (
                <Alert
                  type="warning"
                  showIcon
                  title={`最近有 ${rejectedAttempts.length} 次失败尝试`}
                  description={rejectedAttempts
                    .slice(0, 3)
                    .map(
                      (attempt) =>
                        captureProblemLabels[attempt.failure_code ?? ""] ??
                        `${attempt.failure_stage}: ${attempt.failure_code ?? "UNKNOWN"}`,
                    )
                    .join("；")}
                />
              ) : null}
            </div>
          ) : null}
        </div>
      )}

      {activeError ? (
        <Alert type="error" showIcon title={errorMessage(activeError)} />
      ) : null}

      <RobotIdentityModals
        scope={scope}
        canManage={canManage}
        selectedIdentity={selectedIdentity}
        availableRobots={availableRobots}
        robotsLoading={organizationRobots.isPending}
        createOpen={createOpen}
        setCreateOpen={setCreateOpen}
        createRobotId={createRobotId}
        setCreateRobotId={setCreateRobotId}
        createFormats={createFormats}
        setCreateFormats={setCreateFormats}
        createIdentity={createIdentity}
        onCreatedIdentity={(nextId) => {
          setSelectedIdentityId(nextId);
          setCreateOpen(false);
          openCredential("issue");
        }}
        policyDraft={policyDraft}
        setPolicyDraft={setPolicyDraft}
        updateIdentity={updateIdentity}
        credentialMode={credentialMode}
        setCredentialMode={setCredentialMode}
        credentialExpiry={credentialExpiry}
        setCredentialExpiry={setCredentialExpiry}
        credentialKey={credentialKey}
        issuedCredential={issuedCredential}
        setIssuedCredential={setIssuedCredential}
        copied={copied}
        setCopied={setCopied}
        closeCredential={closeCredential}
        issueCredential={issueCredential}
        deleteTarget={deleteTarget}
        setDeleteTarget={setDeleteTarget}
        deleteIdentity={deleteIdentity}
        onDeletedIdentity={() => {
          setSelectedIdentityId(null);
          setIssuedCredential(null);
          setCredentialMode(null);
          issueCredential.reset();
        }}
        stateConfirmation={stateConfirmation}
        setStateConfirmation={setStateConfirmation}
        enableIdentity={enableIdentity}
        disableIdentity={disableIdentity}
        deleteCredentialId={deleteCredentialId}
        setDeleteCredentialId={setDeleteCredentialId}
        deleteCredential={deleteCredential}
        revokeCredentialId={revokeCredentialId}
        setRevokeCredentialId={setRevokeCredentialId}
        revokeCredential={revokeCredential}
      />
    </section>
  );
}
