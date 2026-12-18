// @vitest-environment jsdom
import { afterEach, expect, it, vi } from "vitest";
import { gatherOffer, sessionIceConfiguration } from "./connection";

const base =
  "v=0\r\na=group:BUNDLE 0 1\r\nm=video 9 UDP/TLS/RTP/SAVPF 96\r\na=mid:0\r\n";
const candidate = "a=candidate:1 1 udp 1 192.0.2.1 49000 typ relay\r\n";
const wrist = "m=video 9 UDP/TLS/RTP/SAVPF 96\r\na=mid:1\r\n";

afterEach(() => vi.useRealTimers());

it("uses the signed TCP allocation for strict relay and preserves ordinary ICE", () => {
  const udp = {
    urls: "turn:test?transport=udp",
    username: "udp",
    credential: "a",
  };
  const tcp = {
    urls: "turn:test?transport=tcp",
    username: "tcp",
    credential: "b",
  };
  expect(sessionIceConfiguration([udp, tcp], "relay")).toEqual({
    bundlePolicy: "max-bundle",
    iceTransportPolicy: "relay",
    iceServers: [tcp],
  });
  expect(sessionIceConfiguration([udp, tcp], "ordinary").iceServers).toEqual([
    udp,
    tcp,
  ]);
  expect(sessionIceConfiguration([udp], "relay").iceServers).toEqual([udp]);
  expect(() =>
    sessionIceConfiguration([{ urls: "stun:test" }], "relay"),
  ).toThrow("TURN");
});

it("publishes the BUNDLE relay before gathering completes and renews the reservation while waiting", async () => {
  vi.useFakeTimers();
  const pc = {
    localDescription: { sdp: base + wrist + candidate },
    iceGatheringState: "gathering",
  };
  const renew = vi.fn(async () => {});
  const offer = gatherOffer(
    pc as RTCPeerConnection,
    true,
    new AbortController().signal,
    renew,
  );
  await vi.advanceTimersByTimeAsync(5100);
  expect(renew).toHaveBeenCalledOnce();
  pc.localDescription.sdp = base + candidate + wrist;
  await vi.advanceTimersByTimeAsync(80);
  await expect(offer).resolves.toBe(pc.localDescription.sdp);
});

it("rejects a completed offer without a relay and honors cancellation during gathering", async () => {
  const pc = {
    localDescription: { sdp: base + wrist },
    iceGatheringState: "complete",
  };
  const life = new AbortController();
  await expect(
    gatherOffer(pc as RTCPeerConnection, true, life.signal, vi.fn()),
  ).rejects.toThrow("中继候选");
  pc.iceGatheringState = "gathering";
  const result = gatherOffer(
    pc as RTCPeerConnection,
    true,
    life.signal,
    vi.fn(),
  );
  life.abort(new Error("cancel"));
  await expect(result).rejects.toThrow("cancel");
});

it("publishes a TURN candidate from a data-only native PICO session", async () => {
  const sdp =
    "v=0\r\na=group:BUNDLE 0\r\nm=application 9 UDP/DTLS/SCTP webrtc-datachannel\r\na=mid:0\r\n" +
    candidate;
  const pc = {
    localDescription: { sdp },
    iceGatheringState: "gathering",
  } as RTCPeerConnection;
  await expect(
    gatherOffer(pc, true, new AbortController().signal, vi.fn()),
  ).resolves.toBe(sdp);
});
