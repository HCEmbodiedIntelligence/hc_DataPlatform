import { describe, expect, it } from "vitest";
import type { ModelQcEpisodeItem } from "./model-qc-api";
import {
  formatModelQcItemDetail,
  formatModelQcReason,
  formatModelQcReasonList,
  MODEL_QC_TIER_META,
  summarizeModelQcItemReason,
} from "./model-qc-labels";

describe("model-qc-labels", () => {
  it("maps all tiers to Chinese labels", () => {
    expect(MODEL_QC_TIER_META["A-Standard"].label).toBe("合格（标准）");
    expect(MODEL_QC_TIER_META["A-Recovery"].label).toBe("合格（含纠错）");
    expect(MODEL_QC_TIER_META.Review.label).toBe("待复核");
    expect(MODEL_QC_TIER_META.Reject.label).toBe("不合格");
  });

  it("translates backend reason codes and preserves Chinese text", () => {
    expect(formatModelQcReason("l3_task_failed")).toBe("任务未完成");
    expect(formatModelQcReason("l1_tracking_runaway")).toBe("机械臂跟踪偏差过大");
    expect(formatModelQcReason("检测到失败后重试恢复")).toBe("检测到失败后重试恢复");
    expect(formatModelQcReason("custom_code")).toBe("未通过项（custom_code）");
    expect(
      formatModelQcReasonList(["l3_task_failed", "l3_task_failed", "l3_empty_scene"]),
    ).toEqual(["任务未完成", "画面为空场景"]);
  });

  it("summarizes and formats episode detail with confidence and cluster", () => {
    const item: ModelQcEpisodeItem = {
      dataset_id: "ds-1",
      episode_id: "ep-1",
      data_version_id: "dv-1",
      source_file_name: "teleop_001",
      task_id: "task-1",
      fps: 30,
      tier: "Reject",
      tier_reasons: ["l3_task_failed"],
      l1: {
        passed: true,
        hard_reject_reasons: [],
        flags: [],
        nan_inf_count: 0,
        video_frame_mismatches: {},
        max_dt_sec: 0.033,
        dead_frame_cameras: [],
        brightness_issue_cameras: [],
        max_obs_jump_rad: 0.05,
        max_act_jump_rad: 0.05,
        max_tracking_runaway_sec: 0,
        start_pose_max_dev_rad: 0.02,
      },
      l2: null,
      l3: {
        executed: true,
        skipped_reason: null,
        task_success: false,
        confidence: 0.92,
        has_recovery: false,
        start_scene_valid: true,
        visual_anomaly: "none",
        object_cluster: "红色料框",
        progress_scores: [0.1, 0.2],
        progress_recovery_triggered: false,
        sampled_frame_indices: [0, 10],
        reasoning: "机械臂未抓起目标物品",
      },
      error: null,
    };
    expect(summarizeModelQcItemReason(item)).toBe("任务未完成");
    expect(formatModelQcItemDetail(item)).toContain("任务未完成");
    expect(formatModelQcItemDetail(item)).toContain("机械臂未抓起目标物品");
    expect(formatModelQcItemDetail(item)).toContain("置信度：92%");
    expect(formatModelQcItemDetail(item)).toContain("目标物：红色料框");
  });
});
