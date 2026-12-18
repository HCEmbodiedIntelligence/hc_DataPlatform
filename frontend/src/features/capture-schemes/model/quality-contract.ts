import { z } from "zod";
import type { components } from "../../../shared/api/generated/platform";
import { isQualityCode } from "../../../shared/lib/quality-presentation";

export const qualityCode = z.custom<components["schemas"]["QualityCode"]>(isQualityCode);


export const qualityDefaults = {
  timing: {
    minimum_frequency_ratio_risk: 0.9,
    minimum_frequency_ratio_reject: 0.75,
    minimum_coverage_ratio_risk: 0.95,
    minimum_coverage_ratio_reject: 0.8,
    maximum_gap_ns_risk: 100000000,
    maximum_gap_ns_reject: 1000000000,
    maximum_consecutive_missing_risk: 2,
    maximum_consecutive_missing_reject: 29,
    maximum_duplicate_timestamps_risk: 0,
    maximum_duplicate_timestamps_reject: null,
    maximum_backward_timestamps_reject: 0,
    maximum_drop_rate_risk: 0.001,
    maximum_drop_rate_reject: 0.05,
  },
  completeness: { minimum_ratio_risk: 0.98, minimum_ratio_reject: 0.8 },
  synchronization: {
    maximum_p95_offset_ns_risk: 25000000,
    maximum_p95_offset_ns_reject: 25000000,
    maximum_clock_drift_ms_per_min_risk: 0.6,
    maximum_clock_drift_ms_per_min_reject: 1.5,
  },
  image: {
    black_luma_threshold: 5,
    maximum_black_frame_ratio_risk: 0.02,
    maximum_black_frame_ratio_reject: 0.5,
    maximum_repeated_frame_ratio_risk: 0.05,
    maximum_repeated_frame_ratio_reject: 0.5,
    maximum_corrupt_frame_ratio_risk: 0,
    maximum_corrupt_frame_ratio_reject: 0,
    overexposed_luma_threshold: null,
    overexposed_pixel_ratio_threshold: null,
    maximum_overexposed_frame_ratio_risk: null,
    maximum_overexposed_frame_ratio_reject: null,
    underexposed_luma_threshold: null,
    underexposed_pixel_ratio_threshold: null,
    maximum_underexposed_frame_ratio_risk: null,
    maximum_underexposed_frame_ratio_reject: null,
    blur_score_threshold: null,
    maximum_blur_frame_ratio_risk: null,
    maximum_blur_frame_ratio_reject: null,
    maximum_blur_occlusion_ns_risk: null,
    static_motion_threshold: null,
    maximum_static_pause_ns_risk: null,
    maximum_static_pause_ns_reject: null,
    solid_background_area_threshold: null,
    maximum_solid_background_frame_ratio_risk: null,
    maximum_solid_background_frame_ratio_reject: null,
  },
  action: {
    minimum_observation_count_risk: 1,
    minimum_observation_count_reject: 0,
    maximum_jump_risk: null,
    maximum_jump_reject: null,
    dimension_mismatch_is_reject: true,
  },
  point_cloud: {
    minimum_point_count: null,
    maximum_point_count: null,
    maximum_empty_ratio_risk: 0,
    maximum_empty_ratio_reject: 0.2,
    maximum_abnormal_count_ratio_risk: 0,
    maximum_abnormal_count_ratio_reject: 0.5,
  },
};


const ratio = z.number().min(0).max(1);
const nonneg = z.number().min(0);
const count = z.number().int().nonnegative();
export const timingRules = z
  .object({
    minimum_frequency_ratio_risk: ratio,
    minimum_frequency_ratio_reject: ratio,
    minimum_coverage_ratio_risk: ratio,
    minimum_coverage_ratio_reject: ratio,
    maximum_gap_ns_risk: count,
    maximum_gap_ns_reject: count,
    maximum_consecutive_missing_risk: count,
    maximum_consecutive_missing_reject: count,
    maximum_duplicate_timestamps_risk: count,
    maximum_duplicate_timestamps_reject: count.nullable(),
    maximum_backward_timestamps_reject: count,
    maximum_drop_rate_risk: ratio,
    maximum_drop_rate_reject: ratio,
  })
  .partial()
  .transform((value) => ({ ...qualityDefaults.timing, ...value }));
