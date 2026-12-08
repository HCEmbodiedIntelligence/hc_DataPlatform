import { describe, expect, it } from "vitest";
import {
  auditIntegrityLabel,
  auditOutcomeLabel,
  auditRiskLabel,
  canonicalAuditEventNames,
  describeAuditEvent,
  formatAuditTime,
  isCanonicalAuditEventName,
} from "./event-catalog";

describe("audit event-catalog", () => {
  it("preserves original canonical events and registers production backend events", () => {
    expect(canonicalAuditEventNames.length).toBeGreaterThanOrEqual(142);

    const requiredCanonicalEvents = [
      "access.change.rejected",
      "dataset.listed",
      "episode.viewed",
      "dataset.created",
    ];
    for (const name of requiredCanonicalEvents) {
      expect(isCanonicalAuditEventName(name)).toBe(true);
    }

    const backendEvents = [
      "dashboard.query",
      "workflow.dispatch.accepted",
      "dataset.ingest_version.projected",
      "continuous_recording.slices_finalized",
      "annotation.task.created",
      "annotation.submission.created",
      "annotation.review.approved",
      "annotation.review.needs_revision",
      "episode.delivery.requested",
      "collection_task.created",
      "collection_task.deleted",
      "upload_batch.transferred",
      "membership.assign",
      "membership.roles.set",
    ];
    for (const name of backendEvents) {
      expect(isCanonicalAuditEventName(name)).toBe(true);
      const desc = describeAuditEvent(name);
      expect(desc.label).not.toContain("未登记");
      expect(desc.label.length).toBeGreaterThan(0);
    }
  });

  it("marks read/browse events as isReadView and business mutations as false", () => {
    expect(describeAuditEvent("dashboard.query").isReadView).toBe(true);
    expect(describeAuditEvent("dataset.listed").isReadView).toBe(true);
    expect(describeAuditEvent("episode.viewed").isReadView).toBe(true);
    expect(describeAuditEvent("annotation.task.created").isReadView).toBe(false);
    expect(describeAuditEvent("collection_task.deleted").isReadView).toBe(false);
  });

  it("provides smart fallback labels without ever returning 未登记事件", () => {
    const unknownMutation = describeAuditEvent("custom_pipeline.artifact.published");
    expect(unknownMutation.label).not.toContain("未登记");
    expect(unknownMutation.isReadView).toBe(false);

    const unknownRead = describeAuditEvent("telemetry_stream.metrics_viewed");
    expect(unknownRead.label).not.toContain("未登记");
    expect(unknownRead.isReadView).toBe(true);

    const middleFallback = describeAuditEvent("dataset.custom_stage");
    expect(middleFallback.label).toContain("数据集");
    expect(middleFallback.label).not.toContain("未登记");
  });

  it("formats outcome, risk, integrity labels and compact timestamps", () => {
    expect(auditOutcomeLabel("SUCCEEDED")).toBe("成功");
    expect(auditOutcomeLabel("DENIED")).toBe("已拒绝");
    expect(auditRiskLabel("HIGH")).toBe("高风险");
    expect(auditIntegrityLabel("PASSED")).toBe("校验通过");

    const formatted = formatAuditTime("2026-08-29T08:05:09Z");
    expect(formatted).toMatch(/^2026-08-29 \d{2}:05:09$/);
    expect(formatAuditTime("invalid-time")).toBe("invalid-time");
  });
});
