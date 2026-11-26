"""Portable input adapters for the HC reference sampling loop."""

import io
import json
import struct
from time import monotonic

import numpy as np
from mcap.reader import make_reader
from PIL import Image


class Progress:
    path = None

    def __init__(self, checkpoint=lambda: None):
        self.checkpoint = checkpoint
        self.last_check = 0.0

    def update(self, *args, **kwargs):
        now = monotonic()
        if now - self.last_check >= 0.5 or kwargs.get("force"):
            self.checkpoint()
            self.last_check = now


def read_recording_metadata(path):
    with path.open("rb") as stream:
        for record in make_reader(stream, validate_crcs=True).iter_metadata():
            if record.name == "hc_teleop.session":
                return record.metadata
    return {}


def lerobot_snapshot(metadata):
    paired = json.loads(metadata.get("capture_snapshots") or "{}")
    if paired.get("LEROBOT_V3"):
        return paired["LEROBOT_V3"]
    primary = json.loads(metadata.get("capture_snapshot") or "null")
    return primary if primary and primary["source_format"] == "LEROBOT_V3" else None


def read_event(raw, encoding, schema):
    if encoding == "json":
        return json.loads(raw)
    if (
        encoding != "cdr"
        or schema != "std_msgs/msg/String"
        or raw[:2] not in (b"\x00\x00", b"\x00\x01")
    ):
        raise ValueError("Invalid HC recording event")
    length = struct.unpack_from("<I" if raw[1] else ">I", raw, 4)[0]
    if not length or len(raw) < 8 + length or raw[7 + length] != 0:
        raise ValueError("Invalid CDR string length")
    return json.loads(raw[8 : 7 + length])


def decode_rgb(message, compressed):
    if compressed:
        if "depth" in message.format.lower():
            raise ValueError("Depth images are not RGB observations")
        with Image.open(io.BytesIO(bytes(message.data))) as image:
            return np.asarray(image.convert("RGB"))
    mode = {"rgb8": "RGB", "bgr8": "BGR", "rgba8": "RGBA", "bgra8": "BGRA", "mono8": "L"}.get(
        message.encoding.lower()
    )
    if mode is None:
        raise ValueError(f"Unsupported RGB encoding: {message.encoding}")
    rows = np.frombuffer(bytes(message.data), np.uint8).reshape(message.height, message.step)
    pixels = rows[:, : message.width * len(mode)].reshape(message.height, message.width, len(mode))
    if mode == "L":
        return np.repeat(pixels, 3, axis=2)
    rgb = pixels[:, :, :3]
    return rgb[:, :, ::-1] if mode.startswith("BGR") else rgb


def save_rgb(path, pixels):
    Image.fromarray(pixels).save(path, compress_level=1)
    return True
