"""Read a frozen HC Motion capture as task vectors while retaining its original MCAP."""

import json
from math import isfinite
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from mcap.reader import make_reader
from mcap.writer import Writer

from hc_data_platform.episode_store.mcap_images import get_field
from hc_data_platform.hc_lerobot.motion_capture_projection import (
    MOTION_CAPTURE_KEY,
    projection_for_capture,
)
from hc_data_platform.verification.ports import McapRos2DecoderProbe


def replay_motion_view(raw, view, cfg, projection, progress):
    """Produce independent cached state and command vectors only when a physical input arrives."""
    from .mcap_native import decoded, replay_source_stamp
    from hc_data_platform.episode_store.committed_mcap import _ROS_DEFINITIONS
    from mcap_ros2._dynamic import serialize_dynamic

    decoder = McapRos2DecoderProbe()
    hardware = (projection.state_topic, projection.action_topic, projection.grip_topic)
    tracks = {"state": {}, "action": {}}
    inputs = {"state": projection.state_names, "action": projection.action_names}
    required = {role: set(cfg.required_axes(role) or names) for role, names in inputs.items()}
    kind = "sensor_msgs/msg/JointState"
    spec = _ROS_DEFINITIONS[kind]
    encode = serialize_dynamic(kind, spec)[kind]
    with raw.open("rb") as src, view.open("wb") as out:
        writer = Writer(out, enable_crcs=True, enable_data_crcs=True)
        writer.start(profile="ros2", library="lerobot-motion-arrivals/1")
        sid = writer.register_schema(kind, "ros2msg", spec.encode())
        projected = {role: writer.register_channel(getattr(cfg, role + "_topic"), "cdr", sid) for role in inputs}
        channels, schemas = {}, {}
        for schema, channel, msg in make_reader(src, validate_crcs=True).iter_messages():
            progress()
            if channel.topic in hardware:
                if schema is None or schema.name not in {kind, "sensor_msgs/JointState"}:
                    raise ValueError(f"MCAP_MOTION_SOURCE_TYPE: {channel.topic}")
                raw_value = decoded(schema, channel, msg, decoder)
                names, positions = get_field(raw_value, "name"), get_field(raw_value, "position")
                if len(names) != len(positions) or len(set(names)) != len(names):
                    raise ValueError(f"Malformed JointState on {channel.topic}")
                values = dict(zip(names, positions))
                measured, _ = replay_source_stamp(raw_value, msg)
                roles = ("state", "action") if channel.topic == projection.grip_topic else (
                    "state" if channel.topic == projection.state_topic else "action",)
                for role in roles:
                    track = tracks[role]
                    touched = False
                    for axis in inputs[role]:
                        public = projection.body.get(axis)
                        if channel.topic == projection.grip_topic:
                            if public is not None:
                                continue
                            touched = True
                            value = values.get(axis + "." + role)
                            if value is None:
                                track.pop(axis, None)
                                continue
                            if value not in (0.0, 1.0):
                                raise ValueError(f"Invalid logical Motion {role}.{axis}")
                        else:
                            if public is None:
                                continue
                            model, scale, offset = projection.public[public]
                            native = role == "state" and projection.native_state
                            physical = model if native else public
                            if physical not in values:
                                continue
                            touched = True
                            value = values[physical]
                            if native and axis != model:
                                value = (value - offset) / scale
                            elif not native and axis == model:
                                value = value * scale + offset
                        if not isfinite(value):
                            raise ValueError(f"Nonfinite Motion {role}.{axis}")
                        track[axis] = value
                    if touched and required[role] <= track.keys():
                        axes = [axis for axis in inputs[role] if axis in track]
                        header = {"stamp": {"sec": measured // 10**9, "nanosec": measured % 10**9}, "frame_id": ""}
                        body = dict(header=header, name=axes, position=[track[axis] for axis in axes], velocity=[], effort=[])
                        writer.add_message(projected[role], msg.log_time, encode(body), msg.publish_time, msg.sequence)
            if channel.topic in {cfg.state_topic, cfg.action_topic}:
                continue
            if channel.id not in channels:
                native_sid = 0
                if schema is not None:
                    if schema.id not in schemas:
                        schemas[schema.id] = writer.register_schema(schema.name, schema.encoding, schema.data)
                    native_sid = schemas[schema.id]
                channels[channel.id] = writer.register_channel(channel.topic, channel.message_encoding, native_sid, channel.metadata)
            writer.add_message(channels[channel.id], msg.log_time, msg.data, msg.publish_time, msg.sequence)
        writer.finish()


@contextmanager
def motion_task_input(path, cfg, frozen, progress=lambda: None, *, record_replay=False):
    """Only a server-owned matching task can opt the standard roles into Motion."""
    path = Path(path)
    if not frozen:
        yield path
        return
    with path.open("rb") as stream:
        reader = make_reader(stream, validate_crcs=True)
        records = [r.metadata for r in reader.iter_metadata() if r.name == "hc_teleop.session"]
        if not any(MOTION_CAPTURE_KEY in record for record in records):
            yield path
            return
        if len(records) != 1:
            raise ValueError("MCAP_MOTION_CAPTURE_MISMATCH: ambiguous HC session")
        meta = records[0]
        embedded = json.loads(meta.get("capture_snapshot") or "{}")

        def content(snapshot):
            return {k: v for k, v in snapshot.items() if k != "reference_origin"}

        if content(embedded) != content(frozen):
            raise ValueError(
                "MCAP_MOTION_CAPTURE_MISMATCH: embedded snapshot differs from frozen task"
            )
        from .mcap_contracts import McapProcessingConfig
        from .mcap_native import decoded

        expected = McapProcessingConfig.model_validate(frozen["effective_adapter"]["configuration"])
        # fps can be resolved from the recorded timebase when rebuilding a signed receipt.
        if cfg.current_joint_timing().model_dump(
            exclude={"fps"}
        ) != expected.current_joint_timing().model_dump(exclude={"fps"}):
            raise ValueError("MCAP_MOTION_CAPTURE_MISMATCH: effective source mapping changed")
        rules = cfg.postprocessing_rules
        if cfg.normalization or rules and (not hasattr(rules, "active") or rules.active):
            raise ValueError(
                "MCAP_MOTION_SOURCE_CONFLICT: active postprocessing would change task evidence"
            )
        projection = projection_for_capture(meta, frozen)
        if record_replay:
            with TemporaryDirectory(prefix="lerobot-motion-replay-") as directory:
                view = Path(directory) / "task.mcap"
                replay_motion_view(path, view, cfg, projection, progress)
                yield view
            return
        decoder = McapRos2DecoderProbe()
        inputs = [projection.state_topic, projection.action_topic, projection.grip_topic]
        for schema, channel, msg in reader.iter_messages(topics=inputs):
            progress()
            if schema is None or schema.name not in (
                "sensor_msgs/msg/JointState",
                "sensor_msgs/JointState",
            ):
                raise ValueError(f"MCAP_MOTION_SOURCE_TYPE: {channel.topic}")
            value = decoded(schema, channel, msg, decoder)
            stamp = get_field(get_field(value, "header", {}), "stamp", {})
            ns = get_field(stamp, "sec", 0) * 10**9 + get_field(stamp, "nanosec", 0)
            projection.observe(
                channel.topic,
                msg.log_time,
                ns,
                get_field(value, "name"),
                get_field(value, "position"),
            )

    # Preserve non-body signals as received. Only the two task roles get a
    # projected value, exactly once per measured state and on its original clock.
    rows = iter(projection.rows())
    with TemporaryDirectory(prefix="hc-motion-task-") as directory:
        view = Path(directory) / "task.mcap"
        with path.open("rb") as source, view.open("wb") as output:
            reader = make_reader(source, validate_crcs=True)
            writer = Writer(output, enable_crcs=True, enable_data_crcs=True)
            writer.start(profile="ros2", library="hc-motion-task-view/1")
            encoder = None
            vectors = []
            roles = [
                (cfg.state_topic, projection.state_names),
                (cfg.action_topic, projection.action_names),
            ]
            schemas, channels = {}, {}
            for schema, channel, msg in reader.iter_messages():
                progress()
                if channel.topic == projection.state_topic:
                    ns, state, action = next(rows)
                    if ns != msg.log_time:
                        raise ValueError("MCAP_MOTION_STATE_TIME_MISMATCH")
                    if not vectors:
                        joint_schema = writer.register_schema(
                            schema.name, schema.encoding, schema.data
                        )
                        vectors = [
                            writer.register_channel(t, channel.message_encoding, joint_schema)
                            for t, _ in roles
                        ]
                        if channel.message_encoding == "cdr":
                            from mcap_ros2._dynamic import serialize_dynamic

                            kind = "sensor_msgs/msg/JointState"
                            encoder = serialize_dynamic(kind, schema.data.decode())[kind]
                    raw = decoded(schema, channel, msg, decoder)
                    header = get_field(raw, "header", {})
                    original_stamp = get_field(header, "stamp", {})
                    public_header = {
                        "stamp": {
                            "sec": get_field(original_stamp, "sec", 0),
                            "nanosec": get_field(original_stamp, "nanosec", 0),
                        },
                        "frame_id": get_field(header, "frame_id", ""),
                    }
                    for cid, (_, names), values in zip(
                        vectors, roles, (state, action), strict=True
                    ):
                        fields = {
                            "header": public_header,
                            "name": names,
                            "position": values,
                            "velocity": [],
                            "effort": [],
                        }
                        data = (
                            encoder(fields)
                            if encoder
                            else json.dumps(fields, allow_nan=False).encode()
                        )
                        writer.add_message(cid, ns, data, msg.publish_time, msg.sequence)
                    continue
                if channel.topic == cfg.action_topic:
                    continue
                if channel.id not in channels:
                    sid = 0
                    if schema is not None:
                        if schema.id not in schemas:
                            schemas[schema.id] = writer.register_schema(
                                schema.name, schema.encoding, schema.data
                            )
                        sid = schemas[schema.id]
                    channels[channel.id] = writer.register_channel(
                        channel.topic, channel.message_encoding, sid, channel.metadata
                    )
                writer.add_message(
                    channels[channel.id], msg.log_time, msg.data, msg.publish_time, msg.sequence
                )
            if next(rows, None) is not None:
                raise ValueError("MCAP_MOTION_STATE_COUNT_MISMATCH")
            writer.finish()
        yield view
