import { cameras, picoVideo } from "../pico/pico-video";
import { workstationSdp, watchWorkstationRelay } from "./workstation-relay";
import { signalPico } from "../pico/pico-signaling";
import type { DesktopInput } from "./desktop-session";
import { request, type RequestMethod } from "../../../shared/api/http-client";
import type { components } from "../../../shared/api/generated/platform";
import type { DeviceStatus } from "../pico/vr-view";

type Schema = components["schemas"];
export type OnlineRobot = Schema["RobotPresence"];

function api<T>(
  org: string,
  suffix: string,
  method: RequestMethod,
  body?: unknown,
  signal?: AbortSignal,
) {
  return request<T>({
    method,
    scopeMode: "organization",
    scope: { organizationId: org },
    path: `/organizations/${encodeURIComponent(org)}/teleoperation/robots${suffix}`,
    body,
    signal,
    cache: "no-store",
  });
}

export function onlineRobots(org: string, signal: AbortSignal) {
  return api<OnlineRobot[]>(org, "", "GET", undefined, signal);
}

function pause(ms: number, signal: AbortSignal) {
  return new Promise<void>((resolve, reject) => {
    signal.throwIfAborted();
    const aborted = () => {
      clearTimeout(timer);
      reject(signal.reason);
    };
    const timer = window.setTimeout(() => {
      signal.removeEventListener("abort", aborted);
      resolve();
    }, ms);
    signal.addEventListener("abort", aborted, { once: true });
  });
}

export function sessionIceConfiguration(
  servers: Schema["IceServer"][],
  mode: "ordinary" | "relay" | "workstation",
): RTCConfiguration {
  const signed = servers.map((s) => ({
    urls: s.urls,
    username: s.username ?? undefined,
    credential: s.credential ?? undefined,
  }));
  if (mode === "ordinary")
    return { iceTransportPolicy: "all", iceServers: signed };
  if (mode === "workstation") {
    const tcp = signed.filter(
      (s) =>
        s.username &&
        s.credential &&
        /^(?:turns:[^?]+(?:\?transport=tcp)?|turn:[^?]+\?transport=tcp)$/i.test(
          s.urls,
        ),
    );
    if (!tcp.length) throw new Error("平台未签发可用的 TURN/TCP 临时凭据");
    return {
      bundlePolicy: "max-bundle",
      iceTransportPolicy: "relay",
      iceServers: tcp,
    };
  }
  const turn = signed.filter((s) => /^turns?:/i.test(s.urls));
  const tcp = turn.filter(
    (s) => /^turns:/i.test(s.urls) || /[?&]transport=tcp(?:&|$)/i.test(s.urls),
  );
  if (!turn.length) throw new Error("平台未签发本次会话的 TURN 配置");
  return {
    bundlePolicy: "max-bundle",
    iceTransportPolicy: "relay",
    iceServers: tcp.length ? tcp : turn,
  };
}

// All three video sections and SCTP use the same ICE transport in max-bundle
// mode. Send a non-trickle offer as soon as its BUNDLE tag contains a relay.
function hasBundleRelay(sdp: string) {
  const [header, ...media] = sdp.split(/^m=/m);
  const tag = /^a=group:BUNDLE ([^\s]+)/m.exec(header ?? "")?.[1];
  if (!tag) return false;
  return media.some(
    (section) =>
      /^a=mid:([^\s]+)/m.exec(section)?.[1] === tag &&
      /^a=candidate:[^\r\n]* typ relay(?: |\r?$)/m.test(section),
  );
}

