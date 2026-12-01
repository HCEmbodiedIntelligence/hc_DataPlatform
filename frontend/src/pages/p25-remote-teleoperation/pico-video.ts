import { videoRequest } from "./workstation";

export const cameras = ["head", "d405_left", "d405_right"] as const;
type Camera = (typeof cameras)[number];
type Offer = {
  id: string;
  camera_id: Camera;
  offer: RTCSessionDescriptionInit;
};

export type VideoDiagnostics = {
  route: string;
  cameras: string;
};

export function selectedRoute(stats: RTCStatsReport) {
  for (const transport of stats.values()) {
    if (transport.type !== "transport" || !transport.selectedCandidatePairId)
      continue;
    const pair = stats.get(transport.selectedCandidatePairId);
    if (!pair) continue;
    const local = stats.get(pair.localCandidateId);
    const remote = stats.get(pair.remoteCandidateId);
    if (local && remote)
      return [
        local.candidateType + "/" + remote.candidateType,
        local.relayProtocol || local.protocol,
      ]
        .filter(Boolean)
        .join(" · ");
  }
  return "等待候选对";
}

function gathered(pc: RTCPeerConnection, signal: AbortSignal) {
  return new Promise<void>((resolve, reject) => {
    const finish = () => {
      if (signal.aborted || pc.iceGatheringState === "complete") {
        pc.removeEventListener("icegatheringstatechange", finish);
        signal.removeEventListener("abort", finish);
        if (signal.aborted) reject(signal.reason);
        else resolve();
      }
    };
    signal.addEventListener("abort", finish, { once: true });
    pc.addEventListener("icegatheringstatechange", finish);
    finish();
  });
}

// The platform owns one WAN peer. Each native headset offer needs its own LAN answer.
export function picoVideo(
  session: string,
  grant: string,
  platformPeer: RTCPeerConnection,
  sources: Map<string, MediaStreamTrack>,
  life: AbortSignal,
  diagnostics: (value: VideoDiagnostics) => void,
  fail: (message: string) => void,
) {
  const peers = new Map<Camera, RTCPeerConnection>();
  const freshUntil = new Map<Camera, number>();
  const frames = new Map<Camera, number>();
  let binding = "";
  let polling = false;
  let inspecting = false;
  let lastInspection = -Infinity;
  const credentials = () => ({ session_id: session, binding });
  const timeout = (ms: number) =>
    AbortSignal.any([life, AbortSignal.timeout(ms)]);

  const answer = async (job: Offer) => {
    const { id, camera_id: camera, offer } = job;
    const source = sources.get(camera);
    const pc = new RTCPeerConnection({ iceServers: [] });
    const previous = peers.get(camera);
    peers.set(camera, pc);
    freshUntil.delete(camera);
    frames.delete(camera);
    previous?.close();
    const signal = timeout(7000);
    try {
      if (!cameras.includes(camera) || !source || source.readyState !== "live")
        throw new Error("camera unavailable");
      await pc.setRemoteDescription(offer);
      const video = pc
        .getTransceivers()
        .filter((t) => t.receiver.track.kind === "video");
      const slot = video[0];
      if (!slot || video.length !== 1 || pc.getTransceivers().length !== 1)
        throw new Error("expected one video track");
      await slot.sender.replaceTrack(source);
      slot.direction = "sendonly";
      await pc.setLocalDescription(await pc.createAnswer());
      await gathered(pc, signal);
      if (peers.get(camera) !== pc) throw new Error("offer superseded");
      await videoRequest(
        "answer",
        grant,
        { ...credentials(), id, answer: pc.localDescription },
        signal,
      );
    } catch {
      if (peers.get(camera) === pc) peers.delete(camera);
      pc.close();
      if (!life.aborted)
        await videoRequest(
          "answer",
          grant,
          { ...credentials(), id, error: true },
          timeout(2000),
        ).catch(() => {});
    }
  };

  const inspect = async () => {
    if (inspecting || performance.now() - lastInspection < 900) return;
    inspecting = true;
    lastInspection = performance.now();
    try {
      const route = selectedRoute(await platformPeer.getStats());
      const details = await Promise.all(
        cameras.map(async (camera) => {
          const pc = peers.get(camera);
          if (!pc || pc.connectionState !== "connected")
            return camera + " 等待头显";
          const stats = await pc.getStats();
          if (pc !== peers.get(camera)) return camera + " 重新连接中";
          const reports = Array.from(stats.values());
          const outbound = reports.find(
            (r) => r.type === "outbound-rtp" && r.kind === "video",
          );
          const remote = outbound && stats.get(outbound.remoteId);
          const now = performance.now();
          if (
            outbound &&
            outbound.framesSent > (frames.get(camera) ?? 0) &&
            remote?.type === "remote-inbound-rtp" &&
            (remote.timestamp > 1e12 ? Date.now() : now) - remote.timestamp <
              8000
          )
            freshUntil.set(camera, now + 2200);
          frames.set(camera, outbound?.framesSent ?? 0);
          return (
            camera +
            " 已发 " +
            (outbound?.framesSent ?? 0) +
            " 帧 · RTCP " +
            (remote ? "已收到" : "等待")
          );
        }),
      );
      if (!life.aborted) diagnostics({ route, cameras: details.join(" ｜ ") });
    } finally {
      inspecting = false;
    }
  };

  const poll = async () => {
    if (polling || life.aborted) return;
    polling = true;
    try {
      if (!binding) {
        const result = await videoRequest<{ binding: string }>(
          "start",
          grant,
          { session_id: session, cameras },
          timeout(4000),
        );
        binding = result.binding;
      }
      const { offers } = await videoRequest<{ offers: Offer[] }>(
        "poll",
        grant,
        credentials(),
        timeout(4000),
      );
      life.throwIfAborted();
      for (const job of offers) void answer(job);
      void inspect().catch(() => freshUntil.clear());
    } catch (err) {
      if (!life.aborted)
        fail(err instanceof Error ? err.message : "PICO 工位已断开");
    } finally {
      polling = false;
    }
  };
  const timer = window.setInterval(poll, 300);
  life.addEventListener(
    "abort",
    () => {
      window.clearInterval(timer);
      peers.forEach((pc) => pc.close());
      peers.clear();
      if (binding)
        void videoRequest(
          "stop",
          grant,
          credentials(),
          AbortSignal.timeout(1500),
        ).catch(() => {});
    },
    { once: true },
  );
  void poll();
  return () =>
    cameras.every(
      (camera) =>
        peers.get(camera)?.connectionState === "connected" &&
        (freshUntil.get(camera) ?? 0) > performance.now(),
    );
}
