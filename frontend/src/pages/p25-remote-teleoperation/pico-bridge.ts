import { videoRequest } from "./workstation";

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
  afterPoll?: () => void,
) {
  let binding = "",
    polling = false;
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
      const { offers } = await videoRequest<{ offers: Offer[] }>(
        "poll",
        grant,
        auth(),
        timeout(4000),
      );
      life.throwIfAborted();
      offers.forEach(onOffer);
      afterPoll?.();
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
