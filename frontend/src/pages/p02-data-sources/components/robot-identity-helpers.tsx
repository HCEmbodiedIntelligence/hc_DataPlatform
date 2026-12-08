import {
  ChevronRight,
  Fingerprint,
  KeyRound,
  ShieldCheck,
  UploadCloud,
} from "lucide-react";
import type {
  RobotIdentity,
  RobotUploadPolicy,
} from "../../../features/robot-ingest/model";
import { isDomainError } from "../../../shared/api/domain-error";
import styles from "../styles.module.css";

export const formatOptions = [
  { label: "LeRobot v3", value: "LEROBOT_V3" },
  { label: "连续采集包", value: "CAPTURE_BUNDLE" },
  { label: "MCAP", value: "MCAP" },
];

export const bytesPerGiB = 1024 ** 3;

export interface PolicyDraft {
  readonly allowedFormats: readonly string[];
  readonly maxAssetGiB: number;
  readonly maxBatchGiB: number;
  readonly maxAssets: number;
  readonly partAuthorizationMinutes: number;
  readonly retentionHours: number;
  readonly requireSha256: boolean;
  readonly requireCrc64: boolean;
}

export function draftFrom(identity: RobotIdentity): PolicyDraft {
  return {
    allowedFormats: identity.allowed_formats,
    maxAssetGiB: identity.upload_policy.max_asset_size_bytes / bytesPerGiB,
    maxBatchGiB: identity.upload_policy.max_batch_size_bytes / bytesPerGiB,
    maxAssets: identity.upload_policy.max_assets,
    partAuthorizationMinutes:
      identity.upload_policy.part_authorization_ttl_seconds / 60,
    retentionHours: identity.upload_policy.session_retention_hours,
    requireSha256: identity.upload_policy.require_sha256,
    requireCrc64: identity.upload_policy.require_crc64,
  };
}

export function policyFrom(
  identity: RobotIdentity,
  draft: PolicyDraft,
): RobotUploadPolicy {
  return {
    ...identity.upload_policy,
    max_asset_size_bytes: Math.round(draft.maxAssetGiB * bytesPerGiB),
    max_batch_size_bytes: Math.round(draft.maxBatchGiB * bytesPerGiB),
    max_assets: draft.maxAssets,
    part_authorization_ttl_seconds: Math.round(
      draft.partAuthorizationMinutes * 60,
    ),
    session_retention_hours: draft.retentionHours,
    require_sha256: draft.requireSha256,
    require_crc64: draft.requireCrc64,
  };
}

export function shortDate(value: string | null): string {
  if (!value) return "暂无";
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return value;
  return new Intl.DateTimeFormat("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).format(parsed);
}

export function formatDuration(nanoseconds: number): string {
  const hours = nanoseconds / 3_600_000_000_000;
  if (hours >= 1) return `${hours.toFixed(hours >= 10 ? 0 : 1)} 小时`;
  return `${Math.round(nanoseconds / 60_000_000_000)} 分钟`;
}

export function errorMessage(error: unknown): string | null {
  if (!error) return null;
  if (!isDomainError(error)) return "操作未完成，请稍后重试。";
  return error.requestId
    ? `${error.message}（请求 ID：${error.requestId}）`
    : error.message;
}

export function StatusDot({ active }: { readonly active: boolean }) {
  return (
    <span
      className={active ? styles.identityDotActive : styles.identityDotMuted}
      aria-hidden="true"
    />
  );
}

export function AuthChain({
  identity,
}: {
  readonly identity: RobotIdentity | null;
}) {
  const steps = [
    {
      icon: <Fingerprint size={17} />,
      label: "组织级身份",
      value: identity
        ? identity.state === "ENABLED"
          ? "已启用"
          : "已停用"
        : "选择机器人",
      active: identity?.state === "ENABLED",
    },
    {
      icon: <KeyRound size={17} />,
      label: "平台凭据",
      value: identity
        ? identity.credential_revision > 0
          ? `版本 v${identity.credential_revision}`
          : "待签发"
        : "—",
      active: Boolean(identity && identity.credential_revision > 0),
    },
    {
      icon: <ShieldCheck size={17} />,
      label: "任务解析",
      value: "Task ID 定位归属",
      active: true,
    },
    {
      icon: <UploadCloud size={17} />,
      label: "Raw 直传",
      value: "分片可恢复",
      active: true,
    },
  ];
  return (
    <div className={styles.identityChain} aria-label="机器人上传认证链">
      {steps.map((step, index) => (
        <div className={styles.identityChainStep} key={step.label}>
          <span className={styles.identityChainIcon} aria-hidden="true">
            {step.icon}
          </span>
          <span>
            <small>{step.label}</small>
            <strong>{step.value}</strong>
          </span>
          <StatusDot active={step.active} />
          {index < steps.length - 1 ? (
            <ChevronRight
              className={styles.identityChainArrow}
              size={15}
              aria-hidden="true"
            />
          ) : null}
        </div>
      ))}
    </div>
  );
}

export function Metric({
  label,
  value,
}: {
  readonly label: string;
  readonly value: string;
}) {
  return (
    <div className={styles.robotMetric}>
      <span>{label}</span>
      <strong>{value}</strong>
    </div>
  );
}
