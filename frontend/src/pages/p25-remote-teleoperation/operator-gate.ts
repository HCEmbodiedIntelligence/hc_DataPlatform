import type { DesktopInput } from "./desktop-session";

const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const stopReasons: Record<string, string> = {
  "input clock proof unavailable": "还未获得输入时钟回执，请稍后重新使能",
  "input clock proof expired": "输入时钟回执已过期",
  "input clock ahead of receiver": "输入时钟超出机器人校验范围",
  "inconsistent input clock": "输入时钟校验不一致",
  "first input watchdog": "使能后未在时限内收到首个有效输入",
  "input stream watchdog": "输入流超过停用时限",
  "operator disabled": "操作端已停用",
  "watchdog or local control interlock": "输入看门狗超时或机器人本地互锁断开",
  "input watchdog": "输入看门狗超时",
  "input latency exceeds budget": "输入时延超过预算",
  "device not ready": "设备互锁尚未就绪",
  "reconnect after an enable with no input": "上次使能后未收到输入，请重新连接",
  "local control interlock": "机器人本地互锁断开",
  "fresh release required before press": "请先松开右手 A、B 键后重新按下",
  "button sample expired or predates connection":
    "手柄输入已过期，请松开后重试",
};

export function createOperatorGate(
  pc: RTCPeerConnection,
  session: string,
  profile: string,
  life: AbortSignal,
  inputs: () => { valid: boolean; released: boolean },
  report: DesktopInput["operator"],
  onEnabled?: (enableId: string | undefined, acknowledgedAt: number) => void,
  pairedPicoButtons = false,
) {
  const events = pc.createDataChannel("hc-operator.v1");
  let buttonProtocol = false,
    lastButtonRequest: { id: string; button: "A" | "B" } | undefined,
    buttonSequence = 0,
    buttonEpoch = 0,
    lastClockReply = -Infinity,
    buttonBaselineAfter = Infinity,
    boundedTiming = false,
    compatible = false,
    enabled = false,
    pending = "",
    deadline = 0;
  const releaseRequests = new Map<"A" | "B", string>();
  let message = "仅预览：等待机器人确认控制协议",
    previous = "";
  const send = (type: string, id: string, extra?: object) => {
    if (events.readyState === "open")
      events.send(
        JSON.stringify({
          version: 1,
          session_id: session,
          type,
          request_id: id,
          input_profile: profile,
          ...extra,
        }),
      );
  };
  const ready = () =>
    !life.aborted &&
    compatible &&
    events.readyState === "open" &&
    inputs().valid;
  const disable = () => {
    enabled = false;
    pending = "";
    send("disable", crypto.randomUUID());
    message = "输入已停用";
  };
  const controls = {
    enable() {
      if (!ready() || enabled || pending) return;
      if (!inputs().released) {
        message = "请松开左右握把后再使能";
        return;
      }
      pending = crypto.randomUUID();
      deadline = performance.now() + 3000;
      message = "等待机器人使能回执";
      send("enable", pending);
    },
    disable,
  };
  const pause = () => {
    if (pending || enabled) disable();
  };
  const tick = () => {
    if (!ready() || (pending && performance.now() >= deadline)) pause();
    const canEnable = ready() && !pending;
    const next = JSON.stringify([canEnable, enabled, message]);
    if (previous !== next && !life.aborted) {
      previous = next;
      report(controls, canEnable, enabled, message);
    }
    return enabled && ready();
  };
  events.onopen = () =>
    send(
      "hello",
      crypto.randomUUID(),
      onEnabled
        ? {
            input_timing: "bounded-v1",
            ...(pairedPicoButtons &&
              profile === "hc-pico-v2" && { safety_buttons: "edge-v1" }),
          }
        : undefined,
    );
  events.onmessage = ({ data }) => {
    if (life.aborted || typeof data !== "string" || data.length > 4096) return;
    let r;
    try {
      r = JSON.parse(data);
    } catch {
      return;
    }
    if (!r || r.version !== 1 || r.session_id !== session) return;
    if (r.type === "ready" && r.input_profile === profile) {
      if (!compatible) message = "已就绪，确认设备和画面后可使能";
      boundedTiming = !!onEnabled && r.input_timing === "bounded-v1";
      buttonProtocol =
        pairedPicoButtons &&
        profile === "hc-pico-v2" &&
        boundedTiming &&
        r.safety_buttons === "edge-v1";
      compatible = true;
    } else if (r.type === "safety_button_ack") {
      if (
        !buttonProtocol ||
        r.input_profile !== profile ||
        typeof r.accepted !== "boolean"
      )
        return;
      for (const [button, id] of releaseRequests) {
        if (id !== r.request_id) continue;
        releaseRequests.delete(button);
        if (!r.accepted) {
          // A rejected release cannot arm its next press. After the next clock
          // challenge use a genuinely released fresh sample to establish it again.
          buttonEpoch++;
          lastClockReply = -Infinity;
          buttonBaselineAfter = Infinity;
        }
        return;
      }
      if (!lastButtonRequest || r.request_id !== lastButtonRequest.id) return;
      const button = lastButtonRequest.button;
      lastButtonRequest = undefined;
      if (r.accepted) {
        message =
          button === "A"
            ? "软件暂停已解除，可点击「使能遥操作」"
            : "机器人已进入软件暂停";
      } else {
        message =
          button === "A"
            ? "软件暂停未解除，请检查现场条件"
            : "机器人未确认软件暂停";
        if (typeof r.reason === "string" && r.reason.trim()) {
          const reason = r.reason.trim().slice(0, 160);
          message += " · " + (stopReasons[reason.toLowerCase()] ?? reason);
        }
      }
    } else if (r.type === "clock_probe") {
      if (
        boundedTiming &&
        r.input_profile === profile &&
        typeof r.request_id === "string" &&
        uuid.test(r.request_id)
      ) {
        const now = performance.now();
        if (now - lastClockReply >= 5000) buttonBaselineAfter = now;
        lastClockReply = now;
        send("clock_reply", r.request_id, { time_ms: now });
      }
      return;
    } else if (r.type === "disabled") {
      buttonEpoch++;
      pending = "";
      enabled = false;
      const reason =
        typeof r.reason === "string" ? r.reason.trim().slice(0, 160) : "";
      message = reason
        ? "机器人已停用 · " + (stopReasons[reason.toLowerCase()] ?? reason)
        : "机器人已停用";
    } else if (r.type === "enabled" && pending && r.request_id === pending) {
      const acknowledgedAt = performance.now();
      if (
        boundedTiming &&
        (typeof r.enable_id !== "string" || !uuid.test(r.enable_id))
      ) {
        disable();
        message = "机器人使能回执缺少有效的使能标识";
      } else if (ready() && inputs().released && acknowledgedAt < deadline) {
        pending = "";
        enabled = true;
        message = "机器人已使能";
        // The receiver's watchdog is already running when its ACK arrives.
        onEnabled?.(boundedTiming ? r.enable_id : undefined, acknowledgedAt);
      } else disable();
    }
    tick();
  };
  events.onclose = () => {
    pending = "";
    enabled = false;
    compatible = buttonProtocol = false;
    lastButtonRequest = undefined;
    message = "控制回执通道关闭";
    tick();
  };
  life.addEventListener(
    "abort",
    () => {
      enabled = false;
      pending = "";
      events.close();
      report(null, false, false, "");
    },
    { once: true },
  );
  return {
    tick,
    pause,
    controls,
    usesButtonProtocol: () => buttonProtocol,
    buttonEpoch: () => buttonEpoch,
    buttonsReady: (captureTime?: number) =>
      buttonProtocol &&
      ready() &&
      events.bufferedAmount === 0 &&
      performance.now() - lastClockReply < 5000 &&
      (captureTime === undefined || captureTime > buttonBaselineAfter),
    sendButton(
      button: "A" | "B",
      edge: "up" | "down",
      sourceSeq: number,
      timeMs: number,
    ) {
      if (!buttonProtocol || !ready()) return;
      const id = crypto.randomUUID();
      if (edge === "down") {
        lastButtonRequest = { id, button };
        if (button === "B") {
          pending = "";
          enabled = false;
          message = "已停止转发运动输入，等待机器人确认软件暂停";
        }
      } else releaseRequests.set(button, id);
      send("safety_button", id, {
        button,
        edge,
        seq: ++buttonSequence,
        source_seq: sourceSeq,
        time_ms: timeMs,
      });
    },
  };
}
