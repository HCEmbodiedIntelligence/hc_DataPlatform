"""Loopback device and workstation bridge for the Chromium input regression."""

import asyncio
import json
import sys
import threading
import time
from struct import Struct
from uuid import uuid4

from middleware.core.protocol import PACKET_FORMAT, decode_pose_packet
from middleware.platform_device.__main__ import TestPattern
from middleware.platform_device.peer import Peer
from middleware.platform_device.sink import Observe
from windows_client.bridge import BrowserBridge, Receiver


class CountInput(Observe):
    def __init__(self):
        self.triggers = None

    def send(self, raw):
        sample = decode_pose_packet(raw)
        self.triggers = [sample.left_input.trigger, sample.right_input.trigger]


def emit(obj):
    print(json.dumps(obj), flush=True)


async def feed(receiver):
    pose = [0.0, 0.2, 0.0, 0.0, 0.0, 0.0, 1.0]
    left = [0, 0, 0, 0.25, 0, 0, 0, 0, 0]
    right = [8, 0, 0, 0.75, 0, 0, 0, 0, 0]
    packet = Struct(PACKET_FORMAT)
    seq = 0
    while True:
        seq += 1
        raw = packet.pack(
            b"PICO", 2, seq, time.monotonic(), 7, *pose, *pose, *pose, *left, *right
        )
        receiver.accept(raw, "127.0.0.1")
        await asyncio.sleep(1 / 72)


async def run():
    receiver = Receiver()
    bridge = BrowserBridge(receiver, sys.argv[1], 0)
    thread = threading.Thread(target=bridge.serve_forever, daemon=True)
    thread.start()
    sink = CountInput()
    session = str(uuid4())
    peer = Peer(session, [], TestPattern, sink, {"max_lag_ms": 100, "watchdog_ms": 180})
    emit({"ticket": bridge.issue(), "port": bridge.server_port, "session": session})
    source = asyncio.create_task(feed(receiver))
    try:
        while line := await asyncio.to_thread(sys.stdin.readline):
            request = json.loads(line)
            if request["action"] == "answer":
                emit(await peer.answer(request["sdp"]))
            elif request["action"] == "metrics":
                metrics = peer.metrics()
                emit({
                    **{k: metrics[k] for k in ("accepted", "invalid", "expired", "reordered", "enabled")},
                    "triggers": sink.triggers,
                })
            else:
                break
    finally:
        source.cancel()
        await asyncio.gather(source, return_exceptions=True)
        await peer.close()
        await asyncio.to_thread(bridge.stop)


if __name__ == "__main__":
    asyncio.run(run())
