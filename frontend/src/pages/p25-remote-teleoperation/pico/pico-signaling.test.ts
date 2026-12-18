// @vitest-environment jsdom
import { afterEach, expect, it, vi } from "vitest";
import { cameras } from "./pico-bridge";
import { signalPico } from "./pico-signaling";

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

it("passes native SDP unchanged and requires three current robot relay and RTCP reports", async () => {
  vi.useFakeTimers();
  const offers = cameras.map((camera_id) => ({
    id: camera_id + "-1",
    camera_id,
    offer: { type: "offer", sdp: "v=0\r\na=mid:" + camera_id + "\r\n" },
  }));
  const queue = [...offers];
  let generation = 1;
  const responses: {
    id: string;
    answer?: RTCSessionDescriptionInit;
    error?: boolean;
  }[] = [];
  const ended = vi.fn();
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, options: RequestInit) => {
      const body = JSON.parse(options.body as string);
      expect((options.headers as Record<string, string>).Authorization).toBe(
        "Bearer grant",
      );
      expect(body.session_id).toBe("session");
      if (url.endsWith("/start")) return Response.json({ binding: "active" });
      expect(body.binding).toBe("active");
      if (url.endsWith("/poll"))
        return Response.json({
          offers: queue.splice(0),
          headset_generation: generation,
        });
      if (url.endsWith("/answer")) responses.push(body);
      if (url.endsWith("/stop")) ended();
      return Response.json({});
    }),
  );
  const dc = {
    readyState: "open",
    send: vi.fn(),
    close: vi.fn(),
    onmessage: null,
  } as unknown as RTCDataChannel;
  const createDataChannel = vi.fn(() => dc);
  const pc = {
    createDataChannel,
    getStats: vi.fn(async () => new Map()),
  } as unknown as RTCPeerConnection;
  const life = new AbortController(),
    failed = vi.fn();
  const ready = signalPico(
    "session",
    "grant",
    pc,
    life.signal,
    vi.fn(),
    failed,
  );
  expect(createDataChannel).toHaveBeenCalledWith("pico-signaling", {
    ordered: true,
  });
  const message = (obj: unknown) =>
    dc.onmessage?.call(
      dc,
      new MessageEvent("message", { data: JSON.stringify(obj) }),
    );
  const tick = (count: number, local = "relay") =>
    message({
      type: "status",
      cameras: Object.fromEntries(
        offers.map((o) => [
          o.camera_id,
          {
            id: o.id,
            state: "connected",
            selected_pair: { local, remote: "host" },
            frames: count * 10,
            rtcp_reports: count,
            rtcp_age_ms: 45,
          },
        ]),
      ),
    });
  tick(0);
  await vi.advanceTimersByTimeAsync(1);
  expect(
    vi.mocked(dc.send).mock.calls.map(([text]) => JSON.parse(String(text))),
  ).toEqual(offers.map((o) => ({ type: "offer", ...o })));
  const answer = {
    type: "answer",
    sdp: "v=0\r\na=candidate:1 1 UDP 1 192.0.2.5 1111 typ relay\r\n",
  };
  message({ type: "answer", camera_id: "head", id: "stale", answer });
  for (const o of offers)
    message({ type: "answer", camera_id: o.camera_id, id: o.id, answer });
  await vi.advanceTimersByTimeAsync(1);
  expect(responses.map((r) => [r.id, r.answer])).toEqual(
    offers.map((o) => [o.id, answer]),
  );
  tick(1, "host");
  tick(2, "host");
  expect(ready()).toBe(false);
  tick(3);
  expect(ready()).toBe(false);
  await vi.advanceTimersByTimeAsync(500);
  tick(4);
  expect(ready()).toBe(true);
  // A stale status, a missing camera, or a counter reset must revoke readiness.
  await vi.advanceTimersByTimeAsync(1900);
  expect(ready()).toBe(false);
  tick(6);
  expect(ready()).toBe(false);
  await vi.advanceTimersByTimeAsync(500);
  tick(7);
  expect(ready()).toBe(true);
  message({ type: "status", cameras: {} });
  expect(ready()).toBe(false);
  tick(8);
  tick(9);
  expect(ready()).toBe(true);
  tick(2);
  expect(ready()).toBe(false);
  generation++;
  await vi.advanceTimersByTimeAsync(310);
  expect(ready()).toBe(false);
  for (const o of offers) {
    expect(dc.send).toHaveBeenCalledWith(
      JSON.stringify({ type: "close", camera_id: o.camera_id, id: o.id }),
    );
    message({ type: "answer", camera_id: o.camera_id, id: o.id, answer });
  }
  expect(responses).toHaveLength(3);
  expect(dc.close).not.toHaveBeenCalled();
  queue.push({ ...offers[0]!, id: "head-2" });
  await vi.advanceTimersByTimeAsync(310);
  expect(dc.send).toHaveBeenCalledWith(
    JSON.stringify({ type: "close", camera_id: "head", id: "head-1" }),
  );
  message({ type: "error", camera_id: "head", id: "head-2" });
  await vi.advanceTimersByTimeAsync(1);
  expect(responses.at(-1)).toMatchObject({ id: "head-2", error: true });
  expect(failed).not.toHaveBeenCalled();
  life.abort();
  expect(ended).toHaveBeenCalledOnce();
  expect(dc.close).toHaveBeenCalledOnce();
  expect(ready()).toBe(false);
});
