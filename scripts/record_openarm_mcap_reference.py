"""Record source ROS messages using immutable upstream LeRobot, with hardware inputs replaced.

A virtual monotonic clock removes CPU load from the experiment. CycleTimer makes the
actual deadlines; this program only implements its clock/sleep and the MCAP stop window.
No platform reader, alignment policy, selected MCAP or training row is used.
"""
import argparse
import base64
import hashlib
import importlib
import io
import json
import sys
import threading
import traceback
from collections import Counter
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pyarrow.parquet as pq
from mcap.reader import make_reader
from mcap_ros2.decoder import DecoderFactory
from PIL import Image

COMMIT = "b07adcc5e3ce42c26a248236dbb3571f84c28c43"
BLOBS = {
    "lerobot.scripts.lerobot_record": "69ed900b2e8f5e481688b17a29e2501cbb4d1da4",
    "lerobot.utils.cycle_timer": "753bccf65357adf320d0ac6611ebe27270763f3a",
    "lerobot.robots.openarm_follower.openarm_follower": "b3b8e162930634c704e035a7e2503d0c2e36eee0",
    "lerobot.cameras.realsense.camera_realsense": "5b531b20330d9ce44c84e0cb72b06dbc9bf44643",
    "lerobot.datasets.lerobot_dataset": "d712f6339e0b7ecdf92f49f2a2978e14b5a2bcc8",
    "lerobot.datasets.dataset_writer": "e36ca9a22340ca8bba34c910a944840e3fdb0165",
    "lerobot.teleoperators.openarm_leader.openarm_leader": "22d3beb995ca8ac11b30e7433f0852d830fedf6c",
}
TOPICS = {
    "state": "/observation/joint_states",
    "action": "/action/joint_states",
    "left_hand": "/action/left_hand/joint_states",
    "right_hand": "/action/right_hand/joint_states",
    "rgb": "/observation/cameras/head/color/compressed",
    "depth": "/observation/cameras/head/depth/compressed",
}


def verified_modules():
    modules = {}
    for name, expected in BLOBS.items():
        module = importlib.import_module(name)
        source = Path(module.__file__).read_bytes()
        git_blob = b"blob " + str(len(source)).encode() + b"\0" + source
        if hashlib.sha1(git_blob).hexdigest() != expected:
            raise ValueError(f"Use git archive {COMMIT} for pristine module {name}")
        modules[name] = module
    return modules


def field(value, key, default=None):
    return value.get(key, default) if isinstance(value, dict) else getattr(value, key, default)


def pixels_digest(value):
    return hashlib.sha256(np.ascontiguousarray(value).tobytes()).hexdigest()


@dataclass
class Event:
    kind: str
    info: dict
    value: object


def decode_image(msg, kind):
    data = field(msg, "data_base64")
    raw = base64.b64decode(data, validate=True) if data is not None else bytes(field(msg, "data"))
    # ROS compressedDepth PNGs may carry a 12-byte transport header.
    if kind == "depth" and not raw.startswith(b"\x89PNG") and raw[12:16] == b"\x89PNG":
        raw = raw[12:]
    with Image.open(io.BytesIO(raw)) as image:
        if kind == "rgb":
            return np.asarray(image.convert("RGB")).copy()
        if image.mode not in ("I;16", "I;16L", "I;16B", "I"):
            raise ValueError(f"Expected uint16 depth image, got {image.mode}")
        arr = np.asarray(image)
        if arr.min() < 0 or arr.max() > 65535:
            raise ValueError("Depth outside uint16 range")
        return arr.astype(np.uint16, copy=True)[..., None]


