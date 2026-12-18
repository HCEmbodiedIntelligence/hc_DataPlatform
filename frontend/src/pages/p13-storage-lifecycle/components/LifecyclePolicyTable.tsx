import type { ColumnDef } from "@tanstack/react-table";
import { Button, Space } from "antd";
import { LockKeyhole, ShieldCheck } from "lucide-react";
import { useMemo } from "react";
import { DataTable, StatusTag } from "../../../shared/ui";
import { cachePolicies, cacheRule, isCacheAction } from "../cache-policies";
import {
  actionLabels,
  categoryLabels,
  protectedRoles,
  roleLabels,
  stateLabels,
  type ConfirmAction,
  type LifecyclePolicy,
  type ObjectRole,
} from "../lifecycle-labels";
import styles from "../styles.module.css";

export function LifecycleProtectionSummary() {
  const protectedObjects = [
    { key: "raw", label: "原始采集数据", detail: "源数据不可物理清理" },
    { key: "manifest", label: "数据清单", detail: "采集事实永久保留" },
    { key: "published", label: "已发布数据清单", detail: "发布血缘永久保留" },
  ] as const;

  return (
    <section
      className={styles.protectionSummary}
      aria-labelledby="lifecycle-protection-title"
    >
      <div className={styles.protectionHeading}>
        <ShieldCheck aria-hidden="true" size={17} />
        <h3 id="lifecycle-protection-title">保护状态</h3>
        <span>自动缓存策略按保留期执行；其他物理操作独立审批</span>
      </div>
      <div className={styles.protectionItems}>
        {protectedObjects.map((item) => (
          <div className={styles.protectionItem} key={item.key}>
            <LockKeyhole aria-hidden="true" size={15} />
            <span>
              <strong>{item.label}</strong>
              <small>{item.detail}</small>
            </span>
          </div>
        ))}
      </div>
    </section>
  );
}

function PolicyTarget({ policy }: Readonly<{ policy: LifecyclePolicy }>) {
  return (
    <span className={styles.cellStack}>
      <span>{isCacheAction(policy.action) ? cachePolicies[policy.action].label : categoryLabels[policy.business_category]}</span>
      <small>{roleLabels[policy.object_role]}</small>
      <ProtectionState role={policy.object_role} />
    </span>
  );
}

function ProtectionState({ role }: Readonly<{ role: ObjectRole }>) {
  const protectedTarget = protectedRoles.has(role);
  return (
    <span
      className={styles.protectionCell}
      data-protected={protectedTarget || undefined}
    >
      {protectedTarget ? <LockKeyhole aria-hidden="true" size={14} /> : null}
      {protectedTarget ? "永久保护" : "受策略约束"}
    </span>
  );
}

interface PolicyTableProps {
  items: readonly LifecyclePolicy[];
  canManage: boolean;
  refreshing: boolean;
  onEdit: (policy: LifecyclePolicy) => void;
  onConfirm: (action: ConfirmAction) => void;
}

export function LifecyclePolicyTable({
  items,
  canManage,
  refreshing,
  onEdit,
  onConfirm,
}: Readonly<PolicyTableProps>) {
  const columns = useMemo<readonly ColumnDef<LifecyclePolicy, unknown>[]>(
    () => [
      {
        id: "name",
        header: "策略名称",
        size: 160,
        cell: ({ row }) => (
          <span className={styles.cellStack}>
            <strong title={`策略标识：${row.original.policy_id}`}>{row.original.name}</strong>
          </span>
        ),
      },
      {
        id: "target",
        header: "目标 / 保护",
        size: 124,
        cell: ({ row }) => <PolicyTarget policy={row.original} />,
      },
      {
        id: "rule",
        header: "动作 / 规则",
        size: 108,
        cell: ({ row }) => (
          <span className={styles.cellStack}>
            <span>{actionLabels[row.original.action]}</span>
            <small>
              {row.original.action === "CLEAN_INVENTORY_DETAILS" && row.original.minimum_age_days === 0 ? "仅保留最新一轮明细" : `${cacheRule(row.original.action)?.clock ?? "≥"} ${row.original.minimum_age_days} 天`} · P{row.original.priority} ·
              v{row.original.version}
            </small>
          </span>
        ),
      },
      {
        id: "state",
        header: "状态",
        size: 70,
        cell: ({ row }) => (
          <StatusTag
            status={row.original.state}
            label={stateLabels[row.original.state]}
            tone={
              row.original.state === "ENABLED"
                ? "success"
                : row.original.state === "PAUSED"
                  ? "warning"
                  : "neutral"
            }
          />
        ),
      },
      {
        id: "actions",
        header: "操作",
        size: 168,
        cell: ({ row }) => (
          <Space className={styles.policyActions} size={4} wrap={false}>
            <Button
              size="small"
              aria-label="编辑策略"
              disabled={!canManage}
              onClick={() => onEdit(row.original)}
            >
              编辑
            </Button>
            {row.original.state === "ENABLED" ? (
              <Button
                size="small"
                aria-label="暂停策略"
                disabled={!canManage}
                onClick={() =>
                  onConfirm({ kind: "pause", policy: row.original })
                }
              >
                暂停
              </Button>
            ) : (
              <Button
                size="small"
                type="primary"
                aria-label="启用策略"
                disabled={!canManage}
                onClick={() =>
                  onConfirm({ kind: "enable", policy: row.original })
                }
              >
                启用
              </Button>
            )}
            <Button
              size="small"
              danger
              aria-label="删除策略"
              disabled={!canManage || row.original.state === "ENABLED"}
              title={
                row.original.state === "ENABLED"
                  ? "已启用策略必须先暂停"
                  : undefined
              }
              onClick={() =>
                onConfirm({ kind: "delete", policy: row.original })
              }
            >
              删除
            </Button>
          </Space>
        ),
      },
    ],
    [canManage, onConfirm, onEdit],
  );

  return (
    <DataTable
      data={items}
      columns={columns}
      getRowId={(policy) => policy.policy_id}
      caption="生命周期策略列表"
      state={refreshing ? "loading" : undefined}
    />
  );
}
