type Button = "A" | "B";
type Edge = "up" | "down";

export interface PicoButtonSample {
  peer: string;
  seq: number;
  timeMs: number;
  held: number;
  gripsReleased: boolean;
}

export function picoButtonEdges(
  send: (button: Button, edge: Edge, sample: PicoButtonSample) => void,
) {
  let previous: PicoButtonSample | undefined;
  return (sample: PicoButtonSample | null) => {
    if (
      !sample ||
      !sample.peer ||
      !Number.isInteger(sample.held) ||
      sample.held < 0 ||
      sample.held > 0x7ff ||
      !Number.isInteger(sample.seq) ||
      sample.seq < 0 ||
      sample.seq > 0xffffffff ||
      !Number.isFinite(sample.timeMs)
    ) {
      previous = undefined;
      return;
    }
    if (
      previous &&
      (previous.peer !== sample.peer || sample.timeMs - previous.timeMs >= 350)
    )
      previous = undefined;
    if (previous) {
      const distance = (sample.seq - previous.seq) >>> 0;
      if (
        distance === 0 ||
        distance >= 0x80000000 ||
        sample.timeMs < previous.timeMs
      )
        return;
    }
    const before = previous?.held;
    previous = sample;
    for (const [button, mask] of [
      ["B", 2],
      ["A", 1],
    ] as const) {
      const down = !!(sample.held & mask);
      if (before === undefined) {
        if (!down) send(button, "up", sample);
      } else if (!!(before & mask) !== down) {
        if (
          button === "A" &&
          down &&
          (!sample.gripsReleased || (before | sample.held) & 2)
        )
          continue;
        send(button, down ? "down" : "up", sample);
      }
    }
  };
}