def source_events(stream, topics):
    kinds = {topic: kind for kind, topic in topics.items()}
    reader = make_reader(stream)
    factory = DecoderFactory()
    decoders = {}
    indexes = Counter()
    for schema, channel, msg in reader.iter_messages(topics=list(kinds), log_time_order=True):
        kind = kinds[channel.topic]
        if channel.message_encoding == "json":
            payload = json.loads(msg.data)
        else:
            if channel.id not in decoders:
                decoder = factory.decoder_for(channel.message_encoding, schema)
                if decoder is None:
                    raise ValueError(f"Unsupported MCAP encoding on {channel.topic}")
                decoders[channel.id] = decoder
            payload = decoders[channel.id](msg.data)
        header = field(payload, "header", {})
        stamp = field(header, "stamp", {})
        source = int(field(stamp, "sec", 0)) * 10**9 + int(field(stamp, "nanosec", 0))
        info = dict(topic=channel.topic, topic_index=indexes[kind], sequence=msg.sequence,
                    arrival_ns=msg.log_time, publish_ns=msg.publish_time,
                    header_ns=source, frame_id=field(header, "frame_id", ""))
        indexes[kind] += 1
        if kind in ("rgb", "depth"):
            value = decode_image(payload, kind)
            info.update(pixel_sha256=pixels_digest(value), shape=list(value.shape), dtype=str(value.dtype))
        else:
            names = list(field(payload, "name"))
            positions = list(field(payload, "position"))
            # A named numeric slot, including NaN/Inf, is an actual bus result.
            # A missing or ambiguous slot cannot identify a motor input.
            name_counts = Counter(names)
            value = {name: pos for name, pos in zip(names, positions)
                     if name_counts[name] == 1}
            invalid = {str(i): str(pos) for i, pos in enumerate(positions) if not np.isfinite(pos)}
            listed = [pos if np.isfinite(pos) else None for pos in positions]
            info.update(names=names, values=listed)
            if invalid:
                info["nonfinite_positions"] = invalid
            if len(names) != len(positions):
                info["position_count"] = len(positions)
            if any(n > 1 for n in name_counts.values()):
                info["duplicate_names"] = [key for key, n in name_counts.items() if n > 1]
        yield Event(kind, info, value)


class Source:
    def __init__(self, stream, topics, model):
        self.iterator = iter(source_events(stream, topics))
        self.next = next(self.iterator, None)
        self.required = set(topics)
        self.latest = {}
        self.waiting = {}
        self.counts = Counter()
        self.model = model
        self.camera_ready = {}
        self.host_start = None
        self.cameras = {}
        self.pairs = 0
        self.last_arrival = None
        self.first_arrivals = {}

    def consume_time(self, at):
        while self.next is not None and self.next.info["arrival_ns"] <= at:
            event = self.next
            self.next = next(self.iterator, None)
            kind, stamp = event.kind, event.info["arrival_ns"]
            self.counts[kind] += 1
            self.first_arrivals.setdefault(kind, stamp)
            self.last_arrival = stamp
            if kind not in ("rgb", "depth"):
                self.latest[kind] = event
                continue
            if self.model == "paired":
                key = event.info["frame_id"], event.info["header_ns"]
                if not key[0] or key[1] <= 0:
                    raise ValueError("Paired baseline requires nonempty frame ID and positive source timestamp")
                pair = self.waiting.setdefault(key, {})
                if kind in pair:
                    raise ValueError(f"Ambiguous pair with duplicate {kind} for source {key}")
                pair[kind] = event
                if len(pair) != 2:
                    continue
                self.waiting.pop(key)
                self.pairs += 1
            else:
                pair = {kind: event}
            for modality, image in pair.items():
                self.latest[modality] = image
                self.camera_ready[modality] = stamp
                if self.cameras:
                    self.set_camera(modality)

    def set_camera(self, kind):
        device = self.cameras[kind]
        event = self.latest[kind]
        setattr(device, "latest_color_frame" if kind == "rgb" else "latest_depth_frame", event.value)
        device.latest_timestamp = (self.camera_ready[kind] - self.host_start) / 1e9

    def warmup(self):
        while self.next is not None:
            at = self.next.info["arrival_ns"]
            self.consume_time(at)
            if self.required <= self.latest.keys():
                state, action = self.latest["state"].value, self.latest["action"].value
                named_state = self.latest["state"].info["names"]
                if named_state and all(axis in state and axis in action for axis in named_state):
                    return at
        raise ValueError("End of source before all requested devices and same-named joint actions became readable")


def recording_origin(path):
    # CaptureWindow.open uses wall nanoseconds. The pre-roll window and monotonic
    # timestamps are not recorder invocation times.
    with path.open("rb") as stream:
        reader = make_reader(stream)
        markers = [item.metadata for item in reader.iter_metadata()
                   if item.name == "hc_teleop.capture_window"]
    values = set()
    for marker in markers:
        value = marker.get("admission_start_ns", "")
        if marker.get("schema_version") != "hc-capture-window/v1" or not value.isdecimal() or int(value) <= 0:
            break
        values.add(int(value))
    else:
        if len(values) == 1:
            return values.pop(), "hc_teleop.capture_window.admission_start_ns (external replay trigger)"
    raise ValueError("Supply --start-ns: no unambiguous hc-capture-window/v1 admission_start_ns in MCAP")


