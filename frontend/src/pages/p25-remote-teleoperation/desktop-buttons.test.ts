// @vitest-environment jsdom
import { afterEach, expect, it, vi } from "vitest";
import { asControlSample, startDesktop } from "./desktop-session";
import type { LocalState, Sample } from "./workstation";

afterEach(() => {
  vi.restoreAllMocks();
  vi.useRealTimers();
});

function station({ protocol = "edge-v1", paired = true } = {}) {
  vi.useFakeTimers();
  const life = new AbortController();
  const pose = { position: [0, 0, 0], quaternion: [0, 0, 0, 1] };
  const hand = {
    trigger: 0,
    grip: 0,
    primary_axis: [0, 0],
    secondary_axis: [0, 0],
    held_mask: 0,
    pressed_mask: 0,
    released_mask: 0,
  };
  const frame: Sample = {
    protocol_version: 2,
    sequence: 10,
    tracking: { head: true, left: true, right: true },
    poses: { head: pose, left: pose, right: pose },
    inputs: { left: { ...hand }, right: { ...hand } },
  };
  const view: LocalState = {
    version: 1,
    peer: "fixture-headset",
    workstation: "pc",
    error: "",
    frame,
    age_ms: 0,
    sent_ms: Date.now(),
  };
  const packets: Array<Record<string, string | number | boolean>> = [];
  const events = {
    readyState: "open",
    bufferedAmount: 0,
    send: (raw: string) => packets.push(JSON.parse(raw)),
    close: vi.fn(),
    onopen: () => {},
    onmessage: (_e: { data: string }) => {},
  };
  const motion = { readyState: "open", bufferedAmount: 0, send: vi.fn() };
  const updates = new EventTarget(),
    report = vi.fn();
  let visible = true;
  startDesktop(
    { createDataChannel: () => events } as unknown as RTCPeerConnection,
    motion as unknown as RTCDataChannel,
    "session",
    life.signal,
    {
      video: {} as HTMLVideoElement,
      pico: { path: "native", grant: paired ? "grant" : "", report: vi.fn() },
      latest: () => view,
      sampleUpdates: updates,
      operator: report,
    },
    vi.fn(),
    () => visible,
  );
  events.onopen();
  const reply = (msg: object) =>
    events.onmessage({
      data: JSON.stringify({
        version: 1,
        session_id: "session",
        input_profile: "hc-pico-v2",
        ...msg,
      }),
    });
  reply({
    type: "ready",
    input_timing: "bounded-v1",
    safety_buttons: protocol,
  });
  const proveClock = () => {
    reply({ type: "clock_probe", request_id: crypto.randomUUID() });
    vi.advanceTimersByTime(5);
  };
  const send = (mask: number, age = 0) => {
    vi.advanceTimersByTime(2);
    frame.sequence++;
    frame.inputs.right.held_mask = mask;
    view.sent_ms = Date.now();
    view.age_ms = age;
    updates.dispatchEvent(new Event("sample"));
  };
  return {
    frame,
    view,
    packets,
    life,
    events,
    motion,
    send,
    reply,
    report,
    proveClock,
    setVisible: (value: boolean) => {
      visible = value;
    },
  };
}

it("uses genuine fresh button edges while ordinary motion is disabled and distinguishes the receiver's ACK", () => {
  const s = station();
  s.proveClock();
  try {
    s.send(1);
    s.send(1);
    expect(
      s.packets
        .filter((p) => p.type === "safety_button")
        .map((p) => [p.button, p.edge]),
    ).toEqual([["B", "up"]]);
    s.send(0);
    s.send(1);
    s.send(1);
    const down = s.packets.filter((p) => p.edge === "down");
    expect(down.map((p) => p.button)).toEqual(["A"]);
    expect(down[0]).toMatchObject({
      source_seq: 14,
      session_id: "session",
      input_profile: "hc-pico-v2",
      time_ms: expect.any(Number),
    });
    expect(s.motion.send).not.toHaveBeenCalled();
    s.reply({ type: "safety_button_ack", request_id: "wrong", accepted: true });
    expect(s.report.mock.lastCall?.[3]).not.toContain("暂停已解除");
    s.reply({
      type: "safety_button_ack",
      request_id: down[0]!.request_id,
      accepted: true,
    });
    expect(s.report.mock.lastCall).toMatchObject({
      2: false,
      3: "软件暂停已解除，可点击「使能遥操作」",
    });
    s.send(0);
    s.send(1);
    const request = s.packets.at(-1)!;
    s.reply({
      type: "safety_button_ack",
      request_id: request.request_id,
      accepted: false,
      reason: "local control interlock",
    });
    expect(s.report.mock.lastCall?.[3]).toContain("机器人本地互锁断开");
    expect(s.packets.some((p) => p.type === "enable")).toBe(false);
    expect(s.motion.send).not.toHaveBeenCalled();
  } finally {
    s.life.abort();
  }
});

