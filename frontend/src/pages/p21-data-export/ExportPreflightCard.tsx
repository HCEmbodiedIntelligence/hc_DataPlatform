import { useEffect, useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Alert, Skeleton, Space, Tag } from "antd";
import { AlertTriangle, CheckCircle2, ShieldCheck } from "lucide-react";
import type { Scope } from "../../shared/scope/model";
import {
  loadExportPreflightPreview,
  type BatchMode,
  type PackageData,
} from "../../features/exports/package-deliveries";

export interface ExportPreflightCardProps {
  readonly scope: Scope | null;
  readonly selections: readonly PackageData[];
  readonly mode: BatchMode;
  readonly mergeGripperIntoAction: boolean;
  readonly includeWaist: boolean;
  readonly valSplitRatio: number | null;
  readonly taskInstructionLang?: "en" | "zh";
}

export function ExportPreflightCard({
  scope,
  selections,
  mode,
  mergeGripperIntoAction,
  includeWaist,
  valSplitRatio,
  taskInstructionLang = "en",
}: Readonly<ExportPreflightCardProps>) {
  const signature = useMemo(
    () =>
      JSON.stringify({
        ids: selections.map((s) => s.data_version_id),
        mode,
        mergeGripperIntoAction,
        includeWaist,
        valSplitRatio,
        taskInstructionLang,
      }),
    [selections, mode, mergeGripperIntoAction, includeWaist, valSplitRatio, taskInstructionLang],
  );
  const [debouncedSig, setDebouncedSig] = useState(signature);
  useEffect(() => {
    const timer = window.setTimeout(() => setDebouncedSig(signature), 250);
    return () => window.clearTimeout(timer);
  }, [signature]);

  const isLeRobot = mode === "lerobot" || mode === "lerobot_rgbd";
  const enabled = Boolean(scope) && selections.length > 0 && isLeRobot && signature === debouncedSig;

  const query = useQuery({
    queryKey: ["export-preflight-preview", scope, debouncedSig],
    enabled,
    staleTime: 30_000,
    queryFn: ({ signal }) =>
      loadExportPreflightPreview(
        scope!,
        {
          members: selections,
          mode,
          mergeGripperIntoAction,
          includeWaist,
          valSplitRatio,
          taskInstructionLang,
        },
        signal,
      ),
  });

  if (!scope || !selections.length || !isLeRobot) return null;

  const preview = query.data;
  return (
    <section
      aria-label="导出前自检预览"
      style={{
        border: "1px solid var(--hc-color-border, #e5e7eb)",
        borderRadius: 8,
        padding: 12,
        background: "var(--hc-color-surface-subtle, #f9fafb)",
        display: "flex",
        flexDirection: "column",
        gap: 8,
        fontSize: 12,
      }}
    >
      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
        <strong style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: 13 }}>
          <ShieldCheck size={14} aria-hidden="true" />
          导出前自检预览（只读）
        </strong>
        {preview ? (
          <Tag color={preview.static_joints.length || preview.scene_fingerprint_mismatch || preview.pending_deletion_episode_count > 0 || preview.latest_model_qc_reject_episode_count > 0 ? "warning" : "success"} style={{ marginInlineEnd: 0 }}>
            {preview.robot_type} · {preview.fps ?? "?"} fps
          </Tag>
        ) : null}
      </div>

      {query.isPending || signature !== debouncedSig ? (
        <Skeleton active title={false} paragraph={{ rows: 2 }} />
      ) : query.error ? (
        <Alert
          type="warning"
          showIcon
          title="预检暂不可用"
          description={query.error instanceof Error ? query.error.message : "请稍后重试"}
        />
      ) : preview ? (
        <>
          <div style={{ display: "grid", gridTemplateColumns: "auto 1fr", gap: "4px 10px", alignItems: "center" }}>
            <span style={{ color: "var(--hc-color-text-secondary, #6b7280)" }}>实际维度</span>
            <span data-testid="preflight-dims">
              <strong>
                state[{preview.state_dim ?? "?"}] / action[{preview.action_dim ?? "?"}]
              </strong>
              {preview.stripped_waist_joints.length > 0 ? (
                <span style={{ color: "var(--hc-color-text-secondary, #6b7280)", marginLeft: 6 }}>
                  （已剔除 {preview.stripped_waist_joints.length} 个腰部轴）
                </span>
              ) : null}
            </span>

            <span style={{ color: "var(--hc-color-text-secondary, #6b7280)" }}>已审裁剪</span>
            <span data-testid="preflight-exclusions">
              {preview.approved_exclusions_episode_count > 0 ? (
                <Tag color="blue" style={{ marginInlineEnd: 0 }}>
                  生效 {preview.approved_exclusions_episode_count}/{preview.selected_episodes} 条
                  （{preview.approved_exclusions_span_count} 段 · {preview.approved_exclusions_frame_count} 帧）
                </Tag>
              ) : (
                <span>0 条（无已审裁剪区间）</span>
              )}
            </span>

            {preview.pending_deletion_episode_count > 0 || preview.latest_model_qc_reject_episode_count > 0 ? (
              <>
                <span style={{ color: "var(--hc-color-text-secondary, #6b7280)" }}>风险样本</span>
                <Space size={4} wrap data-testid="preflight-risk-episodes">
                  {preview.pending_deletion_episode_count > 0 ? (
                    <Tag color="warning" style={{ marginInlineEnd: 0 }}>
                      待删除审核 {preview.pending_deletion_episode_count} 条
                    </Tag>
                  ) : null}
                  {preview.latest_model_qc_reject_episode_count > 0 ? (
                    <Tag color="error" style={{ marginInlineEnd: 0 }}>
                      模型质检 Reject {preview.latest_model_qc_reject_episode_count} 条
                    </Tag>
                  ) : null}
                </Space>
              </>
            ) : null}

            <span style={{ color: "var(--hc-color-text-secondary, #6b7280)" }}>死轴预警</span>
            <span data-testid="preflight-static-joints">
              {preview.static_joints.length === 0 ? (
                <Tag color="success" icon={<CheckCircle2 size={12} style={{ marginRight: 4 }} />} style={{ marginInlineEnd: 0 }}>
                  未命中 static_joints 死轴（抽样 {preview.sampled_episodes} 条）
                </Tag>
              ) : (
                <Space size={4} wrap>
                  <Tag color="warning" icon={<AlertTriangle size={12} style={{ marginRight: 4 }} />} style={{ marginInlineEnd: 0 }}>
                    命中 {preview.static_joints.length} 轴
                  </Tag>
                  {preview.static_joints.slice(0, 4).map((j) => (
                    <code key={j.index} title={`std=${j.std_rad} rad`}>
                      {j.name}({j.std_rad})
                    </code>
                  ))}
                </Space>
              )}
            </span>

            {preview.scene_fingerprints.length > 0 ? (
              <>
                <span style={{ color: "var(--hc-color-text-secondary, #6b7280)" }}>标定指纹</span>
                <span>
                  {preview.scene_fingerprint_mismatch ? (
                    <Tag color="error" style={{ marginInlineEnd: 0 }}>
                      检测到 {preview.scene_fingerprints.length} 个指纹混库风险
                    </Tag>
                  ) : (
                    <Tag color="default" style={{ marginInlineEnd: 0 }}>
                      {preview.scene_fingerprints[0]}
                    </Tag>
                  )}
                </span>
              </>
            ) : null}

            {preview.split_preview ? (
              <>
                <span style={{ color: "var(--hc-color-text-secondary, #6b7280)" }}>分层切分</span>
                <span data-testid="preflight-split">
                  <Tag color="geekblue" style={{ marginInlineEnd: 4 }}>
                    train {preview.split_preview.train_count}
                  </Tag>
                  <Tag color="purple" style={{ marginInlineEnd: 0 }}>
                    val {preview.split_preview.val_count}（{Math.round(preview.split_preview.val_split_ratio * 100)}%）
                  </Tag>
                  {preview.split_preview.val_count > 0 ? (
                    <div
                      data-testid="preflight-split-hint"
                      style={{
                        fontSize: 11,
                        lineHeight: 1.45,
                        color: "var(--hc-color-text-secondary, #6b7280)",
                        marginTop: 4,
                      }}
                    >
                      LeRobot 0.7.2 的 <code>lerobot-train</code> 默认读取全量 episode（不会自动忽略{" "}
                      <code>val</code>）。开训时请按 <code>meta/info.json[&quot;splits&quot;][&quot;train&quot;]</code>（
                      <code>0:{preview.split_preview.train_count}</code>）显式传 <code>--dataset.episodes</code>，或按{" "}
                      <code>meta/split_manifest.json</code> 传 <code>--dataset.exclude_episodes</code>。
                    </div>
                  ) : null}
                </span>
              </>
            ) : null}

            {preview.resolved_task_instructions.length > 0 ? (
              <>
                <span style={{ color: "var(--hc-color-text-secondary, #6b7280)" }}>tasks 指令</span>
                <span
                  title={preview.resolved_task_instructions.join(" | ")}
                  style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}
                >
                  {preview.resolved_task_instructions[0]}
                  {preview.resolved_task_instructions.length > 1
                    ? ` 等 ${preview.resolved_task_instructions.length} 条`
                    : ""}
                </span>
              </>
            ) : null}
          </div>

          {preview.warnings.length > 0 ? (
            <Alert
              data-testid="preflight-warnings"
              type="warning"
              showIcon
              title="导出前提示"
              description={
                <ul style={{ margin: 0, paddingLeft: 16 }}>
                  {preview.warnings.map((warning) => (
                    <li key={warning}>{warning}</li>
                  ))}
                </ul>
              }
            />
          ) : null}
        </>
      ) : null}
    </section>
  );
}