def hardware_layout(path, topics, latest):
    # Only schema may be recovered from later packets. The replay bus/camera
    # caches remain untouched; an unreadable device must fail on its first read.
    layout = {}
    def learn(kind, event):
        layout[kind] = list(event.info["names"]) if kind == "state" else tuple(event.value.shape)
    for kind in ("state", "rgb", "depth"):
        if kind in latest:
            learn(kind, latest[kind])
    missing = {kind: topics[kind] for kind in ("state", "rgb", "depth") if kind not in layout}
    if missing:
        with path.open("rb") as stream:
            for event in source_events(stream, missing):
                if event.kind not in layout:
                    learn(event.kind, event)
                if len(layout) == 3:
                    break
    return layout


class HostClock:
    def __init__(self, source, start):
        self.source = source
        self.start = start
        self.elapsed = 0.0
        self.events = {"exit_early": False}

    def perf_counter(self):
        return self.elapsed

    def now_ns(self):
        return self.start + round(self.elapsed * 10**9)

    def sleep(self, duration):
        self.elapsed += duration
        self.source.consume_time(self.now_ns())
        if self.source.next is None and self.now_ns() > self.source.last_arrival:
            self.events["exit_early"] = True


class UnrepresentableMotorInput(ValueError):
    """The recording has no unique value for a required virtual motor."""

class PacketBus:
    is_connected = True

    def __init__(self, source, kind, axes):
        self.source = source
        self.kind = kind
        self.motors = axes

    def sync_read_all_states(self):
        packet = self.source.latest.get(self.kind)
        if packet is None:
            raise UnrepresentableMotorInput(f"No {self.kind} packet has reached the replay bus")
        if not self.motors:
            raise UnrepresentableMotorInput(f"No named motor axes in {self.kind} input")
        values = packet.value
        missing = [axis for axis in self.motors if axis not in values]
        if missing:
            info = self.source.latest[self.kind].info
            raise UnrepresentableMotorInput(
                f"{info['topic']}[{info['topic_index']}] missing or ambiguous motor slots {missing}"
            )
        return {axis: {"position": values[axis]} for axis in self.motors}

    def _mit_control_batch(self, commands):
        # Recording runs the real send_action on a sink. No physical control.
        return None

    def disconnect(self, *args, **kwargs):
        self.is_connected = False


def real_camera(cls, rgb, depth):
    device = object.__new__(cls)
    device.serial_number = "mcap-camera"
    device.rs_pipeline = device.rs_profile = True
    device.frame_lock = threading.Lock()
    device.thread = SimpleNamespace(is_alive=lambda: True)
    device.use_rgb, device.use_depth = rgb, depth
    device.latest_timestamp = device.latest_color_frame = device.latest_depth_frame = None
    return device


