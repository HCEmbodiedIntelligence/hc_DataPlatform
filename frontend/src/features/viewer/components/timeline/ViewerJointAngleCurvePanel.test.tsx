// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { createPlaybackClock } from "../../model/playback/PlaybackClock";
import {
  CURVE_DOWNSAMPLE_TARGET_POINTS,
  CURVE_DOWNSAMPLE_THRESHOLD,
  ViewerJointAngleCurvePanel,
  downsampleCurveSegment,
} from "./ViewerJointAngleCurvePanel";
import type { ViewerWindowPayload } from "../../types";

afterEach(cleanup);

describe("downsampleCurveSegment", () => {
  it("keeps sequences at or below the 1,200-frame threshold intact", () => {
    const points = Array.from({ length: CURVE_DOWNSAMPLE_THRESHOLD }, (_, i) => ({
      x: i,
      y: Math.sin(i / 20),
    }));
    expect(downsampleCurveSegment(points, CURVE_DOWNSAMPLE_THRESHOLD)).toBe(
      points,
    );
  });

  it("compresses 10,000 points into ~1,000-1,200 points while preserving first, last, and peaks", () => {
    const points = Array.from({ length: 10_000 }, (_, i) => ({
      x: i,
      y: Math.sin(i / 50),
    }));
    points[3_457] = { x: 3_457, y: 9.25 };
    points[7_123] = { x: 7_123, y: -8.75 };

    const reduced = downsampleCurveSegment(
      points,
      CURVE_DOWNSAMPLE_TARGET_POINTS,
    );

    expect(reduced.length).toBeGreaterThanOrEqual(1_000);
    expect(reduced.length).toBeLessThanOrEqual(1_200);
    expect(reduced[0]).toEqual(points[0]);
    expect(reduced[reduced.length - 1]).toEqual(points[points.length - 1]);
    expect(reduced.some((pt) => pt.x === 3_457 && pt.y === 9.25)).toBe(true);
    expect(reduced.some((pt) => pt.x === 7_123 && pt.y === -8.75)).toBe(true);
  });

  it("caps output length when maxPoints < 4", () => {
    const points = Array.from({ length: 10 }, (_, i) => ({
      x: i,
      y: i === 4 ? 12 : i * 0.1,
    }));
    const two = downsampleCurveSegment(points, 2);
    expect(two).toEqual([points[0], points[9]]);
    const three = downsampleCurveSegment(points, 3);
    expect(three).toHaveLength(3);
    expect(three).toEqual([points[0], points[4], points[9]]);
  });
});

describe("ViewerJointAngleCurvePanel long-sequence downsampling", () => {
  it("downsamples 10,000-frame SVG paths while keeping exact raw playhead readout", async () => {
    const frameCount = 10_000;
    const stepNs = 1_000_000n;
    const clock = createPlaybackClock({
      startNs: "0",
      endNs: (BigInt(frameCount - 1) * stepNs).toString(),
    });
    clock.seek("5000000000");

    const timestampsNs = Array.from({ length: frameCount }, (_, i) =>
      (BigInt(i) * stepNs).toString(),
    );
    const values = Array.from({ length: frameCount }, (_, i) => [
      Math.sin(i / 30),
      i === 5_000 ? 4.32 : Math.cos(i / 30),
    ]);
    values[2_500]![0] = 6.5;

    const payload: ViewerWindowPayload = {
      generation: 0,
      timestampsNs,
      values,
      series: [
        { id: "j1", displayName: "Joint1_R", unit: "rad" },
        { id: "j2", displayName: "Joint2_R", unit: "rad" },
      ],
    };

    const { container } = render(
      <ViewerJointAngleCurvePanel
        clock={clock}
        stream={{
          id: "long-joints",
          canonicalPath: "/observation/joint_states",
          displayName: "joints",
          modality: "joint_state",
          schema: { id: "joints", version: "1", unit: "rad" },
          startNs: clock.startNs,
          endNs: clock.endNs,
          availability: "ready",
          windowSource: { loadWindow: vi.fn().mockResolvedValue(payload) },
        }}
      />,
    );

    await screen.findByRole("img", { name: /关节角时间序列/ });
    const pathNodes = container.querySelectorAll(
      ".viewer-joint-curves__paths path",
    );
    expect(pathNodes).toHaveLength(2);
    for (const node of pathNodes) {
      const d = node.getAttribute("d") ?? "";
      const curveSegments = d.match(/ C /g)?.length ?? 0;
      expect(curveSegments).toBeGreaterThanOrEqual(999);
      expect(curveSegments).toBeLessThanOrEqual(1_200);
    }

    const legend = screen.getByLabelText("关节角图例和当前值");
    expect(within(legend).getByText("4.32 rad")).toBeInTheDocument();
  });

  it("preserves every point for <= 1,200 frames and splits segments across NaN gaps", async () => {
    const frameCount = 600;
    const stepNs = 1_000_000n;
    const clock = createPlaybackClock({
      startNs: "0",
      endNs: "200000000",
    });
    const timestampsNs = Array.from({ length: frameCount }, (_, i) =>
      (BigInt(i) * stepNs).toString(),
    );
    const values = Array.from({ length: frameCount }, (_, i) => [
      i >= 298 && i < 302 ? Number.NaN : Math.sin(i / 20),
    ]);

    const payload: ViewerWindowPayload = {
      generation: 0,
      timestampsNs,
      values,
      series: [{ id: "j1", displayName: "Joint1_R", unit: "rad" }],
    };

    const { container } = render(
      <ViewerJointAngleCurvePanel
        clock={clock}
        stream={{
          id: "short-joints-nan",
          canonicalPath: "/observation/joint_states",
          displayName: "joints",
          modality: "joint_state",
          schema: { id: "joints", version: "1", unit: "rad" },
          startNs: clock.startNs,
          endNs: (BigInt(frameCount - 1) * stepNs).toString(),
          availability: "ready",
          windowSource: { loadWindow: vi.fn().mockResolvedValue(payload) },
        }}
      />,
    );

    await screen.findByRole("img", { name: /关节角时间序列/ });
    const pathNodes = container.querySelectorAll(
      ".viewer-joint-curves__paths path",
    );
    expect(pathNodes).toHaveLength(1);
    const d = pathNodes[0]!.getAttribute("d") ?? "";
    expect(d.match(/M /g)?.length ?? 0).toBe(2);
    expect(d.match(/ C /g)?.length ?? 0).toBe(594);
  });
});
