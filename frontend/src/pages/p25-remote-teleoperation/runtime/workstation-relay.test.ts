// @vitest-environment jsdom
import { expect, it, vi } from "vitest";
import { sessionIceConfiguration } from "./connection";
import { workstationSdp, watchWorkstationRelay } from "./workstation-relay";

const policy = "a=x-hc-turn:relay-tcp-v1";
const relay =
  "a=candidate:r 1 udp 100 192.0.2.40 49182 typ relay raddr 0.0.0.0 rport 0";
const host = "a=candidate:h 1 udp 110 192.0.2.12 6300 typ host";
const header = ["v=0", "a=group:BUNDLE 0 1 2 data"];
function fixture(candidates: string[][], mark = true) {
  const media = ["0", "1", "2", "data"].flatMap((mid, index) => [
    mid === "data"
      ? "m=application 9 UDP/DTLS/SCTP webrtc-datachannel"
      : "m=video 9 UDP/TLS/RTP/SAVPF 96",
    "a=mid:" + mid,
    ...candidates[index]!,
    "a=end-of-candidates",
  ]);
  return [...header, ...(mark ? [policy] : []), ...media, ""].join("\r\n");
}
it("requires authenticated TURN/TCP or TURN/TLS even when only UDP, STUN, or an unsigned TCP service is available", () => {
  const urls = [
    "stun:example.org",
    "turn:example.org?transport=udp",
    "turns:example.org?transport=udp",
    "turn:example.org?transport=tcp",
    "turns:example.org",
  ];
  const signed = urls.map((urls) => ({
    urls,
    username: "user",
    credential: "secret",
  }));
  const unsigned = { urls: urls[3]! };
  expect(sessionIceConfiguration([...signed, unsigned], "workstation")).toEqual(
    {
      bundlePolicy: "max-bundle",
      iceTransportPolicy: "relay",
      iceServers: signed.slice(3),
    },
  );
  expect(() =>
    sessionIceConfiguration([...signed.slice(0, 3), unsigned], "workstation"),
  ).toThrow("TURN/TCP");
});
it("marks the API-bound offer and accepts aiortc BUNDLE answers with tag-only or repeated relay candidates", () => {
  const offer = fixture([[relay], [], [], []], false)
    .replace("m=application 9", "m=application 0")
    .replace("a=mid:data", "a=mid:data\r\na=bundle-only");
  expect(workstationSdp(offer, "offer")).toBe(
    offer.replace("m=video", policy + "\r\nm=video"),
  );
  for (const answer of [
    fixture([[relay], [], [], []]),
    fixture([[relay], [relay], [relay], [relay]]),
  ])
    expect(workstationSdp(answer, "answer")).toBe(answer);
});
it("rejects older, non-relay, split and rejected transports before applying the remote description", () => {
  const good = fixture([[relay], [], [], []]);
  for (const bad of [
    fixture([[relay], [], [], []], false),
    fixture([[], [], [], []]),
    fixture([[], [relay], [], []]),
    fixture([[relay, host], [], [], []]),
    fixture([[relay], [], [], [host]]),
    fixture([[host.replace("host", "prflx")], [], [], []]),
    good.replace("0 1 2 data", "0 1 2"),
    good.replace("a=mid:2", "a=mid:1"),
    good.replace("m=application 9", "m=application 0"),
    good.replace("m=application 9", "m=audio 9"),
    good.replace(policy, "a=x-hc-turn:legacy"),
    good.replace(policy, policy + "\r\n" + policy),
    good
      .replace(policy + "\r\n", "")
      .replace("a=mid:0", "a=mid:0\r\n" + policy),
  ])
    expect(() => workstationSdp(bad, "answer")).toThrow();
  expect(() =>
    workstationSdp(fixture([[relay], [], [host], []], false), "offer"),
  ).toThrow();
});
it("gates forwarding on the selected relay/relay pair for the shared SCTP and video DTLS transport", () => {
  const ice = Object.assign(new EventTarget(), {
    getSelectedCandidatePair: vi.fn<() => object | null>(() => null),
  });
  const transport = { iceTransport: ice };
  const tracks = [0, 1, 2].map(() => ({ receiver: { transport } }));
  const pc = {
    sctp: { transport },
    getTransceivers: () => tracks,
  } as unknown as RTCPeerConnection;
  const life = new AbortController(),
    ready = vi.fn(),
    fail = vi.fn();
  watchWorkstationRelay(pc, life.signal, ready, fail);
  expect(ready).not.toHaveBeenCalled();
  ice.getSelectedCandidatePair.mockReturnValue({
    local: { type: "relay" },
    remote: { type: "relay" },
  });
  ice.dispatchEvent(new Event("statechange"));
  ice.dispatchEvent(new Event("selectedcandidatepairchange"));
  expect(ready).toHaveBeenCalledTimes(1);
  ice.getSelectedCandidatePair.mockReturnValue({
    local: { type: "relay" },
    remote: { type: "prflx" },
  });
  ice.dispatchEvent(new Event("selectedcandidatepairchange"));
  expect(fail).toHaveBeenCalledOnce();
  life.abort();
  tracks[1]!.receiver.transport = { iceTransport: ice };
  const wrong = vi.fn();
  watchWorkstationRelay(pc, new AbortController().signal, ready, wrong);
  expect(wrong).toHaveBeenCalledOnce();
});
