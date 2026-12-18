// @vitest-environment jsdom
import { expect, it, vi } from "vitest";
import { cameras, picoVideo } from "./pico-video";

it("closes old LAN peers when the paired headset changes and retains the WAN preview", async () => {
  vi.useFakeTimers();
  const life = new AbortController();
  const peers: LanPeer[] = [];
  class LanPeer extends EventTarget {
    connectionState = "connected";
    iceGatheringState = "complete";
    localDescription = { type: "answer", sdp: "answer" };
    frames = 0;
    close = vi.fn();
    slot = {
      receiver: { track: { kind: "video" } },
      sender: { replaceTrack: vi.fn() },
    };
    constructor() {
      super();
      peers.push(this);
    }
    getTransceivers() {
      return [this.slot];
    }
    async setRemoteDescription() {}
    async createAnswer() {
      return this.localDescription;
    }
    async setLocalDescription() {}
    async getStats() {
      return new Map([
        [
          "out",
          {
            type: "outbound-rtp",
            kind: "video",
            framesSent: ++this.frames,
            remoteId: "remote",
          },
        ],
        [
          "remote",
          { type: "remote-inbound-rtp", timestamp: performance.now() },
        ],
      ]);
    }
  }
  vi.stubGlobal("RTCPeerConnection", LanPeer);
  let generation = 3;
  const offers = (id: string) =>
    cameras.map((camera_id) => ({
      id: id + camera_id,
      camera_id,
      offer: { type: "offer", sdp: "offer" },
    }));
  const queue = offers("old-");
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url.endsWith("/start")) return Response.json({ binding: "paired" });
      if (url.endsWith("/poll"))
        return Response.json({
          headset_generation: generation,
          offers: queue.splice(0),
        });
      return Response.json({});
    }),
  );
  const wan = { getStats: vi.fn(async () => new Map()), close: vi.fn() };
  const tracks = new Map(
    cameras.map((camera) => [
      camera,
      { readyState: "live" } as MediaStreamTrack,
    ]),
  );
  const failure = vi.fn();
  try {
    const ready = picoVideo(
      "session",
      "grant",
      wan as unknown as RTCPeerConnection,
      tracks,
      life.signal,
      vi.fn(),
      failure,
    );
    await vi.advanceTimersByTimeAsync(1250);
    expect(ready()).toBe(true);
    generation++;
    await vi.advanceTimersByTimeAsync(310);
    expect(ready()).toBe(false);
    expect(peers).toHaveLength(3);
    for (const pc of peers) expect(pc.close).toHaveBeenCalledOnce();
    expect(wan.close).not.toHaveBeenCalled();
    queue.push(...offers("new-"));
    await vi.advanceTimersByTimeAsync(1250);
    expect(ready()).toBe(true);
    expect(peers).toHaveLength(6);
    expect(failure).not.toHaveBeenCalled();
  } finally {
    life.abort();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  }
});
