import { useMemo, useState } from "react";
import { Alert, Button, Card, Modal } from "antd";
import type { DatasetId } from "../../../entities/dataset";
import type {
  DatasetVersion,
  DatasetVersionId,
} from "../../../entities/dataset-version";
import {
  useApproveReviewMutation,
  useReturnReviewMutation,
  useReviewChecksMutation,
  type ResourceActionVm,
  type VersionBootstrapVm,
} from "../../../features/datasets/api";
import { RegionState } from "../../../features/datasets/components/RegionState";
import { buildSuccessorDraftPendingLink } from "../../../features/datasets/pending-links";
import {
  canRunReviewMutation,
  getReviewStatePolicy,
} from "../../../features/datasets/review-state-machine";
import { isDomainError } from "../../../shared/api/domain-error";
import {
  formatTimeRange,
  nanosecondsToSecondsInput,
  secondsInputToNanoseconds,
} from "../../../shared/lib/metric-presentation";
import { DangerConfirmModal } from "../../../shared/ui";
import styles from "../styles.module.css";
import {
  idempotencyKey,
  JobStatus,
  MutationError,
  rangeIsValid,
  type Severity,
} from "./VersionDetailShared";

export interface VersionReviewSectionProps {
  readonly active: boolean;
  readonly datasetId: DatasetId;
  readonly versionId: DatasetVersionId;
  readonly version: DatasetVersion;
  readonly returnLineage: VersionBootstrapVm["returnLineage"];
  readonly reviewAction: ResourceActionVm | undefined;
  readonly canReview: boolean;
  readonly canPublish: boolean;
  readonly scopeKey: string;
  readonly jobId: string | null;
  readonly onJobStarted: (jobId: string) => void;
  readonly onNavigate: (to: string) => void;
}

