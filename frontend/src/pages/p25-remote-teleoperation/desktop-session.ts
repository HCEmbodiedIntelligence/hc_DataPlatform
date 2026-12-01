import type { VideoDiagnostics } from "./pico-video";
import { createOperatorGate } from "./operator-gate";
import type { DeviceStatus } from "./vr-view";
import {
  freshSample,
  sampleCaptureTime,
  type LocalState,
  type Sample,
} from "./workstation";

export interface OperatorControls {
  enable(): void;
  disable(): void;
}
export interface DesktopInput {
  video: HTMLVideoElement;
  pico?: {
    path: "native" | "workstation";
    grant: string;
    relayOnly: boolean;
    report(value: VideoDiagnostics): void;
  };
  latest(): LocalState | null;
  sampleUpdates?: EventTarget;
  operator(
    controls: OperatorControls | null,
    ready: boolean,
    enabled: boolean,
    text: string,
  ): void;
}

export function asControlSample(
  frame: Sample,
  session: string,
  seq: number,
  timeMs: number,
  enableId?: string,
) {
  const pose = (key: keyof Sample["poses"]) => ({
    position: frame.poses[key].position,
    orientation: frame.poses[key].quaternion,
  });
  return {
    version: 1,
    session_id: session,
    seq,
    time_ms: timeMs,
    ...(enableId && { enable_id: enableId }),
    head: pose("head"),
    controllers: (["left", "right"] as const).map((hand) => {
      const input = frame.inputs[hand];
      return {
        hand,
        profile: "hc-pico-v2",
        grip: pose(hand),
        buttons: [
          input.trigger,
          input.grip,
          0,
          (input.held_mask >> 5) & 1,
          input.held_mask & 1,
          (input.held_mask >> 1) & 1,
        ],
        axes: [...input.secondary_axis, ...input.primary_axis],
      };
    }),
  };
}

export function startDesktop(
  pc: RTCPeerConnection,
  motion: RTCDataChannel,
  session: string,
  life: AbortSignal,
  input: DesktopInput,
  status: (info: DeviceStatus) => void,
  headsetReady = () => true,
) {
  const video = input.video;
  let lastVideo = -Infinity,
    seq = 0,
    lastInput = -1;
  let lastReport = "";
  const newFrame = () => {
    lastVideo = performance.now();
    callback = video.requestVideoFrameCallback(newFrame);
  };
  let callback =
    input.pico?.path === "native"
      ? undefined
      : video.requestVideoFrameCallback(newFrame);
  const videoReady = () =>
    input.pico?.path === "native"
      ? headsetReady()
      : performance.now() - lastVideo < 500 && headsetReady();
  const sample = (view = input.latest()) => {
    const state = freshSample(view);
    return !document.hidden &&
      videoReady() &&
      motion.readyState === "open" &&
      state?.protocol_version === 2 &&
      state.tracking.head &&
      state.tracking.left &&
      state.tracking.right
      ? state
      : null;
  };
  let enableId: string | undefined;
  let acceptedAfter = -Infinity;
  const sendLatest = () => {
    const view = input.latest();
    const frame = sample(view);
    if (!frame || motion.bufferedAmount !== 0 || lastInput === frame.sequence)
      return;
    const capturedAt = sampleCaptureTime(view);
    if (capturedAt === null || capturedAt < acceptedAfter) return;
    motion.send(
      JSON.stringify(
        asControlSample(frame, session, ++seq, capturedAt, enableId),
      ),
    );
    lastInput = frame.sequence;
  };
  const gate = createOperatorGate(
    pc,
    session,
    "hc-pico-v2",
    life,
    () => {
      const f = sample();
      return {
        valid: !!f,
        released:
          !!f && f.inputs.left.grip <= 0.1 && f.inputs.right.grip <= 0.1,
      };
    },
    input.operator,
    (id, acknowledgedAt) => {
      enableId = id;
      acceptedAfter = id ? acknowledgedAt : -Infinity;
      if (id) {
        // A new permission may consume only new input received after its ACK.
        lastInput = input.latest()?.frame?.sequence ?? lastInput;
      } else {
        sendLatest();
      }
    },
  );
  const visibility = () => {
    if (document.hidden) gate.pause();
  };
  document.addEventListener("visibilitychange", visibility);
  const tick = () => {
    const fresh = videoReady(),
      open = motion.readyState === "open";
    if (gate.tick() && !input.sampleUpdates) sendLatest();
    const flags = JSON.stringify([fresh, open]);
    if (flags !== lastReport) {
      lastReport = flags;
      status({ video: fresh, control: open, inputs: [] });
    }
  };
  const onSample = () => {
    if (gate.tick()) sendLatest();
  };
  input.sampleUpdates?.addEventListener("sample", onSample);
  const timer = window.setInterval(tick, 16);
  life.addEventListener(
    "abort",
    () => {
      clearInterval(timer);
      input.sampleUpdates?.removeEventListener("sample", onSample);
      document.removeEventListener("visibilitychange", visibility);
      if (callback !== undefined) video.cancelVideoFrameCallback(callback);
    },
    { once: true },
  );
}
