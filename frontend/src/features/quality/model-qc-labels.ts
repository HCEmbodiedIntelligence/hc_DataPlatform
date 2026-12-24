import type { EpisodeQcTier, ModelQcEpisodeItem } from "./model-qc-api";

export interface ModelQcTierMeta {
  readonly label: string;
  readonly shortLabel: string;
  readonly color: string;
  readonly description: string;
}

export const MODEL_QC_TIER_META: Record<EpisodeQcTier, ModelQcTierMeta> = {
  "A-Standard": {
    label: "合格（标准）",
    shortLabel: "合格",
    color: "green",
    description: "动作一次完成、画面正常",
  },
  "A-Recovery": {
    label: "合格（含纠错）",
    shortLabel: "合格·含纠错",
    color: "cyan",
    description: "中途失误后成功重抓恢复，对策略训练有高价值",
  },
  Review: {
    label: "待复核",
    shortLabel: "待复核",
    color: "gold",
    description: "模型置信度偏低或存在边界异常，建议人工查看回放",
  },
  Reject: {
    label: "不合格",
    shortLabel: "不合格",
    color: "error",
    description: "模型判定未通过，建议核查后剔除（不会自动删除原始数据）",
  },
};

export const MODEL_QC_REASON_LABELS: Record<string, string> = {
  l3_task_failed: "任务未完成",
  l3_heavy_occlusion: "画面严重遮挡",
  l3_empty_scene: "画面为空场景",
  l3_severe_blur_glare: "画面严重模糊或反光",
  l3_invalid_start_scene: "起始画面异常",
  l3_suspected_invalid_start: "疑似起始画面异常",
  l3_uncertain_confidence: "模型判定置信度偏低",
  l3_low_confidence: "模型置信度不足",
  l3_has_recovery: "含失败重抓纠错过程",
  l3_progress_curve_recovery: "进度回落后恢复完成（自动保护）",
  l1_l3_passed: "语义质检通过",
  l1_passed: "信号质检通过",
  l1_nan_inf: "关节或状态数值异常（NaN/Inf）",
  l1_non_monotonic_timestamp: "时间戳非单调递增",
  l1_timestamp_gap: "时间戳存在断帧间隔",
  l1_video_frame_mismatch: "视频帧数与状态步数不一致",
  l1_dead_frames: "存在连续死帧/画面卡住",
  l1_black_or_overexposed: "画面黑屏或严重过曝",
  l1_mid_joint_jump: "中段关节数值突变",
  l1_tracking_runaway: "机械臂跟踪偏差过大",
  l1_load_error: "数据包读取或解析失败",
  start_pose_outlier: "起始姿态偏离常规区间",
  startup_obs_spike: "起步静止区观测瞬跳",
  startup_action_spike: "起步静止区动作瞬跳",
  mid_action_jump: "中段动作指令跳变",
  startup_tracking_mismatch: "起步阶段跟踪偏差",
  l2_mid_stall: "动作中段长时间停顿",
  l2_no_motion: "整段无明显运动",
  l2_too_short: "有效帧数过短",
};

const CJK_RE = /[\u4e00-\u9fff]/u;

export function formatModelQcReason(code: string): string {
  const text = String(code ?? "").trim();
  if (!text) return "未说明原因";
  if (Object.prototype.hasOwnProperty.call(MODEL_QC_REASON_LABELS, text)) {
    return MODEL_QC_REASON_LABELS[text]!;
  }
  if (CJK_RE.test(text)) return text;
  return `未通过项（${text}）`;
}

export function formatModelQcReasonList(codes: readonly string[]): string[] {
  const seen = new Set<string>();
  const result: string[] = [];
  for (const code of codes) {
    const label = formatModelQcReason(code);
    if (!seen.has(label)) {
      seen.add(label);
      result.push(label);
    }
  }
  return result;
}

export function summarizeModelQcItemReason(
  item: Pick<ModelQcEpisodeItem, "error" | "tier_reasons" | "l1" | "l3">,
): string {
  if (item.error) return item.error;
  if (item.tier_reasons.length > 0) {
    return formatModelQcReasonList(item.tier_reasons).join("；");
  }
  if (item.l3?.reasoning) return item.l3.reasoning;
  if (item.l1.hard_reject_reasons.length > 0) {
    return formatModelQcReasonList(item.l1.hard_reject_reasons).join("；");
  }
  if (item.l1.flags.length > 0) {
    return formatModelQcReasonList(item.l1.flags).join("；");
  }
  return "检查通过";
}

export function formatModelQcItemDetail(item: ModelQcEpisodeItem): string {
  const parts: string[] = [];
  const summary = summarizeModelQcItemReason(item);
  if (summary) parts.push(summary);
  const reasoning = item.l3?.reasoning?.trim();
  if (reasoning && !summary.includes(reasoning)) {
    parts.push(`模型说明：${reasoning}`);
  }
  if (item.l3?.confidence != null) {
    parts.push(`置信度：${Math.round(item.l3.confidence * 100)}%`);
  }
  if (item.l3?.object_cluster) {
    parts.push(`目标物：${item.l3.object_cluster}`);
  }
  return parts.join(" · ");
}
