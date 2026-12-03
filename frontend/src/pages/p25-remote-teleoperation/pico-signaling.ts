import {
  cameras,
  openPicoBridge,
  type Camera,
  type Offer,
} from "./pico-bridge";
import { selectedRoute, type VideoDiagnostics } from "./pico-video";

type Status = {
  id: string;
  state: string;
  frames: number;
  rtcp_reports: number;
  rtcp_age_ms: number | null;
  selected_pair: {
    local: string;
    remote: string;
    local_address?: string;
    remote_address?: string;
  } | null;
};
type CameraSession = {
  id: string;
  answered: boolean;
  expires: number;
  frames: number;
  reports: number;
  frameAt: number;
  reportAt: number;
  seenAt: number;
};
const finiteCount = (n: unknown): n is number =>
  typeof n === "number" && Number.isSafeInteger(n) && n >= 0;
function invalidate(entry: CameraSession) {
  entry.frameAt = entry.reportAt = entry.seenAt = -Infinity;
  entry.frames = entry.reports = -1;
}
function update(entry: CameraSession, s: Status | undefined, now: number) {
  if (
    !s ||
    s.id !== entry.id ||
    !entry.answered ||
    s.state !== "connected" ||
    s.selected_pair?.local !== "relay" ||
    !finiteCount(s.frames) ||
    !finiteCount(s.rtcp_reports) ||
    s.rtcp_age_ms === null ||
    !Number.isFinite(s.rtcp_age_ms) ||
    s.rtcp_age_ms < 0 ||
    s.rtcp_age_ms > 4500
  ) {
    invalidate(entry);
    return;
  }
  if (
    s.frames < entry.frames ||
    s.rtcp_reports < entry.reports ||
    now - entry.seenAt > 1800
  )
    invalidate(entry);
  if (entry.frames >= 0 && s.frames > entry.frames) entry.frameAt = now;
  if (entry.reports >= 0 && s.rtcp_reports > entry.reports)
    entry.reportAt = now - s.rtcp_age_ms;
  entry.frames = s.frames;
  entry.reports = s.rtcp_reports;
  entry.seenAt = now;
}

// This peer has SCTP only. Every native headset SDP goes back to the same
// robot session; the browser creates no PICO video peer or media transceiver.
export function signalPico(
  session: string,
  grant: string,
  pc: RTCPeerConnection,
  life: AbortSignal,
  report: (r: VideoDiagnostics) => void,
  fail: (text: string) => void,
) {
  const dc = pc.createDataChannel("pico-signaling", { ordered: true });
  const current = new Map<Camera, CameraSession>();
  let reply: ReturnType<typeof openPicoBridge> | undefined;
  let lastStatus = performance.now(),
    route = "等待候选对",
    inspecting = false;
  const send = (value: object) => dc.send(JSON.stringify(value));
  const close = (camera: Camera, id: string) => {
    if (current.get(camera)?.id !== id) return;
    current.delete(camera);
    if (dc.readyState === "open")
      send({ type: "close", camera_id: camera, id });
  };
  const reject = (camera: Camera, id: string) => {
    close(camera, id);
    if (!life.aborted) void reply?.(id).catch(() => {});
  };
  function offer(job: Offer) {
    const { id, camera_id: camera } = job;
    const old = current.get(camera);
    if (old) close(camera, old.id);
    const entry: CameraSession = {
      id,
      answered: false,
      expires: performance.now() + 11500,
      frames: -1,
      reports: -1,
      frameAt: -Infinity,
      reportAt: -Infinity,
      seenAt: -Infinity,
    };
    current.set(camera, entry);
    send({ type: "offer", ...job });
  }
  dc.onopen = () => {
    lastStatus = performance.now();
  };
  dc.onclose = () => {
    if (!life.aborted) fail("头显与机器人视频信令已断开");
  };
  dc.onerror = () => {
    if (!life.aborted) fail("头显与机器人视频信令异常");
  };
  dc.onmessage = ({ data }) => {
    if (life.aborted || typeof data !== "string" || data.length > 180000)
      return;
    let msg;
    try {
      msg = JSON.parse(data);
    } catch {
      return;
    }
    if (!msg || typeof msg !== "object") return;
    if (
      msg.type === "status" &&
      msg.cameras &&
      typeof msg.cameras === "object"
    ) {
      lastStatus = performance.now();
      if (!reply)
        reply = openPicoBridge(session, grant, life, offer, fail, {
          headsetChanged() {
            for (const [camera, entry] of current) close(camera, entry.id);
          },
        });
      const details = cameras.map((camera) => {
        const s = msg.cameras[camera] as Status | undefined;
        const entry = current.get(camera);
        if (entry) update(entry, s, lastStatus);
        if (!entry || s?.id !== entry.id) return camera + " 等待头显";
        const pair = s.selected_pair;
        return (
          camera +
          " " +
          s.state +
          " · " +
          (pair
            ? [
                pair.local + "/" + pair.remote,
                pair.local_address,
                pair.remote_address,
              ]
                .filter(Boolean)
                .join(" · ")
            : "等待候选对") +
          " · 已发 " +
          s.frames +
          " 帧 · RTCP " +
          s.rtcp_reports
        );
      });
      report({ route, cameras: details.join(" ｜ ") });
      return;
    }
    const camera: Camera = msg.camera_id;
    const entry = current.get(camera);
    if (!entry || entry.id !== msg.id || entry.expires === Infinity || !reply)
      return;
    if (msg.type === "error") return reject(camera, entry.id);
    if (
      msg.type !== "answer" ||
      msg.answer?.type !== "answer" ||
      typeof msg.answer.sdp !== "string"
    )
      return;
    entry.expires = Infinity;
    void reply(entry.id, msg.answer)
      .then(() => {
        if (current.get(camera) === entry) entry.answered = true;
      })
      .catch(() => close(camera, entry.id));
  };
  const timer = window.setInterval(() => {
    if (life.aborted || dc.readyState !== "open") return;
    const now = performance.now();
    if (now - lastStatus > 8000)
      return fail("机器人未返回头显视频状态，请确认设备支持原应用视频信令");
    for (const [cam, entry] of current)
      if (now > entry.expires) reject(cam, entry.id);
    if (!inspecting) {
      inspecting = true;
      void pc
        .getStats()
        .then((stats) => {
          route = selectedRoute(stats);
        })
        .catch(() => {})
        .finally(() => {
          inspecting = false;
        });
    }
  }, 500);
  life.addEventListener(
    "abort",
    () => {
      clearInterval(timer);
      for (const [cam, entry] of current) close(cam, entry.id);
      dc.close();
    },
    { once: true },
  );
  return () => {
    const now = performance.now();
    return (
      !life.aborted &&
      dc.readyState === "open" &&
      cameras.every((cam) => {
        const e = current.get(cam);
        return (
          e?.answered &&
          now - e.seenAt < 1800 &&
          now - e.frameAt < 1800 &&
          now - e.reportAt < 4500
        );
      })
    );
  };
}
