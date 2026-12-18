import { videoRequest } from "../runtime/workstation";

export const cameras = ["head", "d405_left", "d405_right"] as const;
export type Camera = (typeof cameras)[number];
export type Offer = {
  id: string;
  camera_id: Camera;
  offer: RTCSessionDescriptionInit;
};

export function openPicoBridge(
  session: string,
  grant: string,
  life: AbortSignal,
  onOffer: (offer: Offer) => void,
  fail: (message: string) => void,
  callbacks?: { afterPoll?(): void; headsetChanged(): void },
) {
  let binding = "",
    polling = false;
  let generation: number | undefined;
  let polled = false;
  const auth = () => ({ session_id: session, binding });
  const timeout = (ms: number) =>
    AbortSignal.any([life, AbortSignal.timeout(ms)]);
  const poll = async () => {
    if (polling || life.aborted) return;
    polling = true;
    try {
      if (!binding) {
        const response = await videoRequest<{ binding: string }>(
          "start",
          grant,
          { session_id: session, cameras },
          timeout(4000),
        );
        binding = response.binding;
      }
      const { offers, headset_generation: next } = await videoRequest<{
        offers: Offer[];
        headset_generation?: number;
      }>("poll", grant, auth(), timeout(4000));
      life.throwIfAborted();
      if (next !== undefined && (!Number.isSafeInteger(next) || next < 0))
        throw new Error("无效的头显连接代次");
      if (generation !== undefined && (next === undefined || next < generation))
        throw new Error("头显连接代次已失效");
      if (polled && next !== generation) callbacks?.headsetChanged();
      generation = next;
      polled = true;
      offers.forEach(onOffer);
      callbacks?.afterPoll?.();
    } catch (error) {
      if (!life.aborted)
        fail(error instanceof Error ? error.message : "PICO 工位已断开");
    } finally {
      polling = false;
    }
  };
  const timer = window.setInterval(poll, 300);
  life.addEventListener(
    "abort",
    () => {
      clearInterval(timer);
      if (binding)
        void videoRequest(
          "stop",
          grant,
          auth(),
          AbortSignal.timeout(1500),
        ).catch(() => {});
    },
    { once: true },
  );
  void poll();
  return (id: string, answer?: RTCSessionDescriptionInit) =>
    videoRequest(
      "answer",
      grant,
      { ...auth(), id, ...(answer ? { answer } : { error: true }) },
      timeout(2000),
    );
}
