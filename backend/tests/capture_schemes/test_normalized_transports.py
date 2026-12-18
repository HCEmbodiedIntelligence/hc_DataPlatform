"""Normalized HC TJ inputs retain the joint policy and real acquisition clock."""
import json

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from pydantic import ValidationError

from hc_data_platform.capture_schemes.bundles import validate_prepared
from hc_data_platform.capture_schemes.hc_tj import configuration
from hc_data_platform.capture_schemes.models import SchemeDraft
from hc_data_platform.capture_schemes.processing import normalized_lerobot_evidence
from hc_data_platform.core.errors import ProblemException

from .test_mcap_v4 import config
from .test_sample_validation import stored


def document(cfg):
    configuration = cfg.model_dump(mode="json")
    return {
        "expected_revision": 7,
        "name": "HC TJ",
        "output": configuration["semantic_output"],
        "adapters": [
            {"source_format": "MCAP", "parser_version": "native-mcap-recording/4", "configuration": configuration},
            {"source_format": "CAPTURE_BUNDLE", "configuration": dict(configuration)},
            {"source_format": "LEROBOT_V3"},
        ],
    }


def test_v3_transports_preserve_ros_contract():
    cfg, output = configuration(holobrain=True, clock_evidence="fixture ROS clock")
    doc = document(cfg)
    assert len(SchemeDraft.model_validate(doc).adapters) == 3
    bundle = doc["adapters"][1]["configuration"]
    bundle["metadata_sources"] = {}
    with pytest.raises(ValidationError, match="normalization/metadata"):
        SchemeDraft.model_validate(doc)
    doc["adapters"].pop(1)
    doc["adapters"][0]["parser_version"] = "native-mcap-recording/3"
    with pytest.raises(ValidationError, match="native-mcap-recording/4"):
        SchemeDraft.model_validate(doc)
    with pytest.raises(ValueError, match="hc-topic-video/v1"):
        validate_prepared(None, None, {}, {"output": output.model_dump(mode="json")})


def write_json(path, document):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document))


def receipt(cfg):
    raw = cfg.model_dump(mode="json")
    return {"mcap": {
        "config": raw, "clock": "ros_header_stamp",
        "selected_mcap": {
            "format": "hc-selected-mcap/2", "normalization": {"policy": raw["normalization"]},
            "message_counts": dict.fromkeys(raw["metadata_sources"].values(), 3),
        },
    }}


def test_hc_metadata_requires_observed_topics_and_compatible_policy(tmp_path):
    cfg, output = configuration(clock_evidence="fixture")
    info = {"total_episodes": 1, "hc.capture_contract": output.model_dump(mode="json")}
    source = receipt(cfg)
    path = tmp_path / "hc/source.json"
    write_json(path, source)
    assert normalized_lerobot_evidence(tmp_path, 0, info, output)["metadata_message_counts"] == {
        "head.camera_info": 3, "head.extrinsics": 3,
    }
    source["mcap"]["selected_mcap"]["message_counts"].clear()
    write_json(path, source)
    with pytest.raises(ProblemException, match="CAPTURE_STRUCTURE_MISMATCH") as error:
        normalized_lerobot_evidence(tmp_path, 0, info, output)
    assert "标定" in error.value.problem.detail
    source["mcap"]["selected_mcap"]["normalization"]["policy"] = {"profile": "unverified"}
    write_json(path, source)
    with pytest.raises(ProblemException, match="CAPTURE_STRUCTURE_MISMATCH") as error:
        normalized_lerobot_evidence(tmp_path, 0, info, output)

    assert "归一化" in error.value.problem.detail


