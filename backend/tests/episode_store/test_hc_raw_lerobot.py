import json

import pyarrow.parquet as pq
import pytest
from mcap.exceptions import InvalidMagic
from mcap_ros2.writer import Writer

from hc_data_platform.episode_store.export_formats import from_archive, get_format
from hc_data_platform.hc_lerobot.dataset import convert, prepared, write_dataset


def original(path, frames=None):
    with path.open("wb") as out:
        writer = Writer(out)
        definition = "string[] name\nfloat64[] position"
        if frames is not None:
            definition = (
                "std_msgs/Header header\n" + definition + "\n" + "=" * 80
                + "\nMSG: std_msgs/Header\nbuiltin_interfaces/Time stamp\nstring frame_id\n"
                + "=" * 80 + "\nMSG: builtin_interfaces/Time\nint32 sec\nuint32 nanosec"
            )
        schema = writer.register_msgdef("sensor_msgs/msg/JointState", definition)
        origin = 1_700_000_000_000_000_000
        for dt, topic, names, values in (
            (0, "/observation/joint_states", ["l", "r"], [1.0, 2.0]),
            (100, "/action/joint_states", ["r", "l"], [6.0, 5.0]),
            (200, "/action/joint_states", ["r"], [9.0]),
            (500, "/observation/joint_states", ["r", "l"], [3.0, 4.0]),
        ):
            payload = {"name": names, "position": values}
            if frames is not None:
                payload["header"] = {"stamp": {"sec": 1700000000, "nanosec": dt * 10**6},
                                     "frame_id": frames.get(dt, "base_link")}
            writer.write_message(
                topic,
                schema,
                payload,
                log_time=origin + dt * 10**6,
                publish_time=origin + dt * 10**6,
            )
        writer.finish()
    return origin


def test_original_action_hold_masks_and_half_open_slice(tmp_path):
    raw = tmp_path / "source.mcap"
    origin = original(raw)
    manifest = prepared(raw, tmp_path, 10, "demo", "test_robot")
    root = tmp_path / "dataset"
    info = write_dataset(root, [(manifest, (origin + 100_000_000, origin + 300_000_000))])
    assert info["features"]["action"]["names"] == ["l", "r"]
    rows = pq.read_table(next((root / "data").rglob("*.parquet"))).to_pylist()
    assert [r["action"] for r in rows] == [[5, 6], [5, 9]]
    assert [r["action.valid"] for r in rows] == [[True, True], [False, True]]
    assert [r["observation.state"] for r in rows] == [[1, 2], [1, 2]]
    assert [r["timestamp"] for r in rows] == pytest.approx([0, 0.1])
    assert [r["observation.recording_time"] for r in rows] == pytest.approx([0.1, 0.2])
    assert len(pq.read_table(root / "meta/tasks.parquet")) == 1
    assert "q01" in json.loads((root / "meta/stats.json").read_bytes())["action"]
    with pytest.raises(FileExistsError):
        write_dataset(root, [(manifest, None)])


def test_raw_format_is_versioned_and_failed_conversion_is_atomic(tmp_path):
    adapter = get_format("hc_lerobot")
    assert from_archive(adapter.archive) is adapter
    assert adapter.archive == "hc_lerobot_collection_zip/3"
    assert adapter.reader_version == "hc-raw-lerobot/3"
    for version in (1, 2):
        frozen = from_archive(f"hc_lerobot_collection_zip/{version}")
        assert frozen.reader_version == f"hc-raw-lerobot/{version}"
        assert frozen.writer.keywords == {"archive_version": version}
    assert adapter.originals and adapter.standalone_dataset and not adapter.supports_annotations
    raw = tmp_path / "bad.mcap"
    raw.write_bytes(b"not-mcap")
    with pytest.raises(InvalidMagic):
        convert(raw, tmp_path / "unpublished")
    assert not (tmp_path / "unpublished").exists()


def test_live_contract_has_mergeable_statistics_and_integer_frame_clock(tmp_path):
    raw = tmp_path / "source.mcap"
    origin = original(raw)
    manifest = prepared(raw, tmp_path, 10, "demo", "test_robot")
    manifest.update(live_camera_keys=[], state_axis_validity=True)
    for row in manifest["episodes"][0]:
        stamp = origin + round(row["grid_time"] * 1e9)
        source_stamps = [origin + round(s * 1e9) if s >= 0 else -1 for s in row["source_times"]]
        row["state_valid"] = [True, True]
        row.update(
            {
                "observation.timestamp_ns": [stamp],
                "observation.source_timestamp_ns": source_stamps,
                "observation.state_time_ns": [stamp] * 2,
                "action.source_time_ns": [stamp] * 2,
            }
        )
    root = tmp_path / "live"
    info = write_dataset(root, [(manifest, None)])
    assert "observation.source_age" not in info["features"]
    assert info["features"]["observation.timestamp_ns"]["names"] == ["ros_epoch"]
    data = pq.read_table(next((root / "data").rglob("*.parquet")))
    assert data["observation.timestamp_ns"][0].as_py() == origin
    meta = pq.read_schema(next((root / "meta/episodes").rglob("*.parquet")))
    assert str(meta.field("stats/action.valid/min").type.value_type) == "double"


@pytest.mark.parametrize("frames", [{100: ""}, {200: ""}])
def test_named_joint_targets_allow_unspecified_frame(tmp_path, frames):
    raw = tmp_path / "source.mcap"
    original(raw, frames)
    manifest = prepared(raw, tmp_path, 10, "demo", "test_robot")
    assert manifest["source_frame_ids"]["/action/joint_states"] == "base_link"


def test_named_joint_targets_reject_conflicting_frames(tmp_path):
    raw = tmp_path / "source.mcap"
    original(raw, {200: "other_base"})
    with pytest.raises(ValueError, match="Reference frame changed"):
        prepared(raw, tmp_path, 10, "demo", "test_robot")