def record(args):
    from lerobot.utils.feature_utils import hw_to_dataset_features
    modules = verified_modules()
    record_module, timer_module, arm_module, camera_module, ds_module, _, leader_module = modules.values()
    topics = {k: v for k, v in TOPICS.items() if not args.no_hands or k not in ("left_hand", "right_hand")}
    args.output.mkdir(parents=True, exist_ok=False)
    with args.raw.open("rb") as stream:
        source = Source(stream, topics, args.frameset)
        policy = getattr(args, "start_policy", "native")
        if policy == "native":
            if args.offset_ns:
                raise ValueError("--offset-ns applies only to the first-ready baseline")
            if args.start_ns is None:
                start, origin = recording_origin(args.raw)
            else:
                start, origin = args.start_ns, "explicit_invocation_ns"
            ready = None
        elif policy == "first-ready":
            ready = source.warmup()
            start = args.start_ns if args.start_ns is not None else ready + args.offset_ns
            if start < ready:
                raise ValueError(f"Requested start {start} precedes complete input at {ready}")
            origin = "manual_start" if args.start_ns is not None else "first_ready_plus_offset"
        else:
            raise ValueError(f"Unknown start policy {policy!r}")
        source.consume_time(start)
        if source.next is None and source.last_arrival is not None and start > source.last_arrival:
            raise ValueError("Requested start is after end of source")
        source.host_start = start
        layout = hardware_layout(args.raw, topics, source.latest)
        axes = layout.get("state", [])
        shared = args.frameset == "paired"
        rgb = real_camera(camera_module.RealSenseCamera, True, shared)
        depth = rgb if shared else real_camera(camera_module.RealSenseCamera, False, True)
        source.cameras = {"rgb": rgb, "depth": depth}
        for kind in source.cameras:
            if kind in source.latest:
                source.set_camera(kind)
        facade = rgb if shared else SimpleNamespace(is_connected=True, use_rgb=True, use_depth=True,
                                                     read_latest=rgb.read_latest, read_latest_depth=depth.read_latest_depth)
        follower = object.__new__(arm_module.OpenArmFollower)
        leader = object.__new__(leader_module.OpenArmLeader)
        follower.id, leader.id = "recording-robot", "recorded-commands"
        follower.config = leader.config = SimpleNamespace(use_velocity_and_torque=False, joint_limits={},
            max_relative_target=None, position_kp=1, position_kd=0, manual_control=False, disable_torque_on_disconnect=False)
        follower.bus = PacketBus(source, "state", axes)
        leader.bus = PacketBus(source, "action", axes)
        follower.cameras = {"head": facade}
        motor_features = {f"{axis}.pos": float for axis in axes}
        camera_shapes = {feature: layout[kind] for kind, feature in (("rgb", "head"), ("depth", "head_depth"))
                         if kind in layout}
        video = args.media != "image"
        features = {**hw_to_dataset_features(motor_features | camera_shapes, "observation", use_video=video),
                    **hw_to_dataset_features(motor_features, "action", use_video=video)}
        options = {}
        if args.media == "h264":
            from lerobot.configs.video import RGBEncoderConfig
            options = {"rgb_encoder": RGBEncoderConfig(vcodec="h264", g=30, crf=18, preset="veryfast",
                                                       extra_options={"bf": "0", "tune": "zerolatency"}),
                       "encoder_threads": 1}
        dataset = ds_module.LeRobotDataset.create("local/mcap_reference", args.fps, features,
                       root=args.output / "dataset", robot_type="openarm_packet_bus", use_videos=video, **options)
        clock = HostClock(source, start)
        trace_path = args.output / "rows.jsonl"
        counts = Counter()
        first = last = None
        nonfinite_counts = {"observation.state": Counter(), "action": Counter()}
        current_row = {}
        def store_vector(row, key, values):
            # JSON has no NaN or infinity. Retain their exact type out-of-band,
            # without altering the values passed to the official recorder.
            invalid = {str(i): str(v) for i, v in enumerate(values) if not np.isfinite(v)}
            row[key] = [v if np.isfinite(v) else None for v in values]
            if invalid:
                row.setdefault("nonfinite_vectors", {})[key] = invalid
                nonfinite_counts[key].update(axes[int(i)] for i in invalid)

        with trace_path.open("w") as trace, ExitStack() as st:
            # Override only the module clock references. All upstream control flow is unmodified.
            for module in (record_module, timer_module, arm_module, leader_module, camera_module):
                st.enter_context(patch.object(module, "time", clock))
            st.enter_context(patch.object(timer_module, "precise_sleep", clock.sleep))
            def audit_obs(obs):
                nonlocal first, last, current_row
                at = clock.now_ns()
                first = at if first is None else first
                last = at
                row = {"frame_index": counts["rows"], "tick_ns": at,
                       "channels": {k: e.info for k, e in source.latest.items()},
                       "ready_ns": dict(source.camera_ready), "pixel_sha256": {}}
                for key, feature in (("rgb", "head"), ("depth", "head_depth")):
                    event = source.latest[key]
                    observed = pixels_digest(obs[feature])
                    if observed != event.info["pixel_sha256"]:
                        raise AssertionError(f"Official camera returned wrong pixels at {at} on {key}")
                    row["pixel_sha256"][key] = observed
                    if at - event.info["header_ns"] > 50_000_000:
                        counts[key + "_source_over_50ms"] += 1
                store_vector(row, "observation.state", [obs[f"{axis}.pos"] for axis in axes])
                current_row = row
                return obs

            def audit_action(item):
                action, _ = item
                # Record exactly what OpenArmLeader.get_action returned.
                store_vector(current_row, "action", [action[f"{axis}.pos"] for axis in axes])
                trace.write(json.dumps(current_row, separators=(",", ":"), allow_nan=False) + "\n")
                counts["rows"] += 1
                return action
            try:
                record_module.record_loop(robot=follower, events=clock.events, fps=args.fps,
                    teleop_action_processor=audit_action, robot_action_processor=lambda item: item[0],
                    robot_observation_processor=audit_obs, dataset=dataset, teleop=leader,
                    control_time_s=float("inf"), single_task="MCAP source reference")
                dataset.save_episode()
                dataset.finalize()
            except Exception as exc:
                stack = traceback.extract_tb(exc.__traceback__)
                if policy == "native" and any(f.name in {"get_observation", "get_action"} for f in stack):
                    report = {"upstream": COMMIT, "status": "native_read_failed", "start_policy": policy,
                              "origin": origin, "start_ns": start, "first_attempt_ns": start, "fps": args.fps,
                              "failed_tick_ns": clock.now_ns(), "rows": counts["rows"],
                              "available_channels": sorted(source.latest), "first_arrivals": source.first_arrivals,
                              "failure": {"type": type(exc).__name__, "message": str(exc),
                                          "call_stack": [f"{Path(f.filename).name}:{f.lineno}:{f.name}" for f in stack]}}
                    (args.output / "report.json").write_text(json.dumps(report, indent=2))
                raise
            finally:
                rgb.rs_pipeline = depth.rs_pipeline = None
                leader.bus.is_connected = follower.bus.is_connected = False
        verify_disk(args.output, counts["rows"], args.fps, video=video)
        report = {"upstream": COMMIT, "blobs": BLOBS, "python": sys.version.split()[0],
                  "frameset_model": args.frameset, "schedule": "upstream CycleTimer / virtual monotonic host; zero injected work",
                  "window": "selected start through last relevant incoming packet, inclusive",
                  "status": "ok", "start_policy": policy, "origin": origin, "first_attempt_ns": start,
                  "axis_semantics": "named source numeric values, unchanged; replay buses, no physical CAN/calibration",
                  "axes": axes, "fps": args.fps, "first_arrivals": source.first_arrivals,
                  "first_ready_ns": ready, "start_ns": start, "first_tick_ns": first, "last_tick_ns": last,
                  "last_arrival_ns": source.last_arrival, "message_counts": source.counts,
                  "complete_pairs": source.pairs, "unpaired_end": len(source.waiting), **counts,
                  "media": args.media, "nonfinite_selected_axis_rows": nonfinite_counts,
                  "disk_verified": ("all Parquet frame indices, timestamps, state/action, and decoded video lengths"
                                    if video else "all Parquet frame indices, timestamps, state/action and lossless image hashes")}
        (args.output / "report.json").write_text(json.dumps(report, indent=2))
        print(json.dumps(report))


