// Pass HC_TELEOP_ROOT and a Python installation with the robot's WebRTC dependencies.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { createInterface } from "node:readline";
import { fileURLToPath } from "node:url";
import { chromium } from "@playwright/test";
import { createServer } from "vite";

const robotRoot = process.env.HC_TELEOP_ROOT;
assert.ok(
  robotRoot,
  "set HC_TELEOP_ROOT to the HC-teleop-remote-control checkout",
);

const server = await createServer({
  configFile: false,
  appType: "custom",
  logLevel: "error",
  server: { host: "127.0.0.1", port: 0 },
});
await server.listen();
const origin = server.resolvedUrls.local[0];

const remote = spawn(
  process.env.HC_TELEOP_PYTHON || "python3",
  [
    "-u",
    fileURLToPath(new URL("./desktop-input-peer.py", import.meta.url)),
    origin,
  ],
  {
    cwd: robotRoot,
    env: {
      ...process.env,
      PYTHONPATH: [robotRoot, process.env.PYTHONPATH]
        .filter(Boolean)
        .join(process.platform === "win32" ? ";" : ":"),
    },
    stdio: ["pipe", "pipe", "inherit"],
  },
);
const lines = createInterface({ input: remote.stdout })[Symbol.asyncIterator]();
async function receive() {
  const { value, done } = await lines.next();
  if (done) throw new Error("bridge/peer stopped");
  return JSON.parse(value);
}
async function rpc(action, extra = {}) {
  remote.stdin.write(JSON.stringify({ action, ...extra }) + "\n");
  return receive();
}
let browser;
try {
  const settings = await receive();
  browser = await chromium.launch(
    process.env.CHROMIUM_BINARY
      ? { executablePath: process.env.CHROMIUM_BINARY }
      : {},
  );
  const page = await browser.newPage();
  await page.exposeFunction("answer", (sdp) => rpc("answer", { sdp }));
  await page.exposeFunction("metrics", () => rpc("metrics"));
  await page.route(origin + "test", (route) =>
    route.fulfill({
      contentType: "text/html",
      body: "<video autoplay muted playsinline></video>",
    }),
  );
  await page.goto(origin + "test");
  const result = await page.evaluate(async ({ ticket, port, session }) => {
    const { startDesktop } = await import(
      "/src/pages/p25-remote-teleoperation/desktop-session.ts"
    );
    const { readWorkstation, ticketKey } = await import(
      "/src/pages/p25-remote-teleoperation/workstation.ts"
    );
    const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
    const wait = async (check, msg) => {
      const deadline = performance.now() + 9000;
      while (!check()) {
        if (performance.now() > deadline)
          throw Error(msg + " " + JSON.stringify(trace));
        await sleep(10);
      }
    };
    const trace = {
      bridgeFrames: 0,
      motionSent: 0,
      videoFrames: 0,
      messages: [],
      states: [],
      clockReplies: 0,
      epochs: [],
      firstSinceAck: [],
    };
    const actualFetch = window.fetch.bind(window);
    // The Python bridge chooses a free loopback port to coexist with other test sessions.
    window.fetch = (url, options) =>
      actualFetch(
        String(url).replace(
          "http://127.0.0.1:47653/",
          "http://127.0.0.1:" + port + "/",
        ),
        options,
      );
    sessionStorage.setItem(ticketKey, ticket);
    const updates = new EventTarget();
    const life = new AbortController(),
      pc = new RTCPeerConnection({
        iceServers: [],
        bundlePolicy: "max-bundle",
      });
    const video = document.querySelector("video");
    let latest,
      controls,
      ready = false,
      enabled = false;
    const stream = readWorkstation(
      "isolated Chromium test",
      life.signal,
      (s) => {
        if (s.frame) trace.bridgeFrames++;
        latest = s;
        updates.dispatchEvent(new Event("sample"));
      },
    ).catch((e) => {
      if (!life.signal.aborted) trace.messages.push(e.message);
    });
    try {
      let epoch,
        acknowledgedAt,
        first = true;
      const seenGrants = new Set();
      const channel = pc.createDataChannel.bind(pc);
      pc.createDataChannel = (label, ...args) => {
        const dc = channel(label, ...args);
        if (label === "hc-operator.v1") {
          const transmit = dc.send.bind(dc);
          dc.send = (data) => {
            if (JSON.parse(data).type === "clock_reply") trace.clockReplies++;
            transmit(data);
          };
          dc.addEventListener("message", (event) => {
            const msg = JSON.parse(event.data);
            if (msg.type === "enabled") {
              epoch = msg.enable_id;
              seenGrants.add(epoch);
              acknowledgedAt = performance.now();
              first = true;
            }
          });
        }
        return dc;
      };
      const motion = pc.createDataChannel("vr-control.v1", {
        ordered: false,
        maxRetransmits: 0,
      });
      const send = motion.send.bind(motion);
      motion.send = (raw) => {
        if (first) {
          const msg = JSON.parse(raw);
          trace.epochs.push(!!epoch && msg.enable_id === epoch);
          trace.firstSinceAck.push(msg.time_ms - acknowledgedAt);
          first = false;
        }
        trace.motionSent++;
        send(raw);
      };
      pc.addTransceiver("video", { direction: "recvonly" });
      pc.ontrack = ({ track }) => {
        video.srcObject = new MediaStream([track]);
        void video.play();
      };
      const frame = () => {
        trace.videoFrames++;
        video.requestVideoFrameCallback(frame);
      };
      video.requestVideoFrameCallback(frame);
      let stalledUntil = 0;
      const normalInterval = window.setInterval.bind(window);
      window.setInterval = (fn, delay, ...args) =>
        normalInterval(
          delay === 16
            ? () => {
                if (performance.now() >= stalledUntil) fn(...args);
              }
            : fn,
          delay,
          ...args,
        );
      startDesktop(
        pc,
        motion,
        session,
        life.signal,
        {
          video,
          latest: () => latest,
          sampleUpdates: updates,
          pico: {
            path: "workstation",
            grant: "",
            relayOnly: false,
            report() {},
          },
          operator(a, r, e, text) {
            controls = a;
            ready = r;
            enabled = e;
            if (e) stalledUntil = performance.now() + 450;
            trace.states.push([r, e, text]);
          },
        },
        () => {},
        () => true,
      );
      window.setInterval = normalInterval;
      await pc.setLocalDescription(await pc.createOffer());
      await wait(() => pc.iceGatheringState === "complete", "ICE");
      await pc.setRemoteDescription({
        type: "answer",
        sdp: await window.answer(pc.localDescription.sdp),
      });
      await wait(() => ready, "operator ready");
      await wait(() => trace.clockReplies > 0, "clock proof");
      await sleep(50);
      controls.enable();
      await wait(
        () =>
          enabled || trace.states.some((s) => s[2].startsWith("机器人已停用")),
        "enable ACK",
      );
      await sleep(350);
      const accepted = await window.metrics();
      controls.disable();
      await sleep(100);
      const disabled = await window.metrics();
      controls.enable();
      await wait(() => enabled, "second enable ACK");
      await sleep(150);
      const resumed = await window.metrics();
      controls.disable();
      await wait(() => !enabled, "second disable ACK");
      return {
        trace,
        accepted,
        disabled,
        resumed,
        distinctGrants: seenGrants.size,
      };
    } finally {
      life.abort();
      pc.close();
      await stream;
    }
  }, settings);
  console.log(JSON.stringify(result));
  assert.ok(result.trace.bridgeFrames > 10);
  assert.ok(result.trace.motionSent > 4);
  assert.ok(result.accepted.accepted > 4);
  assert.equal(result.accepted.invalid, 0);
  assert.ok(result.trace.clockReplies > 0);
  assert.equal(result.distinctGrants, 2);
  assert.deepEqual(result.trace.epochs, [true, true]);
  assert.ok(result.trace.firstSinceAck.every((time) => time >= 0));
  assert.ok(result.resumed.accepted > result.disabled.accepted);
  assert.equal(result.resumed.expired, 0);
  assert.deepEqual(result.accepted.triggers, [0.25, 0.75]);
  assert.equal(result.disabled.enabled, false);
} finally {
  if (browser) await browser.close();
  const end =
    remote.exitCode === null ? once(remote, "exit") : Promise.resolve();
  remote.stdin.end('{"action":"close"}\n');
  await end;
  await server.close();
}