it("prioritizes B, ignores held A after loss, reconnect, reordering and a held grip", () => {
  const s = station();
  s.proveClock();
  try {
    s.send(0);
    s.send(3);
    s.send(1);
    s.send(1);
    expect(
      s.packets.filter((p) => p.edge === "down").map((p) => p.button),
    ).toEqual(["B"]);
    s.send(0);
    s.send(1, 600);
    s.send(1);
    s.send(0);
    s.setVisible(false);
    s.send(0);
    s.setVisible(true);
    s.send(1);
    s.send(0);
    s.view.peer = "new-headset";
    s.send(1);
    s.send(0);
    s.frame.sequence -= 4;
    s.send(1);
    s.frame.sequence += 10;
    s.frame.inputs.left.grip = 0.8;
    s.send(1);
    s.frame.inputs.left.grip = 0;
    s.send(1);
    expect(
      s.packets.filter((p) => p.edge === "down").map((p) => p.button),
    ).toEqual(["B"]);
    s.send(0);
    s.send(1);
    expect(
      s.packets.filter((p) => p.edge === "down").map((p) => p.button),
    ).toEqual(["B", "A"]);
    const motion = asControlSample(s.frame, "s", 1, 1, undefined, true);
    expect(motion.controllers[1]!.buttons.slice(4)).toEqual([0, 0]);
    expect(
      asControlSample(s.frame, "s", 1, 1).controllers[1]!.buttons.slice(4),
    ).toEqual([1, 0]);
    s.life.abort();
    s.send(0);
    s.send(1);
    expect(s.packets.filter((p) => p.edge === "down")).toHaveLength(2);
  } finally {
    s.life.abort();
  }
});

it.each([
  { protocol: "unsupported", paired: true },
  { protocol: "edge-v1", paired: false },
])("keeps older or unpaired paths passive", (options) => {
  const s = station(options);
  s.proveClock();
  try {
    s.send(0);
    s.send(1);
    s.send(2);
    expect(s.packets.some((p) => p.type === "safety_button")).toBe(false);
    if (!options.paired)
      expect(s.packets[0]!).not.toHaveProperty("safety_buttons");
  } finally {
    s.life.abort();
  }
});

it("waits for bounded clock negotiation and fresh input after its first clock reply", () => {
  const s = station();
  try {
    s.send(0);
    s.send(1);
    expect(s.packets.some((p) => p.type === "safety_button")).toBe(false);
    s.proveClock();
    s.send(0, 40);
    s.send(1);
    expect(s.packets.some((p) => p.edge === "down")).toBe(false);
    s.send(0);
    s.send(1);
    expect(s.packets.filter((p) => p.edge === "down")).toHaveLength(1);
  } finally {
    s.life.abort();
  }
});

it("re-primes from a real release after the robot rejected the initial release clock", () => {
  const s = station();
  s.proveClock();
  try {
    s.send(0);
    const up = s.packets.find((p) => p.button === "A" && p.edge === "up")!;
    s.reply({
      type: "safety_button_ack",
      request_id: up.request_id,
      accepted: false,
      reason: "Input clock proof unavailable",
    });
    s.send(1);
    s.proveClock();
    s.send(1);
    expect(s.packets.some((p) => p.edge === "down")).toBe(false);
    s.send(0);
    s.send(1);
    expect(
      s.packets.filter((p) => p.edge === "down").map((p) => p.button),
    ).toEqual(["A"]);
  } finally {
    s.life.abort();
  }
});

it("stops motion on a fresh Windows release once and preserves monotonic edges across headset restarts", () => {
  const s = station();
  s.proveClock();
  try {
    s.send(0);
    s.send(1);
    const controls = s.report.mock.lastCall?.[0];
    controls.enable();
    const request = s.packets.at(-1)!;
    s.reply({
      type: "enabled",
      request_id: request.request_id,
      enable_id: crypto.randomUUID(),
    });
    s.view.pico_lease_end = { id: 1, reason: "release", age_ms: 0 };
    s.view.peer = "replacement";
    s.frame.sequence = 0;
    s.send(1);
    s.send(1);
    expect(s.packets.filter((p) => p.type === "disable")).toHaveLength(1);
    expect(s.packets.some((p) => p.button === "B" && p.edge === "down")).toBe(
      false,
    );
    expect(s.packets.filter((p) => p.edge === "down")).toHaveLength(1);
    s.send(0);
    s.send(1);
    const last = s.packets.at(-1)!;
    expect(last).toMatchObject({ button: "A", edge: "down", source_seq: 4 });
    const seqs = s.packets
      .filter((p) => p.type === "safety_button")
      .map((p) => p.seq);
    expect(seqs).toEqual(seqs.map((_, i) => i + 1));
  } finally {
    s.life.abort();
  }
});

it("ignores a Windows lease-end marker that predates the paired session", () => {
  const s = station();
  try {
    s.proveClock();
    s.send(0);
    s.report.mock.lastCall![0].enable();
    const request = s.packets.at(-1)!;
    s.reply({
      type: "enabled",
      request_id: request.request_id,
      enable_id: crypto.randomUUID(),
    });
    s.view.pico_lease_end = { id: 5, reason: "release", age_ms: 200 };
    s.send(0);
    expect(s.packets.some((p) => p.type === "disable")).toBe(false);
  } finally {
    s.life.abort();
  }
});

it("stops ordinary samples immediately on a real B press, before its robot receipt", () => {
  const s = station();
  try {
    s.proveClock();
    s.send(0);
    s.report.mock.lastCall![0].enable();
    s.reply({
      type: "enabled",
      request_id: s.packets.at(-1)!.request_id,
      enable_id: crypto.randomUUID(),
    });
    s.send(0);
    s.send(0);
    s.send(0);
    const before = s.motion.send.mock.calls.length;
    expect(before).toBeGreaterThan(0);
    s.send(2);
    s.send(2);
    s.send(2);
    expect(s.motion.send.mock.calls).toHaveLength(before);
    expect(
      s.packets.filter((p) => p.button === "B" && p.edge === "down"),
    ).toHaveLength(1);
    expect(s.report.mock.lastCall![2]).toBe(false);
  } finally {
    s.life.abort();
  }
});
