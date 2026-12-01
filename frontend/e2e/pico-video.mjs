// From frontend: node e2e/pico-video.mjs
import assert from "node:assert/strict";
import { chromium } from "@playwright/test";
import { createServer } from "vite";

// Optionally exercise the strict WAN policy with a loopback TURN fixture.
const relayPort = process.env.HC_TEST_TURN_PORT;
const relay = relayPort
  ? {
      urls: "turn:127.0.0.1:" + relayPort + "?transport=tcp",
      username: "fixture",
      credential: process.env.HC_TEST_TURN_CREDENTIAL,
    }
  : null;
const server = await createServer({
  configFile: false,
  appType: "custom",
  logLevel: "error",
  server: { host: "127.0.0.1", port: 0 },
});
await server.listen();
let browser;
try {
  browser = await chromium.launch();
  const page = await browser.newPage();
  const origin = server.resolvedUrls.local[0];
  await page.route(origin + "test", (route) =>
    route.fulfill({
      contentType: "text/html",
      body: "<main>HC PICO video regression</main>",
    }),
  );
  await page.goto(origin + "test");
  await page.evaluate(async () => {
    const { default: styles } = await import(
      "/src/pages/p25-remote-teleoperation/styles.module.css"
    );
    const player = document.createElement("video");
    player.className = styles.player;
    document.body.append(player);
    if (getComputedStyle(player).display !== "block")
      throw new Error("desktop player is not visible");
    player.hidden = true;
    if (player.getClientRects().length)
      throw new Error("native PICO player occupied screen space");
    player.remove();
  });
  const result = await page.evaluate(async (relay) => {
    const { picoVideo, cameras, selectedRoute } = await import(
      "/src/pages/p25-remote-teleoperation/pico-video.ts"
    );
    const grant = "regression",
      binding = "binding",
      session = "one";
    const { sessionIceConfiguration } = await import(
      "/src/pages/p25-remote-teleoperation/connection.ts"
    );
    const { workstationSdp, watchWorkstationRelay } = await import(
      "/src/pages/p25-remote-teleoperation/workstation-relay.ts"
    );
    const config = relay ? sessionIceConfiguration([relay], "workstation") : {};
    const robot = new RTCPeerConnection(config),
      workstation = new RTCPeerConnection(config);
    const received = new Set();
    robot.ondatachannel = ({ channel }) => {
      channel.onmessage = ({ data }) =>
        received.add(channel.label + ":" + data);
    };
    const headsets = new Map(),
      videos = new Map(),
      sources = new Map();
    const painters = [],
      tracks = [],
      offers = [],
      diagnostics = [];
    const life = new AbortController();
    const actualFetch = window.fetch,
      delay = (ms) => new Promise((r) => setTimeout(r, ms));
    let stopped = false,
      failure = "",
      pending = [];
    async function wait(check, name, ms = 16000) {
      const deadline = performance.now() + ms;
      while (!(await check())) {
        if (failure || performance.now() > deadline)
          throw new Error(
            name + ": " + (failure || JSON.stringify(diagnostics.at(-1))),
          );
        await delay(60);
      }
    }
    async function local(pc, description) {
      await pc.setLocalDescription(description);
      await wait(
        () => pc.iceGatheringState === "complete",
        "ICE gathering",
        5000,
      );
      return pc.localDescription.toJSON();
    }
    function addVideo(track) {
      const el = document.createElement("video");
      el.muted = true;
      el.autoplay = true;
      el.srcObject = new MediaStream([track]);
      document.body.append(el);
      return el;
    }
    // Only the bridge control requests are emulated. Both media hops use ICE,
    // DTLS, RTP encoders/decoders and RTCP from the browser.
    window.fetch = async (url, options) => {
      if (!String(url).startsWith("http://127.0.0.1:47653/video/"))
        return actualFetch(url, options);
      const {
        session_id,
        id,
        answer,
        error,
        cameras: ids,
        binding: key,
      } = JSON.parse(options.body);
      if (
        options.headers.Authorization !== "Bearer " + grant ||
        session_id !== session
      )
        return new Response(null, { status: 401 });
      if (
        url.endsWith("/start") &&
        JSON.stringify(ids) === JSON.stringify(cameras)
      )
        return Response.json({ binding });
      if (key !== binding) return new Response(null, { status: 409 });
      if (url.endsWith("/poll"))
        return Response.json({ offers: pending.splice(0) });
      if (url.endsWith("/answer")) {
        if (error || !headsets.has(id)) {
          failure = "rejected offer " + id;
          return Response.json({});
        }
        await headsets.get(id).setRemoteDescription(answer);
      }
      if (url.endsWith("/stop")) stopped = true;
      return Response.json({});
    };
    try {
      const colors = ["rgb(240,20,20)", "rgb(20,240,20)", "rgb(20,20,240)"];
      const slots = cameras.map(() =>
        workstation.addTransceiver("video", { direction: "recvonly" }),
      );
      workstation.ontrack = ({ track, transceiver }) => {
        sources.set(cameras[slots.indexOf(transceiver)], track);
        addVideo(track);
      };
      const motion = workstation.createDataChannel("vr-control.v1", {
        ordered: false,
        maxRetransmits: 0,
      });
      const operator = workstation.createDataChannel("hc-operator.v1");
      const offer = await local(workstation, await workstation.createOffer());
      if (relay) offer.sdp = workstationSdp(offer.sdp, "offer");
      await robot.setRemoteDescription(offer);
      for (const [index, slot] of robot.getTransceivers().entries()) {
        const canvas = document.createElement("canvas");
        canvas.width = 96;
        canvas.height = 64;
        const ctx = canvas.getContext("2d");
        let frame = 0;
        function paint() {
          ctx.fillStyle = colors[index];
          ctx.fillRect(0, 0, 96, 64);
          ctx.fillStyle = "white";
          ctx.fillRect(frame++ % 70, 44, 6, 4);
        }
        paint();
        painters.push(setInterval(paint, 60));
        const [track] = canvas.captureStream(16).getVideoTracks();
        tracks.push(track);
        await slot.sender.replaceTrack(track);
        slot.direction = "sendonly";
      }
      const answer = await local(robot, await robot.createAnswer());
      if (relay) {
        answer.sdp = workstationSdp(
          answer.sdp.replace(/^m=/m, "a=x-hc-turn:relay-tcp-v1\r\nm="),
          "answer",
        );
      }
      await workstation.setRemoteDescription(answer);
      if (relay) {
        let routed = false;
        watchWorkstationRelay(
          workstation,
          life.signal,
          () => {
            routed = true;
          },
          (e) => {
            failure = e;
          },
        );
        await wait(() => routed, "verified WAN relay pair");
      }
      await wait(
        () => motion.readyState === "open" && operator.readyState === "open",
        "WAN data channels",
      );
      motion.send("sample");
      operator.send("observe");
      await wait(
        () =>
          received.has("vr-control.v1:sample") &&
          received.has("hc-operator.v1:observe"),
        "WAN data receipts",
      );
      await wait(
        () =>
          sources.size === cameras.length &&
          workstation.connectionState === "connected",
        "WAN tracks",
      );
      for (const camera of cameras) {
        const pc = new RTCPeerConnection();
        headsets.set(camera, pc);
        pc.addTransceiver("video", { direction: "recvonly" });
        pc.ontrack = ({ track }) => videos.set(camera, addVideo(track));
        offers.push({
          id: camera,
          camera_id: camera,
          offer: await local(pc, await pc.createOffer()),
        });
      }
      pending = offers.slice();
      const ready = picoVideo(
        session,
        grant,
        workstation,
        sources,
        life.signal,
        (d) => diagnostics.push(d),
        (e) => {
          failure = e;
        },
      );
      await wait(ready, "three connected headsets with fresh RTCP");
      const canvas = document.createElement("canvas");
      canvas.width = canvas.height = 1;
      const ctx = canvas.getContext("2d", { willReadFrequently: true });
      const decoded = [];
      for (const [index, camera] of cameras.entries()) {
        const pc = headsets.get(camera),
          el = videos.get(camera);
        let inbound;
        await wait(async () => {
          inbound = [...(await pc.getStats()).values()].find(
            (r) => r.type === "inbound-rtp" && r.kind === "video",
          );
          return el?.readyState >= 2 && inbound?.framesDecoded >= 5;
        }, camera + " decoding");
        ctx.drawImage(el, 8, 8, 1, 1, 0, 0, 1, 1);
        const rgb = [...ctx.getImageData(0, 0, 1, 1).data].slice(0, 3);
        if (!rgb.every((n, i) => (i === index ? n > 170 : n < 80)))
          throw new Error(camera + " got wrong camera pixels " + rgb);
        decoded.push({ camera, frames: inbound.framesDecoded, rgb });
      }
      const route = selectedRoute(await workstation.getStats());
      headsets.get(cameras[1]).close();
      await wait(() => !ready(), "loss of wrist video clears readiness", 15000);
      life.abort();
      await wait(() => stopped, "stop binding");
      return {
        route,
        decoded,
        received: [...received],
        stopped,
        readyAfterDisconnect: ready(),
      };
    } finally {
      life.abort();
      for (const t of painters) clearInterval(t);
      for (const t of tracks) t.stop();
      for (const pc of headsets.values()) pc.close();
      robot.close();
      workstation.close();
      window.fetch = actualFetch;
    }
  }, relay);
  assert.match(result.route, relay ? /relay\/relay · tcp/ : /host\/host/);
  assert.equal(result.readyAfterDisconnect, false);
  assert.equal(result.stopped, true);
  console.log(JSON.stringify(result));
} finally {
  await browser?.close();
  await server.close();
}
