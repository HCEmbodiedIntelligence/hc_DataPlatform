import { describe, expect, it } from "vitest";
import {
  buildExclusionUpdateOperations,
  isStepExcluded,
  normalizeExclusionsFromOperations,
  summarizeExclusions,
} from "./exclusions";

describe("annotation exclusions helpers", () => {
  it("replays append-only EXCLUDE and RESTORE operations into sorted disjoint ranges", () => {
    const revisions = [
      { revision: 0, operations: [] },
      {
        revision: 1,
        operations: [
          {
            schema_version: "1" as const,
            operation_id: "op-1",
            kind: "EXCLUDE" as const,
            start_step: 0,
            end_step: 20,
            reason: "",
            modality_scope: "ALL_MODALITIES" as const,
          },
          {
            schema_version: "1" as const,
            operation_id: "op-2",
            kind: "EXCLUDE" as const,
            start_step: 80,
            end_step: 100,
            reason: "",
            modality_scope: "ALL_MODALITIES" as const,
          },
        ],
      },
      {
        revision: 2,
        operations: [
          {
            schema_version: "1" as const,
            operation_id: "op-3",
            kind: "RESTORE" as const,
            start_step: 15,
            end_step: 20,
            reason: "",
            modality_scope: "ALL_MODALITIES" as const,
          },
        ],
      },
    ] as unknown as Parameters<typeof normalizeExclusionsFromOperations>[0];

    expect(normalizeExclusionsFromOperations(revisions, 2)).toEqual([
      { start_step: 0, end_step: 15, modality_scope: "ALL_MODALITIES" as const },
      { start_step: 80, end_step: 100, modality_scope: "ALL_MODALITIES" },
    ]);
    expect(isStepExcluded(10, [{ start_step: 0, end_step: 15, modality_scope: "ALL_MODALITIES" as const }])).toBe(true);
    expect(isStepExcluded(15, [{ start_step: 0, end_step: 15, modality_scope: "ALL_MODALITIES" as const }])).toBe(false);
  });

  it("summarizes head/tail trims and computes minimal reset+exclude delta operations", () => {
    const summary = summarizeExclusions(
      [
        { start_step: 0, end_step: 15, modality_scope: "ALL_MODALITIES" as const },
        { start_step: 55, end_step: 60, modality_scope: "ALL_MODALITIES" as const },
      ],
      60,
      30,
    );
    expect(summary.totalExcludedFrames).toBe(20);
    expect(summary.keptFrames).toBe(40);
    expect(summary.keepStart).toBe(15);
    expect(summary.keepEnd).toBe(55);
    expect(summary.summaryText).toContain("开头 15 帧");
    expect(summary.summaryText).toContain("结尾 5 帧");

    expect(
      buildExclusionUpdateOperations(
        [{ start_step: 0, end_step: 15, modality_scope: "ALL_MODALITIES" as const }],
        [{ start_step: 0, end_step: 15, modality_scope: "ALL_MODALITIES" as const }],
      ),
    ).toEqual([]);
    const ops = buildExclusionUpdateOperations(
      [{ start_step: 0, end_step: 15, modality_scope: "ALL_MODALITIES" as const }],
      [{ start_step: 0, end_step: 10, modality_scope: "ALL_MODALITIES" as const }],
    );
    expect(ops.map((o) => o.kind)).toEqual(["RESTORE", "EXCLUDE"]);
    expect(new Set(ops.map((o) => o.operation_id)).size).toBe(2);
  });
});