export function VersionReviewSection({
  active,
  datasetId,
  versionId,
  version,
  returnLineage,
  reviewAction,
  canReview,
  canPublish,
  scopeKey,
  jobId,
  onJobStarted,
  onNavigate,
}: Readonly<VersionReviewSectionProps>) {
  const policy = getReviewStatePolicy(version.status, version.deliveryStatus);
  const checks = useReviewChecksMutation();
  const approveMutation = useApproveReviewMutation();
  const returnMutation = useReturnReviewMutation();
  const [approveOpen, setApproveOpen] = useState(false);
  const [returnOpen, setReturnOpen] = useState(false);
  const [returnConfirmOpen, setReturnConfirmOpen] = useState(false);
  const [approveIntentKey, setApproveIntentKey] = useState<string | null>(null);
  const [returnIntentKey, setReturnIntentKey] = useState<string | null>(null);
  const [returnResult, setReturnResult] = useState<Awaited<
    ReturnType<typeof returnMutation.mutateAsync>
  > | null>(null);
  const [note, setNote] = useState("");
  const [severity, setSeverity] = useState<Severity>("HIGH");
  const [findingType, setFindingType] = useState("");
  const [selectedRevisionId, setSelectedRevisionId] = useState("");
  const [selectedStreamId, setSelectedStreamId] = useState("");
  const [startSeconds, setStartSeconds] = useState("0");
  const [endSeconds, setEndSeconds] = useState("0.000000001");
  const [checksPreparedAt, setChecksPreparedAt] = useState<string | null>(null);

  const startNs = secondsInputToNanoseconds(startSeconds) ?? "";
  const endNs = secondsInputToNanoseconds(endSeconds) ?? "";

  const target = checks.data?.eligible_targets.find(
    (item) => item.output_revision_id === selectedRevisionId,
  );
  const stream = target?.streams.find(
    (item) => item.episode_stream_id === selectedStreamId,
  );
  const selectedFindingType = checks.data?.finding_catalog.finding_types.find(
    (item) => item.code === findingType,
  );
  const severityOptions = useMemo(() => {
    if (!checks.data || !selectedFindingType) return [] as readonly Severity[];
    const catalogOrder = checks.data.finding_catalog.severities.map(
      (item) => item.code,
    );
    return catalogOrder.filter((item) =>
      selectedFindingType.allowed_severities.includes(item),
    );
  }, [checks.data, selectedFindingType]);

  const checksCurrent = Boolean(
    checks.data &&
      checks.data.version_token === version.versionToken &&
      Date.parse(checks.data.review_token_expires_at) > Date.now(),
  );
  const checksScopeKey = checks.data
    ? `${checks.data.scope.organization_id}/${checks.data.scope.project_id}/${checks.data.scope.region_code}`
    : scopeKey;
  const canApprove =
    canReview &&
    canPublish &&
    canRunReviewMutation(policy, "APPROVE") &&
    checksCurrent &&
    checks.data?.blockers.length === 0;
  const canReturn =
    canReview && canRunReviewMutation(policy, "RETURN") && checksCurrent;
  const noteLengthValid = Boolean(
    checks.data &&
      note.trim().length >= checks.data.finding_catalog.note_min_length &&
      note.trim().length <= checks.data.finding_catalog.note_max_length,
  );
  const findingValid = Boolean(
    stream &&
      selectedFindingType &&
      severityOptions.includes(severity) &&
      noteLengthValid &&
      rangeIsValid(startNs, endNs, stream.t_start_ns, stream.t_end_ns),
  );
  const returnBlockedReasons = [
    ...(!checksCurrent ? ["Review Token 已过期或 Version Token 已变化"] : []),
    ...(!target ? ["请选择预检返回的 Output Revision"] : []),
    ...(!stream ? ["请选择预检返回的 Episode Stream"] : []),
    ...(!selectedFindingType ? ["请选择当前目录中的 Finding 类型"] : []),
    ...(!severityOptions.includes(severity)
      ? ["严重级别不属于当前 Finding 类型"]
      : []),
    ...(!noteLengthValid
      ? [
          `说明长度必须在 ${checks.data?.finding_catalog.note_min_length ?? 1}–${checks.data?.finding_catalog.note_max_length ?? 8192} 字符之间`,
        ]
      : []),
    ...(stream &&
    !rangeIsValid(startNs, endNs, stream.t_start_ns, stream.t_end_ns)
      ? [
          `时间范围必须位于 ${formatTimeRange(stream.t_start_ns, stream.t_end_ns)} 内，且开始时间早于结束时间`,
        ]
      : []),
  ];

  const runChecks = () =>
    checks.mutate(
      { datasetId, versionId, etag: version.etag },
      {
        onSuccess: (result) => {
          setChecksPreparedAt(new Date().toISOString());
          const firstTarget =
            result.eligible_targets.length === 1
              ? result.eligible_targets[0]
              : undefined;
          const firstStream =
            firstTarget?.streams.length === 1
              ? firstTarget.streams[0]
              : undefined;
          const firstType = result.finding_catalog.finding_types[0];
          setSelectedRevisionId(firstTarget?.output_revision_id ?? "");
          setSelectedStreamId(firstStream?.episode_stream_id ?? "");
          setStartSeconds(
            nanosecondsToSecondsInput(firstStream?.t_start_ns ?? "0"),
          );
          setEndSeconds(
            nanosecondsToSecondsInput(firstStream?.t_end_ns ?? "1"),
          );
          setFindingType(firstType?.code ?? "");
          setSeverity(
            firstType?.allowed_severities[0] ??
              result.finding_catalog.severities[0]?.code ??
              "HIGH",
          );
          setApproveIntentKey(null);
          setReturnIntentKey(null);
          approveMutation.reset();
          returnMutation.reset();
        },
      },
    );

  const openApprove = () => {
    if (!canApprove) return;
    setApproveIntentKey(idempotencyKey("review-approve"));
    setApproveOpen(true);
  };

  const openReturn = () => {
    if (!canReturn) return;
    setReturnIntentKey(idempotencyKey("review-return"));
    setReturnOpen(true);
  };

  const confirmApprove = () => {
    if (!checks.data || !approveIntentKey || !canApprove) return;
    approveMutation.mutate(
      {
        datasetId,
        versionId,
        etag: version.etag,
        idempotencyKey: approveIntentKey,
        command: {
          expected_status: "REVIEWING",
          review_token: checks.data.review_token,
        },
      },
      {
        onSuccess: (result) => {
          setApproveOpen(false);
          setApproveIntentKey(null);
          onJobStarted(result.jobId);
        },
      },
    );
  };

  const confirmReturn = () => {
    if (!checks.data || !target || !stream || !returnIntentKey || !findingValid)
      return;
    returnMutation.mutate(
      {
        datasetId,
        versionId,
        expectedSourceDraftId: checks.data.source_draft_id,
        etag: version.etag,
        idempotencyKey: returnIntentKey,
        command: {
          expected_status: "REVIEWING",
          review_token: checks.data.review_token,
          finding_catalog_version: checks.data.finding_catalog.version,
          findings: [
            {
              output_revision_id: target.output_revision_id,
              episode_stream_id: stream.episode_stream_id,
              start_ns: startNs,
              end_ns: endNs,
              finding_type: findingType,
              severity,
              note: note.trim(),
            },
          ],
        },
      },
      {
        onSuccess: (result) => {
          setReturnOpen(false);
          setReturnConfirmOpen(false);
          setReturnIntentKey(null);
          setReturnResult(result);
        },
      },
    );
  };

  return (
    <>
      {active ? (
        <section className={styles.section}>
          <div className={styles.sectionHeader}>
            <div>
              <h2>Review 决定与 Findings</h2>
            </div>
            <div className={styles.actions}>
              <Button
                disabled={!canReview || checks.isPending}
                onClick={runChecks}
              >
                {checks.isPending ? "预检中…" : "运行 Review 预检"}
              </Button>
              <Button
                type="primary"
                disabled={!canApprove}
                onClick={openApprove}
              >
                复核通过
              </Button>
              <Button
                danger
                type="primary"
                disabled={!canReturn}
                onClick={openReturn}
              >
                退回
              </Button>
            </div>
          </div>
          {!canReview ? (
            <RegionState
              state={
                policy.unknownEnum ? "unknown-enum" : "feature-unavailable"
              }
              message={
                reviewAction?.blockedReasons
                  .map((reason) => reason.message)
                  .join("；") || policy.reason
              }
            />
          ) : null}
          {checks.isError ? (
            <MutationError error={checks.error} onRetry={runChecks} />
          ) : null}
          {checks.data ? (
            <div className={styles.stack}>
              <p>
                Catalog <code>{checks.data.finding_catalog.version}</code> ·
                Token 到期{" "}
                {new Date(checks.data.review_token_expires_at).toLocaleString()}
              </p>
              {!checksCurrent ? (
                <RegionState
                  state="conflict"
                  message="Review Token 已过期或 Version Token 已变化；请重新运行预检。"
                />
              ) : null}
              {checks.data.blockers.length ? (
                <Alert
                  type="warning"
                  showIcon
                  title="复核通过阻断原因"
                  description={
                    <ul>
                      {checks.data.blockers.map((item) => (
                        <li key={item.code}>
                          {item.code}：{item.message}
                        </li>
                      ))}
                    </ul>
                  }
                />
              ) : null}
            </div>
          ) : null}
          {returnResult && !returnLineage ? (
            <Card title="退回事务已完成" role="status">
              <p>
                Decision <code>{returnResult.reviewDecision.id}</code>
              </p>
              <p>
                Findings:{" "}
                {returnResult.reviewFindingIds.map((id) => (
                  <code key={id}>{id} </code>
                ))}
              </p>
              <p>
                Lineage: <code>{returnResult.supersedesDraftId}</code> →{" "}
                <code>{returnResult.successorDraftId}</code>
              </p>
              <Button
                type="primary"
                onClick={() =>
                  onNavigate(
                    buildSuccessorDraftPendingLink(
                      returnResult.successorDraftId,
                    ),
                  )
                }
              >
                继续返工
              </Button>
            </Card>
          ) : null}
          {returnLineage ? (
            <Card title="不可变退回事实">
              <p>
                Decision <code>{returnLineage.reviewDecisionId}</code>
              </p>
              <p>
                Findings:{" "}
                {returnLineage.reviewFindingIds.map((id) => (
                  <code key={id}>{id} </code>
                ))}
              </p>
              <p>
                Lineage: <code>{returnLineage.supersedesDraftId}</code> →{" "}
                <code>{returnLineage.successorDraftId}</code>
              </p>
              <Button
                type="primary"
                onClick={() =>
                  onNavigate(
                    buildSuccessorDraftPendingLink(
                      returnLineage.successorDraftId,
                    ),
                  )
                }
              >
                继续返工
              </Button>
            </Card>
          ) : null}
          {approveMutation.isError ? (
            <MutationError error={approveMutation.error} />
          ) : null}
          {returnMutation.isError ? (
            <MutationError
              error={returnMutation.error}
              onRetry={
                isDomainError(returnMutation.error) &&
                returnMutation.error.retryable
                  ? confirmReturn
                  : undefined
              }
            />
          ) : null}
          {jobId ? <JobStatus jobId={jobId} /> : null}
        </section>
      ) : null}

      <DangerConfirmModal
        open={approveOpen}
        title="确认复核通过"
        actionLabel="确认复核通过"
        resourceId={versionId}
        impact={[
          "创建不可变 ReviewDecision",
          "启动数据清单/发布异步任务",
          "Version 保持 REVIEWING，直到完整 Bootstrap 证明 READY",
        ]}
        blockers={checks.data?.blockers}
        preflight={
          checks.data && checksPreparedAt
            ? {
                preparedAt: checksPreparedAt,
                expiresAt: checks.data.review_token_expires_at,
                resourceVersion: checks.data.version_token,
                scopeKey: checksScopeKey,
              }
            : null
        }
        currentScopeKey={checksScopeKey}
        pending={approveMutation.isPending}
        conflict={
          isDomainError(approveMutation.error) &&
          (approveMutation.error.httpStatus === 409 ||
            approveMutation.error.httpStatus === 412)
            ? {
                status: approveMutation.error.httpStatus,
                code: approveMutation.error.code,
              }
            : null
        }
        onConfirm={confirmApprove}
        onCancel={() => {
          if (!approveMutation.isPending) {
            setApproveOpen(false);
            setApproveIntentKey(null);
          }
        }}
      />

      <Modal
        open={returnOpen}
        title="构造结构化 Finding"
        footer={[
          <Button
            key="cancel"
            onClick={() => {
              setReturnOpen(false);
              setReturnIntentKey(null);
            }}
          >
            取消
          </Button>,
          <Button
            key="next"
            danger
            type="primary"
            disabled={!findingValid || !canReturn}
            onClick={() => {
              setReturnOpen(false);
              setReturnConfirmOpen(true);
            }}
          >
            进入最终确认
          </Button>,
        ]}
        mask={{ closable: false }}
        onCancel={() => {
          setReturnOpen(false);
          setReturnIntentKey(null);
        }}
      >
        <div className={styles.reviewForm}>
          <label>
            Output Revision
            <select
              value={selectedRevisionId}
              onChange={(event) => {
                const nextTarget = checks.data?.eligible_targets.find(
                  (item) => item.output_revision_id === event.target.value,
                );
                const nextStream =
                  nextTarget?.streams.length === 1
                    ? nextTarget.streams[0]
                    : undefined;
                setSelectedRevisionId(event.target.value);
                setSelectedStreamId(nextStream?.episode_stream_id ?? "");
                setStartSeconds(
                  nanosecondsToSecondsInput(nextStream?.t_start_ns ?? "0"),
                );
                setEndSeconds(
                  nanosecondsToSecondsInput(nextStream?.t_end_ns ?? "1"),
                );
              }}
            >
              <option value="">请选择固定 Revision</option>
              {checks.data?.eligible_targets.map((item) => (
                <option
                  key={item.output_revision_id}
                  value={item.output_revision_id}
                >
                  {item.output_revision_id} · {item.episode_id}
                </option>
              ))}
            </select>
          </label>
          <label>
            Episode Stream
            <select
              value={selectedStreamId}
              onChange={(event) => {
                const nextStream = target?.streams.find(
                  (item) => item.episode_stream_id === event.target.value,
                );
                setSelectedStreamId(event.target.value);
                setStartSeconds(
                  nanosecondsToSecondsInput(nextStream?.t_start_ns ?? "0"),
                );
                setEndSeconds(
                  nanosecondsToSecondsInput(nextStream?.t_end_ns ?? "1"),
                );
              }}
            >
              <option value="">请选择稳定 Stream</option>
              {target?.streams.map((item) => (
                <option
                  key={item.episode_stream_id}
                  value={item.episode_stream_id}
                >
                  {item.channel_path} · {item.episode_stream_id}
                </option>
              ))}
            </select>
          </label>
          <label>
            Finding 类型
            <select
              value={findingType}
              onChange={(event) => {
                const next = checks.data?.finding_catalog.finding_types.find(
                  (item) => item.code === event.target.value,
                );
                setFindingType(event.target.value);
                setSeverity(next?.allowed_severities[0] ?? "HIGH");
              }}
            >
              {checks.data?.finding_catalog.finding_types.map((item) => (
                <option key={item.code} value={item.code}>
                  {item.label} ({item.code})
                </option>
              ))}
            </select>
          </label>
          <label>
            严重级别
            <select
              value={severity}
              onChange={(event) => setSeverity(event.target.value as Severity)}
            >
              {severityOptions.map((item) => (
                <option key={item} value={item}>
                  {checks.data?.finding_catalog.severities.find(
                    (entry) => entry.code === item,
                  )?.label ?? item}
                </option>
              ))}
            </select>
          </label>
          <label>
            开始时间（秒）
            <input
              inputMode="decimal"
              value={startSeconds}
              onChange={(event) => setStartSeconds(event.target.value)}
            />
          </label>
          <label>
            结束时间（秒）
            <input
              inputMode="decimal"
              value={endSeconds}
              onChange={(event) => setEndSeconds(event.target.value)}
            />
          </label>
          <label>
            说明
            <textarea
              required
              minLength={checks.data?.finding_catalog.note_min_length}
              maxLength={checks.data?.finding_catalog.note_max_length}
              value={note}
              onChange={(event) => setNote(event.target.value)}
            />
          </label>
          {stream ? (
            <small>
              合法范围：{formatTimeRange(stream.t_start_ns, stream.t_end_ns)}
            </small>
          ) : null}
          {returnBlockedReasons.length ? (
            <Alert
              type="warning"
              showIcon
              title="Finding 尚未满足提交条件"
              description={
                <ul>
                  {returnBlockedReasons.map((reason) => (
                    <li key={reason}>{reason}</li>
                  ))}
                </ul>
              }
            />
          ) : null}
        </div>
      </Modal>

      <DangerConfirmModal
        open={returnConfirmOpen}
        title="退回固定 Version"
        actionLabel="确认原子退回"
        resourceId={versionId}
        impact={[
          "当前 Version 进入终态 RETURNED",
          "Review Decision 与 Finding 永久不可变",
          "创建唯一 successor Draft；前端只使用响应 draftId 跳转",
        ]}
        blockers={
          findingValid
            ? []
            : returnBlockedReasons.map((message) => ({
                code: "FINDING_INVALID",
                message,
              }))
        }
        preflight={
          checks.data && checksPreparedAt
            ? {
                preparedAt: checksPreparedAt,
                expiresAt: checks.data.review_token_expires_at,
                resourceVersion: checks.data.version_token,
                scopeKey: checksScopeKey,
              }
            : null
        }
        currentScopeKey={checksScopeKey}
        pending={returnMutation.isPending}
        conflict={
          isDomainError(returnMutation.error) &&
          (returnMutation.error.httpStatus === 409 ||
            returnMutation.error.httpStatus === 412)
            ? {
                status: returnMutation.error.httpStatus,
                code: returnMutation.error.code,
              }
            : null
        }
        onConfirm={confirmReturn}
        onCancel={() => {
          if (!returnMutation.isPending) {
            setReturnConfirmOpen(false);
            setReturnIntentKey(null);
          }
        }}
      />
    </>
  );
}
