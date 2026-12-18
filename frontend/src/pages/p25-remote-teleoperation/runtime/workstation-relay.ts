const policy = "a=x-hc-turn:relay-tcp-v1";

// The authenticated session API carries the policy outside the browser's local
// description. Both endpoints must accept the same, non-trickle BUNDLE.
export function workstationSdp(sdp: string, type: "offer" | "answer") {
  const [header, ...media] = sdp.trimEnd().split(/(?=^m=)/m);
  const attributes = header!.trimEnd().split(/\r?\n/);
  const policies = attributes.filter((line) => /^a=x-hc-turn:/i.test(line));
  if (
    type === "answer"
      ? policies.length !== 1 || policies[0] !== policy
      : policies.length !== 0
  )
    throw new Error("机器人与工位必须支持同一 TURN/TCP 策略");
  const bundles = attributes.filter((line) =>
    /^a=group:BUNDLE(?:\s|$)/i.test(line),
  );
  const mids = bundles[0]?.trim().split(/\s+/).slice(1) ?? [];
  if (
    bundles.length !== 1 ||
    mids.length !== 4 ||
    new Set(mids).size !== 4 ||
    media.length !== 4
  )
    throw new Error("工位需要三路视频和手柄共用一个 BUNDLE");

  const sections = new Map<string, string>();
  let tagRelay = false;
  for (const section of media) {
    const lines = section.trimEnd().split(/\r?\n/);
    const [kind, port] = lines[0]!.slice(2).split(/\s+/);
    const ids = lines.filter((line) => line.startsWith("a=mid:"));
    const mid = ids[0]?.slice(6);
    if (
      !kind ||
      !mid ||
      ids.length !== 1 ||
      !mids.includes(mid) ||
      sections.has(mid) ||
      (port === "0" &&
        !(
          type === "offer" &&
          mid !== mids[0] &&
          lines.includes("a=bundle-only")
        )) ||
      lines.some((line) => /^a=x-hc-turn:/i.test(line))
    )
      throw new Error("工位 BUNDLE 的媒体段无效");
    sections.set(mid, kind);
    for (const line of lines.filter((l) => /^a=candidate:/i.test(l))) {
      if (
        !/^a=candidate:\S+\s+1\s+(udp|tcp)\s+\d+\s+\S+\s+\d+\s+typ\s+relay(?:\s|$)/i.test(
          line,
        )
      )
        throw new Error("工位只接受 TURN 中继候选");
      if (mid === mids[0]) tagRelay = true;
    }
  }
  const kinds = [...sections.values()];
  if (
    kinds.filter((k) => k === "video").length !== 3 ||
    !kinds.includes("application")
  )
    throw new Error("工位需要三路视频和手柄共用一个 BUNDLE");
  if (!tagRelay) throw new Error("工位 BUNDLE 缺少 TURN 中继候选");
  if (attributes.some((a) => /^a=candidate:/i.test(a)))
    throw new Error("无效的会话级 ICE 候选");
  return type === "answer"
    ? sdp
    : [header!.trimEnd(), policy, media.join("").trimEnd(), ""].join("\r\n");
}

export function watchWorkstationRelay(
  pc: RTCPeerConnection,
  signal: AbortSignal,
  ready: () => void,
  fail: (reason: string) => void,
) {
  const transport = pc.sctp?.transport;
  const tracks = pc.getTransceivers();
  if (
    !transport ||
    tracks.length !== 3 ||
    tracks.some((t) => t.receiver.transport !== transport)
  )
    return fail("三路视频与手柄未共用同一平台传输");
  const ice = transport.iceTransport;
  let confirmed = false;
  const inspect = () => {
    if (signal.aborted) return;
    const pair = ice.getSelectedCandidatePair();
    if (!pair && !confirmed) return;
    if (pair?.local?.type !== "relay" || pair.remote?.type !== "relay")
      return fail("平台连接未选中双端 TURN 中继");
    if (!confirmed) {
      confirmed = true;
      ready();
    }
  };
  ice.addEventListener("selectedcandidatepairchange", inspect, { signal });
  ice.addEventListener("statechange", inspect, { signal });
  inspect();
}
