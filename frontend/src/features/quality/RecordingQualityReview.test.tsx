import { describe, expect, it } from "vitest";
import { findingMeasurement } from "./RecordingQualityReview";

describe("findingMeasurement", () => {
  it("formats clock drift with ms/min unit", () => {
    expect(findingMeasurement("QC_CLOCK_DRIFT_EXCESSIVE", 13.94075)).toBe("13.941 ms/min");
    expect(findingMeasurement("QC_CLOCK_DRIFT_EXCESSIVE", 1.5)).toBe("1.5 ms/min");
  });

  it("formats static pause nanoseconds as seconds", () => {
    expect(findingMeasurement("QC_STATIC_PAUSE_EXCESSIVE", 2366666666)).toBe("2.37 秒");
    expect(findingMeasurement("QC_STATIC_PAUSE_EXCESSIVE", 2000000000)).toBe("2 秒");
  });

  it("formats modality offset, percentage ratios, blur occlusion, and null", () => {
    expect(findingMeasurement("QC_MODALITY_OFFSET", 4986000)).toBe("4.986 毫秒");
    expect(findingMeasurement("QC_IMAGE_OVEREXPOSED", 0.125)).toBe("12.50%");
    expect(findingMeasurement("QC_IMAGE_BLUR_OCCLUSION", 0.15)).toBe("15.00%");
    expect(findingMeasurement("QC_IMAGE_BLUR_OCCLUSION", 1500000000)).toBe("1.5 秒");
    expect(findingMeasurement("QC_CLOCK_DRIFT_EXCESSIVE", null)).toBe("—");
  });
});