def verify_disk(output, count, fps, *, video=False):
    files = sorted((output / "dataset/data").rglob("*.parquet"))
    disk_rows = (row for path in files for batch in pq.ParquetFile(path).iter_batches(batch_size=4)
                 for row in batch.to_pylist())
    lines = (output / "rows.jsonl").open()
    with lines:
        for disk, line in zip(disk_rows, lines, strict=True):
            ref = json.loads(line)
            index = ref["frame_index"]
            assert disk["frame_index"] == index
            assert abs(disk["timestamp"] - index/fps) < 1e-5
            for col in ("observation.state", "action"):
                expected = list(ref[col])
                for slot, special in ref.get("nonfinite_vectors", {}).get(col, {}).items():
                    expected[int(slot)] = float(special)
                np.testing.assert_array_equal(np.atleast_1d(disk[col]), np.asarray(expected, dtype=np.float32))
            if video:
                continue
            for key, feature in (("rgb", "head"), ("depth", "head_depth")):
                packed = disk["observation.images." + feature]
                with Image.open(io.BytesIO(packed["bytes"])) as image:
                    arr = np.asarray(image)
                    if key == "depth":
                        arr = arr.astype(np.uint16)
                    assert pixels_digest(arr) == ref["pixel_sha256"][key], (index, key)
    info = json.loads((output / "dataset/meta/info.json").read_text())
    assert info["total_frames"] == count and info["total_episodes"] == 1
    if video:
        import av
        for key in ("observation.images.head", "observation.images.head_depth"):
            assert info["features"][key]["dtype"] == "video"
            decoded_count = 0
            for path in sorted((output / "dataset/videos" / key).rglob("*.mp4")):
                with av.open(str(path)) as container:
                    decoded_count += sum(1 for _ in container.decode(video=0))
            assert decoded_count == count, (key, decoded_count, count)



if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("raw", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--fps", type=int, required=True)
    parser.add_argument("--frameset", choices=["paired", "independent"], required=True,
                        help="Pair by exact nonempty frame_id/header or simulate individual ROS stream caches")
    parser.add_argument("--media", choices=["image", "default-video", "h264"], default="image",
                        help="Lossless reference images, upstream default encoders, or a matched H.264 profile")
    parser.add_argument("--start-policy", choices=["native", "first-ready"], default="native",
                        help="Enter the upstream loop immediately at the supplied invocation time or embedded capture "
                             "trigger. first-ready reproduces the previous readiness-based offline baseline.")
    start_group = parser.add_mutually_exclusive_group()
    start_group.add_argument("--start-ns", type=int, help="Absolute replay invocation time on the MCAP log clock")
    start_group.add_argument("--offset-ns", type=int, default=0)
    parser.add_argument("--no-hands", action="store_true", help="Omit auxiliary hand streams from the trace and the first-ready baseline warmup")
    args = parser.parse_args()
    if args.fps <= 0:
        parser.error("fps must be positive")
    record(args)

