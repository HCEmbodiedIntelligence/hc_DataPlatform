import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useShellStore } from "../../../shared/scope/shell-store";
import { buildJointFrameSource } from "../../../features/viewer";
import type { RecordingGateway, RecordingScope } from "./api";
import {
  buildRecordingJointAngleStream,
  recordingJointVector,
} from "./raw-joint-angle-stream";

const scope: RecordingScope = {
  organizationId: "org-test",
  projectId: "project-test",
  regionCode: "cn-test",
};

beforeEach(() => {
  const store = useShellStore.getState();
  store.setSession({ actorId: "reader", displayName: "Reader", roleIds: [] }, "session");
  store.setScope(scope);
  store.setSessionScopes([{ ...scope, regionCodes: [scope.regionCode], projectWide: false, capabilities: ["upload.read"] }], 1);
});
afterEach(() => useShellStore.getState().setSession(null, null));

describe("raw recording joint-angle stream", () => {
  it("preserves OpenArm joint names and mixed arm/gripper units", () => {
    expect(
      recordingJointVector({
        values: [0.5, 0.01],
        names: ["arm", "gripper"],
        units: ["rad", "m"],
      }),
    ).toEqual({
      values: [0.5, 0.01],
      names: ["arm", "gripper"],
      units: ["rad", "m"],
    });
    expect(
      recordingJointVector({ values: [null], names: ["arm"], units: ["rad"] }),
    ).toEqual({ values: [Number.NaN], names: ["arm"], units: ["rad"] });
  });
  it.each([undefined, "/action", "/humanoid/action"])("reads the requested MCAP channel (%s) by joint name", async (actionTopic) => {
    const sensorWindow = vi.fn(
      async (
        _scope: RecordingScope,
        recordingId: string,
        query: { readonly startOffsetNs: string; readonly endOffsetNs: string; readonly topic?: string },
      ) => ({
        schema_version: "recording-sensor-window/v1" as const,
        recording_id: recordingId,
        topic: query.topic ?? "/robot/joint_states",
        start_offset_ns: query.startOffsetNs,
        end_offset_ns: query.endOffsetNs,
        samples: [
          {
            offset_ns: "1000000000",
            source_timestamp_ns: "1788138001000000000",
            value: {
              name: ["shoulder", "elbow"],
              position: [0.25, -0.5],
            },
          },
          {
            offset_ns: "2000000000",
            source_timestamp_ns: "1788138002000000000",
            value: {
              name: ["shoulder", "elbow"],
              position: [0.5, -1],
            },
          },
        ],
        truncated: false,
      }),
    );
    const gateway = { sensorWindow } as unknown as RecordingGateway;
    const stream = buildRecordingJointAngleStream({
      gateway,
      scope,
      recordingId: "recording-test",
      durationNs: "90000000000",
      ...(actionTopic ? { actionTopic } : {}),
    });

    const payload = await stream.windowSource?.loadWindow(
      { startNs: "0", endNs: "4000000000", lod: 0 },
      new AbortController().signal,
    );
    expect(payload).toMatchObject({
      timestampsNs: ["1000000000", "2000000000"],
      values: [
        [0.25, -0.5],
        [0.5, -1],
      ],
      series: [
        { displayName: "shoulder", unit: "未声明" },
        { displayName: "elbow", unit: "未声明" },
      ],
    });

    const frameSource = buildJointFrameSource(stream);
    await expect(
      frameSource?.sampleAt("1900000000", new AbortController().signal),
    ).resolves.toEqual({ shoulder: 0.5, elbow: -1 });
    expect(sensorWindow).toHaveBeenCalledTimes(1);
    expect(sensorWindow).toHaveBeenLastCalledWith(
      scope,
      "recording-test",
      {
        startOffsetNs: "0",
        endOffsetNs: "4000000000",
        maximumSamples: 10_000,
        ...(actionTopic ? { topic: actionTopic } : {}),
      },
      expect.any(AbortSignal),
    );
    useShellStore.getState().setSession(null, null);
    await expect(stream.windowSource!.loadWindow(
      { startNs: "0", endNs: "4000000000", lod: 0 }, new AbortController().signal,
    )).rejects.toMatchObject({ name: "AbortError" });
    expect(sensorWindow).toHaveBeenCalledTimes(1);
  });
});