def test_committed_normalized_lerobot_reads_float64_grid_and_source_clock(tmp_path):
    from hc_data_platform.lerobot_imports.reader import read_episode

    cfg = config()
    draft = SchemeDraft.model_validate(document(cfg)).model_dump(mode="json", exclude={"expected_revision"})
    contract = draft["output"]
    features = {
        k: {field: declaration[field] for field in ("dtype", "shape", "names", "units")}
        for k, declaration in contract["features"].items()
    }
    count = 256
    fps = 30
    indexes = list(range(count))
    timestamps = [i / fps for i in indexes]
    stamps = [1_000_000_000 + i * 33_334_000 for i in indexes]
    table = {
        "index": indexes, "episode_index": [0] * count, "task_index": [0] * count,
        "frame_index": indexes, "timestamp": timestamps, "hc.timestamp_ns": stamps,
        "observation.state": [[0.0] * 17] * count, "action": [[0.5] * 17] * count,
    }
    for name in table.keys() - features.keys():
        features[name] = {"dtype": "float64" if name == "timestamp" else "int64", "shape": [1], "names": None}
    path = "data/chunk-000/file-000.parquet"
    (tmp_path / path).parent.mkdir(parents=True)
    pq.write_table(pa.table(table), tmp_path / path)
    write_json(tmp_path / "meta/info.json", {
        "fps": fps, "codebase_version": "v3.0", "features": features, "total_frames": count,
        "total_tasks": 1, "total_episodes": 1, "hc.capture_contract": contract, "data_path": path,
    })
    write_json(tmp_path / "hc/collection.json", {
        "members": [{"episode_index": 0, "attachments_root": "hc/episodes/000000", "media": {}}],
    })
    write_json(tmp_path / "hc/episodes/000000/hc/source.json", receipt(cfg))
    pq.write_table(pa.table({"task": ["sample"], "task_index": [0]}), tmp_path / "meta/tasks.parquet")
    episode_path = tmp_path / "meta/episodes/chunk-000/file-000.parquet"
    episode_path.parent.mkdir(parents=True)
    pq.write_table(pa.Table.from_pylist([dict(
        episode_index=0, length=count, tasks=["sample"], dataset_from_index=0, dataset_to_index=count,
        **{"data/chunk_index": 0, "data/file_index": 0},
    )]), episode_path)
    validator, sample, _ = stored(tmp_path, "LEROBOT_V3")
    checked = validator.validate("org", draft, sample)
    assert checked["status"] == "PASSED", checked
    assert checked["frame_count"] == count
    _, _, episode = read_episode(tmp_path, 0, preserve_features=True, capture_snapshot={
        "output": contract, "effective_adapter": draft["adapters"][2],
    })
    assert list(episode.source_timestamp_ns) == stamps
    table["timestamp"][-1] += 0.01
    pq.write_table(pa.table(table), tmp_path / path)
    validator, sample, _ = stored(tmp_path, "LEROBOT_V3")
    assert "TIME_GRID" in validator.validate("org", draft, sample)["error_detail"]


def test_normalized_raw_cannot_reuse_a_shared_video_first_window(tmp_path):
    from contextlib import closing
    from types import SimpleNamespace

    import numpy as np

    from hc_data_platform.data_formats.rgb_video import RgbVideoWriter
    from hc_data_platform.lerobot_imports.reader import validate_video

    shape, fps = [16, 16, 3], 30
    video = SimpleNamespace(file=tmp_path / "rgb.mp4", from_timestamp=0, to_timestamp=2/fps)
    with closing(RgbVideoWriter(video.file, fps, shape)) as writer:
        for _ in range(3):
            writer.write(np.zeros(shape, dtype=np.uint8))
    validate_video(video, {"shape": shape}, 2, fps)
    with pytest.raises(ValueError, match="VIDEO_WINDOW_REQUIRED"):
        validate_video(video, {"shape": shape}, 2, fps, whole_file=True)
    video.to_timestamp = 3/fps
    validate_video(video, {"shape": shape}, 3, fps, whole_file=True)


def test_normalized_bundle_rejects_explicit_motion_source(tmp_path):
    from mcap.writer import Writer

    from hc_data_platform.continuous_recordings.topic_video import VERSION, restore
    from hc_data_platform.hc_lerobot.motion_capture_projection import MOTION_CAPTURE_KEY

    write_json(tmp_path / "session.json", {"schema_version": VERSION, "videos": []})
    with (tmp_path / "raw.mcap").open("wb") as stream:
        writer = Writer(stream)
        writer.start()
        writer.add_metadata("hc_teleop.session", {MOTION_CAPTURE_KEY: "declared"})
        writer.finish()
    with pytest.raises(ValueError, match="MCAP_MOTION_SOURCE_CONFLICT"):
        restore(tmp_path, tmp_path / "restored.mcap", normalized=True)


def test_hc_metadata_optional_wrist_allowed_when_camera_absent_and_required_when_present(tmp_path):
    cfg, output = configuration(clock_evidence="fixture", wrist_cameras=True)
    info = {"total_episodes": 1, "hc.capture_contract": output.model_dump(mode="json")}
    source = receipt(cfg)
    # Only head camera and head metadata present; optional wrist cameras & wrist metadata absent.
    source["mcap"]["selected_mcap"]["message_counts"] = {
        "/observation/cameras/head/color/compressed": 3,
        "/observation/cameras/head/camera_info": 3,
        "/observation/cameras/head/extrinsics": 3,
    }
    path = tmp_path / "hc/source.json"
    write_json(path, source)
    counts = normalized_lerobot_evidence(tmp_path, 0, info, output)["metadata_message_counts"]
    assert counts["head.camera_info"] == 3
    assert counts["left_wrist.camera_info"] == 0
    assert counts["right_wrist.extrinsics"] == 0

    # If left_wrist camera WAS collected, its camera_info/extrinsics metadata is required.
    source["mcap"]["selected_mcap"]["message_counts"]["/observation/cameras/left_wrist/color/compressed"] = 3
    write_json(path, source)
    with pytest.raises(ProblemException, match="CAPTURE_STRUCTURE_MISMATCH"):
        normalized_lerobot_evidence(tmp_path, 0, info, output)
