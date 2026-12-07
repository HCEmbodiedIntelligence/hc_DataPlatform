"""Read-only historical MCAP devices for the native lerobot-record CLI."""
import hashlib
import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

from mcap.reader import make_reader
from lerobot.cameras.realsense.camera_realsense import RealSenseCamera
from lerobot.robots.config import RobotConfig
from lerobot.robots.openarm_follower.openarm_follower import OpenArmFollower
from lerobot.teleoperators.config import TeleoperatorConfig
from lerobot.teleoperators.openarm_leader.openarm_leader import OpenArmLeader
from record_openarm_mcap_reference import COMMIT, TOPICS, source_events, verified_modules


def write_lines(path, values):
    with path.open("x") as stream:
        for item in values:
            print(json.dumps(item, separators=(",", ":"), allow_nan=False), file=stream)


class Replay:
    def __init__(self, raw, output, playback_rate=1, recording_fps=30):
        if type(playback_rate) is not int or playback_rate not in (1, 2):
            raise ValueError("MCAP playback_rate must be 1 or 2")
        if type(recording_fps) is not int or recording_fps not in (30, 60):
            raise ValueError("Native recording_fps must be 30 or 60")
        self.playback_rate = playback_rate
        self.recording_fps = recording_fps
        verified_modules()
        self.output = Path(output)
        with Path(raw).open("rb") as stream:
            self.sha = hashlib.file_digest(stream, "sha256").hexdigest()
            stream.seek(0)
            stats = make_reader(stream).get_summary().statistics
            self.begin, self.end = stats.message_start_time, stats.message_end_time
            stream.seek(0)
            self.events = list(source_events(stream, TOPICS))
        self.axes = list(next(e.value for e in self.events if e.kind == "state"))
        self.height, self.width = next(e.value.shape[:2] for e in self.events if e.kind == "rgb")
        self.lock = threading.RLock()
        self.stopped = threading.Event()
        self.latest = {}
        self.pending = {}
        self.rows = []
        self.deliveries = []
        self.reads = {}
        self.current = {}
        self.ready = {}
        self.pair_ready = None
        self.error = None
        self.thread = threading.Thread(target=self.feed, daemon=True)
        self.camera = object.__new__(ReplayCamera)
        self.camera.replay = self
        self.camera.serial_number = "historical-rgbd"
        self.camera.rs_pipeline = self.camera.rs_profile = True
        self.camera.thread = self.thread
        self.camera.frame_lock = self.lock
        self.camera.new_frame_event = threading.Event()
        self.camera.use_rgb = self.camera.use_depth = True
        self.camera.warmup_s = 1
        self.camera.latest_color_frame = self.camera.latest_depth_frame = self.camera.latest_timestamp = None

    def now(self):
        return self.begin + (time.perf_counter_ns() - self.host_begin) * self.playback_rate

    def at(self, timestamp):
        return self.stopped.wait(max(0, timestamp - self.now()) / (1e9 * self.playback_rate))

    def feed(self):
        self.host_begin = time.perf_counter_ns()
        try:
            for event in self.events:
                if self.at(event.info["arrival_ns"]):
                    return
                with self.lock:
                    arrival = self.now()
                    info = event.info
                    self.deliveries.append(dict(kind=event.kind, mapped_ns=arrival,
                        **{k: info[k] for k in ("topic", "topic_index", "arrival_ns", "sequence")}))
                    if event.kind not in ("rgb", "depth"):
                        self.latest[event.kind] = event
                        continue
                    key = info["frame_id"], info["header_ns"]
                    if not key[0] or key[1] <= 0:
                        raise ValueError(f"Missing identity for RGB-D frameset {key}")
                    pair = self.pending.setdefault(key, {})
                    if event.kind in pair:
                        raise ValueError(f"Duplicate {event.kind} for frameset {key}")
                    pair[event.kind] = event
                    if len(pair) == 2:
                        self.latest.update(self.pending.pop(key))
                        self.pair_ready = info["arrival_ns"]
                        self.camera.latest_color_frame = pair["rgb"].value
                        self.camera.latest_depth_frame = pair["depth"].value
                        self.camera.latest_timestamp = time.perf_counter()
                        self.camera.new_frame_event.set()
            self.at(self.end)
        except Exception as error:
            self.error = repr(error)
        finally:
            self.host_eof = time.perf_counter_ns()
            (self.output / "eof").touch()
        self.stopped.wait()

    def select(self, kind):
        self.reads[kind] = self.now()
        event = self.current[kind] = self.latest[kind]
        return event

    def save_row(self):
        roles = {kind: event.info for kind, event in self.current.items()}
        for side in ("left_hand", "right_hand"):
            if side in self.latest:
                roles[side] = self.latest[side].info
        self.rows.append({"frame_index": len(self.rows), "tick_ns": self.reads["state"], "read_ns": dict(self.reads),
                          "channels": roles, "ready_ns": dict(self.ready),
                          "pixel_sha256": {k: roles[k]["pixel_sha256"] for k in ("rgb", "depth")},
                          "observation.state": [self.current["state"].value[k] for k in self.axes],
                          "action": [self.current["action"].value[k] for k in self.axes]})

    def close(self):
        self.stopped.set()
        self.thread.join()
        self.camera.rs_pipeline = self.camera.rs_profile = None
        # Integer playback rates make the original perf_counter_ns samples exactly
        # recoverable; attach them off the recording path after the feed stops.
        def host_time(mapped_ns):
            return self.host_begin + (mapped_ns - self.begin) // self.playback_rate

        for row in self.rows:
            row["read_host_monotonic_ns"] = {role: host_time(t) for role, t in row["read_ns"].items()}
        for item in self.deliveries:
            item["host_monotonic_ns"] = host_time(item["mapped_ns"])
        write_lines(self.output / "rows.jsonl", self.rows)
        write_lines(self.output / "deliveries.jsonl", self.deliveries)
        schema = ("native-mcap-cli/v1" if (self.playback_rate, self.recording_fps) == (1, 30)
                  else "native-mcap-cli-rate-experiment/v1")
        report = dict(schema=schema, raw_sha256=self.sha, fps=self.recording_fps, frameset="paired",
                      playback_rate=self.playback_rate, playback_host_monotonic_eof_ns=self.host_eof,
                      axes=self.axes, upstream=COMMIT, raw_start_ns=self.begin, raw_end_ns=self.end,
                      playback_host_monotonic_origin_ns=self.host_begin, rows=len(self.rows),
                      pending_framesets=len(self.pending), delivery_count=len(self.deliveries),
                      input_error=self.error, stop_control="native TTY next-episode key on MCAP EOF")
        (self.output / "run.json").write_text(json.dumps(report, indent=2))
        if self.error:
            raise RuntimeError(self.error)