export async function gatherOffer(
  pc: RTCPeerConnection,
  relayOnly: boolean,
  signal: AbortSignal,
  renew: () => Promise<unknown>,
  allocationErrors: Set<number> = new Set(),
) {
  const start = performance.now();
  let renewed = start;
  for (;;) {
    signal.throwIfAborted();
    const sdp = pc.localDescription?.sdp;
    const complete = pc.iceGatheringState === "complete";
    if (sdp && (relayOnly ? hasBundleRelay(sdp) : complete)) return sdp;
    const now = performance.now();
    if (complete || now - start >= (relayOnly ? 16000 : 9000))
      throw new Error(
        relayOnly
          ? "未能从平台 TURN 获取中继候选，请检查工位到 TURN 的连接" +
            (allocationErrors.size
              ? "（ICE " + [...allocationErrors].join(", ") + "）"
              : "")
          : "本机 ICE 候选收集超时",
      );
    if (now - renewed >= 5000) {
      await renew();
      renewed = performance.now();
    } else {
      await pause(60, signal);
    }
  }
}

export async function connectRobot(
  org: string,
  robot: string,
  signal: AbortSignal,
  report: (phase: string) => void,
  devices: (status: DeviceStatus) => void,
  desktop?: DesktopInput,
  assignedSession?: (id: string) => void,
  operator?: DesktopInput["operator"],
) {
  let xr: XRSession | undefined;
  if (!desktop) {
    if (!navigator.xr) throw new Error("浏览器无法访问本机 VR");
    xr = await navigator.xr.requestSession("immersive-vr");
  }
  if (signal.aborted) {
    await xr?.end();
    return;
  }
  const life = new AbortController();
  const active = AbortSignal.any([signal, life.signal]);
  const root = `/${encodeURIComponent(robot)}/sessions`;
  const video = desktop?.video ?? document.createElement("video");
  video.muted = true;
  video.playsInline = true;
  let pc: RTCPeerConnection | undefined;
  let id: string | undefined;
  const end = () => life.abort();
  xr?.addEventListener("end", end, { once: true });
  const closePeer = () => {
    pc?.close();
    video.pause();
    video.srcObject = null;
    void xr?.end().catch(() => {});
  };
  active.addEventListener("abort", closePeer, { once: true });
  try {
    report("正在建立连接");
    const assigned = await api<Schema["Assignment"]>(
      org,
      root,
      "POST",
      undefined,
      AbortSignal.any([active, AbortSignal.timeout(6000)]),
    );
    if (!assigned.session_id) throw new Error("平台未分配连接会话");
    id = assigned.session_id;
    active.throwIfAborted();
    assignedSession?.(id);
    const path = `${root}/${id}/sync`;
    const workstation = desktop?.pico?.path === "workstation";
    const relayOnly = !!desktop?.pico;
    pc = new RTCPeerConnection(
      sessionIceConfiguration(
        assigned.ice_servers ?? [],
        workstation ? "workstation" : relayOnly ? "relay" : "ordinary",
      ),
    );
    const allocationErrors = new Set<number>();
    pc.onicecandidateerror = (event) => allocationErrors.add(event.errorCode);
    const native = desktop?.pico?.path === "native";
    const cameraIds = native ? [] : desktop?.pico ? cameras : ["head"];
    const slots = cameraIds.map(() =>
      pc!.addTransceiver("video", { direction: "recvonly" }),
    );
    const sources = new Map<string, MediaStreamTrack>();
    let headsetReady: (() => boolean) | undefined;
    const channel = pc.createDataChannel("vr-control.v1", {
      ordered: false,
      maxRetransmits: 0,
    });
    const fail = (message: string) => life.abort(new Error(message));
    if (native && desktop?.pico) {
      headsetReady = signalPico(
        id,
        desktop.pico.grant,
        pc,
        active,
        desktop.pico.report,
        fail,
      );
    }
    channel.onclose = () => fail("控制通道已断开");
    channel.onerror = () => fail("控制通道异常");
    pc.onconnectionstatechange = () => {
      if (
        pc?.connectionState === "failed" ||
        pc?.connectionState === "disconnected"
      )
        fail("机器人网络连接已中断");
    };
    const showHead = (track: MediaStreamTrack) => {
      video.srcObject = new MediaStream([track]);
      void video.play().catch(() => fail("无法播放机器人视频"));
    };
    pc.ontrack = ({ track, transceiver }) => {
      if (track.kind !== "video") return;
      track.onended = () => fail("机器人视频轨已结束");
      const camera = cameraIds[slots.indexOf(transceiver)];
      if (!camera) return;
      sources.set(camera, track);
      if (camera === "head" && !workstation) showHead(track);
    };
    if (desktop) {
      const { startDesktop } = await import("./desktop-session");
      startDesktop(
        pc,
        channel,
        id,
        active,
        desktop,
        devices,
        () => !desktop.pico || !!headsetReady?.(),
      );
    } else if (xr) {
      const { showInHeadset } = await import("../pico/vr-view");
      const { createOperatorGate } = await import("./operator-gate");
      let validUntil = -Infinity,
        released = false,
        enabled = false;
      const sessionXR = xr;
      const gate = createOperatorGate(
        pc,
        id,
        "webxr",
        active,
        () => ({
          valid:
            sessionXR.visibilityState === "visible" &&
            performance.now() < validUntil,
          released,
        }),
        (controls, ready, on, text) => {
          enabled = on;
          operator?.(controls, ready, on, text);
        },
      );
      const timer = window.setInterval(gate.tick, 100);
      active.addEventListener("abort", () => clearInterval(timer), {
        once: true,
      });
      await showInHeadset(xr, video, channel, id, active, devices, {
        sample(valid, gripsReleased) {
          validUntil = valid ? performance.now() + 250 : -Infinity;
          released = gripsReleased;
          return gate.tick();
        },
        activate() {
          if (enabled) gate.controls.disable();
          else gate.controls.enable();
        },
        enabled: () => enabled,
      });
    }
    active.throwIfAborted();
    if (relayOnly) report("正在从平台 TURN 获取中继候选");
    await pc.setLocalDescription(await pc.createOffer());
    let offer: string | undefined = await gatherOffer(
      pc,
      relayOnly,
      active,
      () =>
        api(
          org,
          path,
          "POST",
          {},
          AbortSignal.any([active, AbortSignal.timeout(6000)]),
        ),
      allocationErrors,
    );
    if (workstation) offer = workstationSdp(offer, "offer");
    const deadline = performance.now() + 30000;
    while (!active.aborted) {
      const state = await api<Schema["OperatorState"]>(
        org,
        path,
        "POST",
        offer ? { offer } : {},
        AbortSignal.any([active, AbortSignal.timeout(6000)]),
      );
      active.throwIfAborted();
      offer = undefined;
      if (state.answer && !pc.remoteDescription) {
        await pc.setRemoteDescription({
          type: "answer",
          sdp: workstation
            ? workstationSdp(state.answer, "answer")
            : state.answer,
        });
        active.throwIfAborted();
        if (desktop?.pico && !native) {
          if (
            slots.some((s) => s.currentDirection !== "recvonly") ||
            sources.size !== cameras.length
          )
            throw new Error(
              "机器人未返回头部和双腕三路视频，请检查设备视频配置",
            );
          const peer = pc,
            session = id,
            pico = desktop.pico;
          watchWorkstationRelay(
            peer,
            active,
            () => {
              showHead(sources.get("head")!);
              headsetReady = picoVideo(
                session,
                pico.grant,
                peer,
                sources,
                active,
                pico.report,
                fail,
              );
            },
            fail,
          );
        }
      }
      const connected =
        pc.connectionState === "connected" &&
        channel.readyState === "open" &&
        (!workstation || !!headsetReady);
      report(connected ? "已连接" : "等待机器人建立通道");
      if (!connected && performance.now() > deadline)
        throw new Error("机器人连接超时，请检查网络和 ICE 配置");
      await pause(connected ? 3000 : 750, active);
    }
    active.throwIfAborted();
  } catch (error) {
    if (!active.aborted || active.reason?.name !== "AbortError")
      throw active.aborted ? active.reason : error;
  } finally {
    xr?.removeEventListener("end", end);
    life.abort();
    if (id) void api(org, `${root}/${id}`, "DELETE").catch(() => {});
  }
}