const imageRules = z
  .object({
    black_luma_threshold: z.number().min(0).max(255),
    maximum_black_frame_ratio_risk: ratio,
    maximum_black_frame_ratio_reject: ratio,
    maximum_repeated_frame_ratio_risk: ratio,
    maximum_repeated_frame_ratio_reject: ratio,
    maximum_corrupt_frame_ratio_risk: ratio,
    maximum_corrupt_frame_ratio_reject: ratio,
    overexposed_luma_threshold: z.number().min(0).max(255).nullable(),
    overexposed_pixel_ratio_threshold: ratio.nullable(),
    maximum_overexposed_frame_ratio_risk: ratio.nullable(),
    maximum_overexposed_frame_ratio_reject: ratio.nullable(),
    underexposed_luma_threshold: z.number().min(0).max(255).nullable(),
    underexposed_pixel_ratio_threshold: ratio.nullable(),
    maximum_underexposed_frame_ratio_risk: ratio.nullable(),
    maximum_underexposed_frame_ratio_reject: ratio.nullable(),
    blur_score_threshold: nonneg.nullable(),
    maximum_blur_frame_ratio_risk: ratio.nullable(),
    maximum_blur_frame_ratio_reject: ratio.nullable(),
    maximum_blur_occlusion_ns_risk: count.nullable(),
    static_motion_threshold: z.number().min(0).max(255).nullable(),
    maximum_static_pause_ns_risk: count.nullable(),
    maximum_static_pause_ns_reject: count.nullable(),
    solid_background_area_threshold: ratio.nullable(),
    maximum_solid_background_frame_ratio_risk: ratio.nullable(),
    maximum_solid_background_frame_ratio_reject: ratio.nullable(),
  })
  .partial()
  .transform((value) => ({ ...qualityDefaults.image, ...value }));
const pointRules = z
  .object({
    minimum_point_count: count.nullable(),
    maximum_point_count: count.nullable(),
    maximum_empty_ratio_risk: ratio,
    maximum_empty_ratio_reject: ratio,
    maximum_abnormal_count_ratio_risk: ratio,
    maximum_abnormal_count_ratio_reject: ratio,
  })
  .partial()
  .transform((value) => ({ ...qualityDefaults.point_cloud, ...value }));
const syncRules = z
  .object({
    maximum_p95_offset_ns_risk: count,
    maximum_p95_offset_ns_reject: count,
    maximum_clock_drift_ms_per_min_risk: nonneg.nullable(),
    maximum_clock_drift_ms_per_min_reject: nonneg.nullable(),
  })
  .partial()
  .transform((value) => ({ ...qualityDefaults.synchronization, ...value }));
export const qualityPolicySchema = z.object({
  enabled_codes: z.array(qualityCode).nullable().optional(),
  missing_required: z.literal("reject").default("reject"),
  timing: timingRules.optional(),
  feature_timing: z.record(z.string(), timingRules).optional(),
  image: imageRules.optional(),
  feature_images: z.record(z.string(), imageRules).optional(),
  joint_limits: z
    .record(z.string(), z.tuple([z.number().finite(), z.number().finite()]))
    .optional(),
  joint_out_of_range_is_reject: z.boolean().default(true),
  action: z
    .object({
      topic: z.literal("/action"),
      minimum_observation_count_risk: count,
      minimum_observation_count_reject: count,
      maximum_jump_risk: z.number().positive().nullable(),
      maximum_jump_reject: z.number().positive().nullable(),
      dimension_mismatch_is_reject: z.boolean(),
    })
    .partial()
    .transform((value) => ({
      ...qualityDefaults.action,
      topic: "/action" as const,
      ...value,
    }))
    .optional(),
  point_cloud: pointRules.optional(),
  feature_point_clouds: z.record(z.string(), pointRules).optional(),
  synchronization: syncRules.optional(),
  feature_synchronization: z.record(z.string(), syncRules).optional(),
  completeness: z
    .object({
      topic: z.literal("__multimodal_step__"),
      minimum_ratio_risk: ratio,
      minimum_ratio_reject: ratio,
    })
    .partial()
    .transform((value) => ({
      ...qualityDefaults.completeness,
      topic: "__multimodal_step__" as const,
      ...value,
    }))
    .optional(),
});