class ReplayCamera(RealSenseCamera):
    def _read_latest(self, max_age_ms, read_depth=False):
        with self.frame_lock:
            result = super()._read_latest(max_age_ms, read_depth)
            kind = "depth" if read_depth else "rgb"
            event = self.replay.select(kind)
            if result is not event.value:
                raise RuntimeError("Observed cache receipt differs from camera output")
            self.replay.ready[kind] = self.replay.pair_ready
            return result


class ReplayBus:
    def __init__(self, replay, kind):
        self.replay = replay
        self.kind = kind
        self.motors = replay.axes
        self.is_connected = False

    def sync_read_all_states(self):
        with self.replay.lock:
            event = self.replay.select(self.kind)
            values = {axis: {"position": event.value[axis]} for axis in self.motors}
            if self.kind == "action":
                self.replay.save_row()
            return values

    def _mit_control_batch(self, commands):
        pass


@RobotConfig.register_subclass("mcap_input")
@dataclass
class McapInputConfig(RobotConfig):
    raw: str = ""
    evidence: str = ""
    playback_rate: int = 1
    recording_fps: int = 30


@TeleoperatorConfig.register_subclass("mcap_command")
@dataclass
class McapCommandConfig(TeleoperatorConfig):
    pass


class McapInput(OpenArmFollower):
    name = "mcap_input"
    config_class = McapInputConfig

    def __init__(self, config):
        global _replay
        _replay = Replay(config.raw, config.evidence, config.playback_rate, config.recording_fps)
        self.id, self.robot_type = config.id, self.name
        self.bus = ReplayBus(_replay, "state")
        self.cameras = {"head": _replay.camera}
        cam_cfg = SimpleNamespace(use_rgb=True, use_depth=True, height=_replay.height, width=_replay.width)
        self.config = SimpleNamespace(cameras={"head": cam_cfg}, use_velocity_and_torque=False,
                                      joint_limits={}, max_relative_target=None, position_kp=1, position_kd=0)

    def connect(self, calibrate=True):
        self.bus.is_connected = True
        self.bus.replay.thread.start()
        self.cameras["head"]._run_warmup()

    def disconnect(self):
        self.bus.is_connected = False
        self.bus.replay.close()


class McapCommand(OpenArmLeader):
    name = "mcap_command"
    config_class = McapCommandConfig

    def __init__(self, config):
        self.id = config.id
        self.config = SimpleNamespace(use_velocity_and_torque=False)
        self.bus = ReplayBus(_replay, "action")

    def connect(self, calibrate=True):
        self.bus.is_connected = True

    def disconnect(self):
        self.bus.is_connected = False
