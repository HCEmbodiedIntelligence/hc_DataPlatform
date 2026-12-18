import { expect, it, vi } from "vitest";
import { createOperatorGate } from "./operator-gate";
import { freshSample, sampleCaptureTime, type LocalState } from "./workstation";

it("requires matching profile, manual request and matching live acknowledgment", () => {
  const packets: Record<string, string>[] = [];
  const events = {
    readyState: "open",
    send: (raw: string) => packets.push(JSON.parse(raw)),
    close: vi.fn(),
    onmessage: undefined as unknown as (m: { data: string }) => void,
  };
  const pc = {
    createDataChannel: () => events,
  } as unknown as RTCPeerConnection;
  let valid = true;
  const gate = createOperatorGate(
    pc,
    "session",
    "webxr",
    new AbortController().signal,
    () => ({ valid, released: true }),
    vi.fn(),
  );
  const reply = (msg: object) =>
    events.onmessage({
      data: JSON.stringify({ version: 1, session_id: "session", ...msg }),
    });
  expect(gate.tick()).toBe(false);
  gate.controls.enable();
  expect(packets).toHaveLength(0);
  reply({ type: "ready", input_profile: "webxr" });
  gate.controls.enable();
  const request = packets[0]!;
  expect(request.type).toBe("enable");
  reply({ type: "enabled", request_id: "wrong" });
  expect(gate.tick()).toBe(false);
  reply({ type: "enabled", request_id: request.request_id });
  expect(gate.tick()).toBe(true);
  valid = false;
  expect(gate.tick()).toBe(false);
  expect(packets.at(-1)?.type).toBe("disable");
  valid = true;
  reply({ type: "enabled", request_id: request.request_id });
  expect(gate.tick()).toBe(false);
});

it("drops frames buffered between the receiver and the browser", () => {
  const frame = { sequence: 17 };
  const state = { sent_ms: 1000, age_ms: 50, frame } as LocalState;
  expect(freshSample(state, 1050)).toBe(frame);
  expect(freshSample(state, 1600)).toBeNull();
  expect(freshSample(state, 500)).toBeNull();
});

it("answers device clock probes and consumes only the matching enable epoch", () => {
  const packets: Record<string, unknown>[] = [];
  const events = {
    readyState: "open",
    send: (s: string) => packets.push(JSON.parse(s)),
    close: vi.fn(),
    onopen: () => {},
    onmessage: (_: { data: string }) => {},
  };
  const onEnabled = vi.fn(),
    report = vi.fn();
  const gate = createOperatorGate(
    { createDataChannel: () => events } as unknown as RTCPeerConnection,
    "session",
    "hc-pico-v2",
    new AbortController().signal,
    () => ({ valid: true, released: true }),
    report,
    onEnabled,
  );
  const reply = (r: object) =>
    events.onmessage({
      data: JSON.stringify({
        version: 1,
        session_id: "session",
        input_profile: "hc-pico-v2",
        ...r,
      }),
    });
  events.onopen();
  expect(packets.at(-1)?.input_timing).toBe("bounded-v1");
  reply({ type: "ready", input_timing: "bounded-v1" });
  const id = crypto.randomUUID();
  reply({ type: "clock_probe", request_id: id });
  expect(packets.at(-1)).toMatchObject({
    type: "clock_reply",
    request_id: id,
    time_ms: expect.any(Number),
  });
  expect(gate.tick()).toBe(false);
  gate.controls.enable();
  const request = packets.at(-1)?.request_id;
  reply({ type: "enabled", request_id: request, enable_id: "invalid" });
  expect(onEnabled).not.toHaveBeenCalled();
  expect(gate.tick()).toBe(false);
  gate.controls.enable();
  const epoch = crypto.randomUUID(),
    second = packets.at(-1)?.request_id;
  reply({ type: "enabled", request_id: request, enable_id: epoch });
  expect(onEnabled).not.toHaveBeenCalled();
  reply({ type: "enabled", request_id: second, enable_id: epoch });
  expect(onEnabled).toHaveBeenCalledWith(epoch, expect.any(Number));
  reply({ type: "disabled", reason: "first input watchdog" });
  expect(gate.tick()).toBe(false);
  expect(report.mock.calls.at(-1)?.[3]).toContain("首个有效输入");
});

it("uses Windows receipt time for delayed input, including the bridge and delivery age", () => {
  const state = {
    frame: { sequence: 7 },
    age_ms: 12,
    sent_ms: 970,
  } as LocalState;
  expect(sampleCaptureTime(state, 400, 1000)).toBe(356);
  expect(sampleCaptureTime(state, 400, 960)).toBeNull();
});
