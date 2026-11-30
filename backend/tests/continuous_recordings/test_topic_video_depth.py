"""External depth frames must retain every source bit through native MCAP decoding."""

import json

import av
import numpy as np
import pytest
from mcap.reader import make_reader
from mcap.writer import Writer

from hc_data_platform.continuous_recordings.mcap_native import depth_contract, inspect
from hc_data_platform.continuous_recordings.topic_video import VERSION, restore
from hc_data_platform.episode_store.mcap_images import decode_camera


def test_ffv1_depth_binding_roundtrip(tmp_path):
    pixels = np.resize(np.array([0, 1, 255, 256, 4097, 65535], dtype="uint16"), (32, 48))
    relative = "depth.mkv"
    topic = "/camera/depth/compressed"
    with av.open(str(tmp_path / relative), "w") as container:
        stream = container.add_stream("ffv1", rate=30)
        stream.height, stream.width = pixels.shape
        stream.pix_fmt = "gray16le"
        frame = av.VideoFrame.from_ndarray(pixels, format="gray16le")
        for packet in (*stream.encode(frame), *stream.encode()):
            container.mux(packet)
    declared = dict(kind="depth", codec="ffv1", pix_fmt="gray16le")
    session = dict(
        schema_version=VERSION, videos=[dict(path=relative, topic=topic, frame_count=1, **declared)]
    )
    header = dict(stamp=dict(sec=5, nanosec=9), frame_id="eye")
    binding = dict(
        video_path=relative,
        frame_index=0,
        source_encoding="16uc1; png",
        height=32,
        width=48,
        header=header,
        **declared,
    )
    with (tmp_path / "raw.mcap").open("wb") as source:
        writer = Writer(source)
        writer.start()
        schema = writer.register_schema("sensor_msgs/msg/CompressedImage", "ros2msg", b"")
        channel = writer.register_channel(topic, VERSION, schema)
        writer.add_message(channel, 11, json.dumps(binding).encode(), 10, 3)
        writer.finish()
    (tmp_path / "session.json").write_text(json.dumps(session))
    out = restore(tmp_path, tmp_path / "restored.mcap")
    assert inspect(out)[topic]["kind"] == "depth"
    with out.open("rb") as source:
        [(schema, channel, message)] = make_reader(source).iter_messages()
    assert (message.log_time, message.publish_time, message.sequence) == (11, 10, 3)
    assert json.loads(message.data)["header"] == header
    channel.metadata["hc.depth_source"] = json.dumps(depth_contract("16UC1", 0.001))
    decoded = decode_camera(schema, channel, message, None)
    assert decoded.pixels.dtype == pixels.dtype
    np.testing.assert_array_equal(decoded.pixels, pixels)
    session["videos"][0]["kind"] = "rgb"
    (tmp_path / "session.json").write_text(json.dumps(session))
    with pytest.raises(ValueError, match="image kind"):
        restore(tmp_path, tmp_path / "mismatched.mcap")
