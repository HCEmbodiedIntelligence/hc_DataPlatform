import json
import os
import shutil
from fractions import Fraction
from pathlib import Path

import av
import numpy as np
import pyarrow.parquet as pq
import pytest

from hc_data_platform.core.context import (
    RequestContext,
    bind_request_context,
    reset_request_context,
)
from hc_data_platform.data_formats.depth_evidence import DepthEvidenceVideo, file_hash
from hc_data_platform.data_formats.holobrain_depth import DEPTH_INFO
from hc_data_platform.data_formats.lerobot_layout import DATA_PATH, VIDEO_PATH
from hc_data_platform.episode_store.models import EpisodeIdentity, FileEntry, PackageInput
from hc_data_platform.episode_store.prepared_assets import PreparedAssets, PreparedVideo
from hc_data_platform.episode_store.validation import validate_package
from hc_data_platform.episode_store.writer import write_episode
from hc_data_platform.data_formats.catalog_models import StepRecord


def identity():
    return EpisodeIdentity(
        organization_id="writer-org",
        project_id="writer-project",
        region_code="writer-region",
        dataset_id="writer-dataset",
        episode_id="writer-episode",
        rollout_id="explicit:writer-rollout",
    )


def test_streaming_numeric_precision_and_row_group_boundary(tmp_path):
    ident = identity()
    source = PackageInput(
        identity=ident,
        source_sha256="1" * 64,
        processor_version="test/1",
        configuration_sha256="2" * 64,
        schema_snapshot_id="schema-1",
        required_features=("observation.state",),
    )
    token = bind_request_context(
        RequestContext(
            organization_id=ident.organization_id,
            project_id=ident.project_id,
            region_code=ident.region_code,
        )
    )
    try:
        rows = (
            StepRecord(
                rollout_id=ident.rollout_id,
                step_index=i,
                timestamp_ns=1_790_000_000_000_000_001 + i * 33_333_333,
                modalities={"/observation/state": [0.1 + i * 1e-12]},
                valid={"/observation/state": True},
            )
            for i in range(2051)
        )
        write_episode(
            tmp_path / "episode",
            source,
            rows,
            PreparedAssets(ident, "attempt", {}),
            fps=30,
            metadata={"task": "numeric fidelity"},
        )
    finally:
        reset_request_context(token)
    parquet = pq.ParquetFile(tmp_path / "episode" / DATA_PATH)
    assert parquet.metadata.num_row_groups == 3
    table = parquet.read()
    assert table["observation.state"].to_pylist() == [0.1 + i * 1e-12 for i in range(2051)]
    info = json.loads((tmp_path / "episode/meta/info.json").read_bytes())
    assert info["hc.source_shapes"]["observation.state"] == [1]
    assert table["hc.timestamp_ns"][2050].as_py() == 1_790_000_000_000_000_001 + 2050 * 33_333_333


@pytest.mark.parametrize("false_validity", [False, True])
def test_frozen_numeric_type_keeps_initial_missing_axes_and_rejects_false_validity(
    tmp_path, false_validity
):
    from hc_data_platform.capture_schemes.models import OutputContract

    ident = identity()
    source = PackageInput(
        identity=ident,
        source_sha256="1" * 64,
        processor_version="test/1",
        configuration_sha256="2" * 64,
        schema_snapshot_id="schema-1",
        required_features=("observation.state",),
    )
    contract = OutputContract(
        frequency_hz=15,
        time_source="FRAME_TIMESTAMP",
        features={
            "observation.state": {
                "dtype": "float32",
                "shape": [2],
                "names": ["a", "b"],
                "units": ["rad", "rad"],
                "role": "state",
            },
        },
    ).model_dump(mode="json")
    rows = [
        StepRecord(
            rollout_id=ident.rollout_id,
            step_index=i,
            timestamp_ns=round(i * 1e9 / 15),
            modalities={
                "/humanoid/observation/state": {
                    "values": [None, 0.0] if i == 0 else [0.5, 0.0],
                    "names": ["a", "b"],
                    "units": ["rad", "rad"],
                    "validity": [false_validity or i > 0, True],
                    "source_topic": "/observation/joint_states",
                    "source_timestamp_ns": None if i == 0 else round(i * 1e9 / 15),
                    "nearest_source_timestamp_ns": round(i * 1e9 / 15),
                    "alignment_reference_timestamp_ns": round(i * 1e9 / 15),
                }
            },
            valid={"/humanoid/observation/state": True},
        )
        for i in range(3)
    ]
    token = bind_request_context(
        RequestContext(
            organization_id=ident.organization_id,
            project_id=ident.project_id,
            region_code=ident.region_code,
        )
    )
    root = tmp_path / "episode"
    try:
        if false_validity:
            with pytest.raises(ValueError, match="missing numerical value is marked valid"):
                write_episode(
                    root,
                    source,
                    rows,
                    PreparedAssets(ident, "attempt", {}),
                    fps=15,
                    metadata={"capture": {"output": contract}},
                )
            return
        write_episode(
            root,
            source,
            rows,
            PreparedAssets(ident, "attempt", {}),
            fps=15,
            metadata={"capture": {"output": contract}},
        )
    finally:
        reset_request_context(token)
    table = pq.read_table(root / DATA_PATH)
    assert table["observation.state"].to_pylist() == [[0.5, 0.0], [0.5, 0.0]]
    assert str(table["observation.state"].type) == "fixed_size_list<element: float>[2]"
    assert table["hc.valid.observation.state"].to_pylist() == [True, True]
    assert table["frame_index"].to_pylist() == [0, 1]
    assert table["hc.source_frame_index"].to_pylist() == [1, 2]
    archive = pq.read_table(root / "hc/recording/aligned_rows.parquet")
    assert json.loads(archive["hc.axis_validity.observation.state"][0].as_py()) == [False, True]
    assert json.loads((root / "meta/stats.json").read_text())["observation.state"]["mean"] == [
        0.5,
        0.0,
    ]


def build_rgbd_package(
    tmp_path,
    ident=None,
    *,
    mcap_topics=False,
    rgb_codec="libx265",
    source_profile=None,
    intensity_offset=0,
    depth_offset=0,
    depth_missing_frames=(),
    depth_invalid_frames=(),
    task="synthetic RGB-D codec acceptance",
    task_id="unknown",
    rgb_statistics="legacy",
):
    ident = ident or identity()
    rgb, depth = "observation.images.head_rgb", "observation.images.head_depth"
    source = PackageInput(
        identity=ident,
        task_id=task_id,
        source_sha256="1" * 64,
        processor_version="test/1",
        configuration_sha256="2" * 64,
        schema_snapshot_id="schema-1",
        required_features=("observation.state", "action", rgb, depth),
        required_depth_features=(depth,),
    )
    input_root = tmp_path / "prepared"
    input_root.mkdir()
    rgb_path = input_root / "rgb-h265.mp4"
    depth_path, evidence = input_root / "depth.mp4", input_root / "depth"
    with av.open(str(rgb_path), "w") as container:
        stream = container.add_stream(rgb_codec, rate=30)
        stream.width = stream.height = 16
        stream.pix_fmt = "yuv420p"
        stream.options = (
            {"x265-params": "bframes=0:pools=none:frame-threads=1:log-level=error"}
            if rgb_codec == "libx265"
            else {"bf": "0", "threads": "1"}
        )
        for index in range(4):
            frame = av.VideoFrame.from_ndarray(
                np.full((16, 16, 3), intensity_offset + index * 50, dtype=np.uint8), format="rgb24"
            )
            frame.pts, frame.time_base = index, Fraction(1, 30)
            for packet in stream.encode(frame):
                container.mux(packet)
        for packet in stream.encode(None):
            container.mux(packet)
    writer = DepthEvidenceVideo(
        depth_path, evidence, 30, (16, 16), require_source_profile=source_profile is not None
    )
    for index in range(4):
        pixels = np.full((16, 16), depth_offset + 500 + index * 500, dtype=np.uint16)
        pixels[0, 0] = 0
        if index in depth_invalid_frames:
            pixels.fill(0)
        missing = index in depth_missing_frames
        writer.write(
            None if missing else pixels,
            None if missing else 0.001,
            source_id="head",
            source_seq=None if missing else index,
            source_timestamp_ns=None if missing else index * 33_333_333,
            target_timestamp_ns=index * 33_333_333,
            missing=missing,
            source_profile=None if missing else source_profile,
            invalid_values=source_profile["invalid_values"] if source_profile else (),
        )
    writer.close()
    evidence_files = tuple(
        FileEntry(
            path=p.relative_to(evidence).as_posix(),
            size=p.stat().st_size,
            sha256=file_hash(p),
            media_type="application/octet-stream",
        )
        for p in sorted(evidence.rglob("*"))
        if p.is_file()
    )
    assets = PreparedAssets(
        ident,
        "attempt-1",
        {
            rgb: PreparedVideo(
                rgb_path, file_hash(rgb_path), rgb_path.stat().st_size, {"shape": [16, 16, 3]}
            ),
            depth: PreparedVideo(
                depth_path,
                file_hash(depth_path),
                depth_path.stat().st_size,
                {"shape": [16, 16, 1], "info": DEPTH_INFO},
                evidence,
                evidence_files,
            ),
        },
    )
    rows = [
        StepRecord(
            rollout_id=ident.rollout_id,
            step_index=i,
            timestamp_ns=i * 33_333_333,
            modalities={
                "/observation/state": [0.1 + i * 1e-12],
                "action": [float(i)],
                rgb: {"frame_index": i},
                depth: {"frame_index": i},
            },
            valid={
                name: name != depth or i not in depth_missing_frames
                for name in ("/observation/state", "action", rgb, depth)
            },
            source_timestamps_ns={depth: () if i in depth_missing_frames else (i * 33_333_333,)},
            time_error_ns={depth: None if i in depth_missing_frames else 0},
        )
        for i in range(4)
    ]
    if mcap_topics:
        names = {
            rgb: "/camera/head_rgb/image",
            depth: "/camera/head_depth/image",
            "action": "/action",
        }
        rows = [
            row.model_copy(
                update={
                    field: {
                        names.get(key, key): value for key, value in getattr(row, field).items()
                    }
                    for field in ("modalities", "valid", "source_timestamps_ns", "time_error_ns")
                }
            )
            for row in rows
        ]
    token = bind_request_context(
        RequestContext(
            organization_id=ident.organization_id,
            project_id=ident.project_id,
            region_code=ident.region_code,
        )
    )
    try:
        output = tmp_path / "episode"
        manifest = write_episode(
            output,
            source,
            rows,
            assets,
            fps=30,
            metadata={"task": task, "rgb_statistics": rgb_statistics},
        )
    finally:
        reset_request_context(token)
    return output, source, manifest, assets


@pytest.mark.parametrize("missing", [True, False])
def test_zero_measured_depth_has_no_fabricated_statistics_and_rejects_false_claims(
    tmp_path, missing
):
    root, source, _, _ = build_rgbd_package(
        tmp_path,
        depth_missing_frames=range(4) if missing else (),
        depth_invalid_frames=() if missing else range(4),
    )
    depth = "observation.images.head_depth"
    info_path, stats_path = root / "meta/info.json", root / "meta/stats.json"
    original_info, original_stats = info_path.read_bytes(), stats_path.read_bytes()
    info, stats = json.loads(original_info), json.loads(original_stats)
    assert depth not in stats
    assert info["features"][depth]["info"]["hc.stats_status"] == "NO_VALID_PIXELS"
    report = json.loads((root / "hc/depth" / depth / "report.json").read_bytes())
    assert report["measurement_status"] == ("NO_SOURCE_FRAMES" if missing else "NO_VALID_PIXELS")
    assert report["quantization"]["unclipped_max_error_m"] is None
    for tamper in ("absent-marker", "invented-mean", "invented-count"):
        info, stats = json.loads(original_info), json.loads(original_stats)
        if tamper == "absent-marker":
            del info["features"][depth]["info"]["hc.stats_status"]
        elif tamper == "invented-mean":
            stats[depth] = {"mean": [[[10.0]]]}
        else:
            info["features"][depth]["info"]["hc.stats_valid_pixels"] = 1024
        info_path.write_text(json.dumps(info))
        stats_path.write_text(json.dumps(stats))
        with pytest.raises(ValueError, match="depth statistics"):
            validate_package(root, source)
    info_path.write_bytes(original_info)
    stats_path.write_bytes(original_stats)


@pytest.mark.parametrize("rgb_statistics", ["legacy", "uint8-histogram/1"])
def test_standalone_rgbd_writer_reuses_h265_and_depth_without_reencoding(tmp_path, rgb_statistics):
    output, source, manifest, assets = build_rgbd_package(tmp_path, rgb_statistics=rgb_statistics)
    depth = "observation.images.head_depth"
    assert manifest.frame_count == 4
    for key, media in assets.videos.items():
        path = media.path
        assert file_hash(
            output / VIDEO_PATH.format(video_key=key, chunk_index=0, file_index=0)
        ) == file_hash(path)
    stats = json.loads((output / "meta/stats.json").read_bytes())
    # Invalid fill at (0,0) is not included as a measured depth_min in stats.
    assert stats[depth]["min"][0][0][0] > 490
    evidence_root = os.environ.get("HC_G1_WRITER_EVIDENCE_ROOT")
    if evidence_root:
        destination = Path(evidence_root) / "standalone-rgbd"
        if destination.exists():
            destination = Path(evidence_root) / ("standalone-rgbd-" + manifest.content_hash[:16])
        if not destination.exists():
            shutil.copytree(output, destination)
        (Path(evidence_root) / "standalone-rgbd-latest.txt").write_text(str(destination) + "\n")
        print("Official reader input:", destination)
    # Valid encoded bytes from a different time window must not be reused merely
    # because resolution/fps/profile/frame count happen to match.
    path = output / DATA_PATH
    table = pq.read_table(path)
    column = table.schema.get_field_index("hc.timestamp_ns")
    import pyarrow as pa

    table = table.set_column(
        column, "hc.timestamp_ns", pa.array([1_000_000_000 + i * 33_333_333 for i in range(4)])
    )
    pq.write_table(table, path)
    with pytest.raises(ValueError, match="different Episode time grid"):
        validate_package(output, source)


def test_action_labels_stay_numeric_and_traceable_in_training_parquet(tmp_path):
    from hc_data_platform.capture_schemes.models import OutputContract
    from hc_data_platform.data_formats.catalog_models import StepRecord

    ident = identity()
    source = PackageInput(identity=ident, source_sha256="1"*64, processor_version="test/1",
                          configuration_sha256="2"*64, schema_snapshot_id="schema-1",
                          required_features=("action",))
    contract = OutputContract(frequency_hz=15, time_source="FRAME_TIMESTAMP", features={
        "action": {"dtype": "float32", "shape": [2], "names": ["a","b"],
                   "units": ["rad","rad"], "role": "action"}}).model_dump(mode="json")
    rows = []
    for i, kind in enumerate(("next_frame_state", None, "terminal_state")):
        t = round(i * 1e9 / 15)
        label = {"values": [i + 0.5, 2.0], "names": ["a","b"], "units": ["rad","rad"],
                 "validity": [True,True], "source_timestamp_ns": t,
                 "source_topic": "/state" if kind else "/action"}
        if kind:
            label.update(action_origin=kind, source_frame=min(i + 1,2), state_reference_timestamp_ns=t)
        name = "/humanoid/action"
        rows.append(StepRecord(rollout_id=ident.rollout_id, step_index=i, timestamp_ns=t,
                               modalities={name:label}, valid={name:True}, repeated={name:False},
                               source_timestamps_ns={name:(t,)}, time_error_ns={name:0}, sample_valid=True))
    root = tmp_path/"package"
    token = bind_request_context(RequestContext(organization_id=ident.organization_id,
                                                project_id=ident.project_id, region_code=ident.region_code))
    try:
        write_episode(root, source, rows, PreparedAssets(ident,"attempt",{}), fps=15,
                      metadata={"capture":{"output":contract},
                                "source":{"mcap":{"action_gap_fill":{"filled_frames":2}}}})
    finally:
        reset_request_context(token)
    table = pq.read_table(root/DATA_PATH)
    assert table["action"].to_pylist()==[[0.5,2.0],[1.5,2.0],[2.5,2.0]]
    assert [json.loads(v)["origin"] for v in table["hc.action_source_origins"].to_pylist()] == [
        "next_frame_state","recorded_command","terminal_state"]


@pytest.mark.parametrize("compact", [False, True])
def test_recorded_joint_fields_keep_partial_measurements_without_dropping_training_rows(tmp_path, compact):
    from hc_data_platform.capture_schemes.models import OutputContract
    from hc_data_platform.capture_schemes.schema import native_topic
    from hc_data_platform.episode_store.statistics import RECORDED_AXIS_STATS

    ident = identity()
    key = "recorded.action.position"
    scalar = "recorded.action.velocity"
    layout = {"dtype": "float64", "shape": [3], "names": ["always_missing", "partial", "actual_zero"]}
    observed = [[None, None, 0.0], [None, 2.0, 0.0], [None, 4.0, 0.0]]
    contract = OutputContract(
        frequency_hz=10, time_source="FRAME_TIMESTAMP",
        features={"observation.state": {"dtype": "float64", "shape": [1], "names": ["measured"],
                                       "units": ["rad"], "role": "state"}},
    ).model_dump(mode="json")
    source = PackageInput(
        identity=ident, source_sha256="1"*64, processor_version="test-replay/2",
        configuration_sha256="2"*64, schema_snapshot_id="physical-v2",
        required_features=("observation.state", key),
    )
    provenance = {"training_alignment": "lerobot-record-replay/2", "training_joint_values": "recorded_positions_by_name/v1",
                  "output_features": {key: layout, scalar: {"dtype": "float64", "shape": [1], "names": ["measured"]}}}
    rows = [
        StepRecord(
            rollout_id=ident.rollout_id, step_index=i, timestamp_ns=i*100_000_000,
            modalities={native_topic("observation.state"): [0.25], native_topic(key): values,
                        native_topic(scalar): [None if not i else 3.0]},
            valid={native_topic("observation.state"): True, native_topic(key): True, native_topic(scalar): True},
            sample_valid=(i != 3),
        )
        for i, values in enumerate(observed + ([observed[0]] if compact else []))
    ]
    token = bind_request_context(RequestContext(
        organization_id=ident.organization_id, project_id=ident.project_id, region_code=ident.region_code,
    ))
    root = tmp_path/"episode"
    try:
        manifest = write_episode(root, source, rows, PreparedAssets(ident, "attempt", {}), fps=10,
                                metadata={"capture": {"output": contract}, "source": {"mcap": provenance}})
    finally:
        reset_request_context(token)
    assert manifest.frame_count == 3
    table = pq.read_table(root/DATA_PATH)
    from hc_data_platform.episode_store.reader import restore_value

    info = json.loads((root/"meta/info.json").read_bytes())
    actual = table[key].to_pylist()
    assert np.array_equal(actual, np.asarray(observed, dtype=np.float64), equal_nan=True)
    assert all(axis is not None for row in actual for axis in row)
    assert [restore_value(row, key, info) for row in actual] == observed
    assert np.array_equal(table[scalar].to_pylist(), [np.nan, 3.0, 3.0], equal_nan=True)
    assert restore_value(table[scalar][0].as_py(), scalar, info) == [None]
    assert info["features"][key]["hc.missing_value"] == "ieee_nan"
    assert table["hc.sample_valid"].to_pylist() == [True, True, True]
    assert [json.loads(value) for value in table["hc.axis_validity."+key].to_pylist()] == [
        [False, False, True], [False, True, True], [False, True, True],
    ]
    stats = json.loads((root/RECORDED_AXIS_STATS).read_bytes())["features"][key]
    assert stats["always_missing"] == {"count": 0, "min": None, "max": None, "mean": None, "std": None}
    assert stats["partial"] == {"count": 2, "min": 2.0, "max": 4.0, "mean": 3.0, "std": 1.0}
    assert stats["actual_zero"] == {"count": 3, "min": 0.0, "max": 0.0, "mean": 0.0, "std": 0.0}
    assert json.loads((root/"meta/stats.json").read_bytes())["observation.state"]["mean"] == [0.25]


def test_moments_emit_standard_quantiles_and_write_episode_stats(tmp_path):
    from hc_data_platform.episode_store.statistics import Moments

    moments = Moments()
    values = [[float(i), float(i * 10)] for i in range(101)]
    moments.add(values)
    doc = moments.document()
    for key in ("q01", "q10", "q50", "q90", "q99"):
        assert key in doc
    assert doc["q01"] == pytest.approx([1.0, 10.0])
    assert doc["q10"] == pytest.approx([10.0, 100.0])
    assert doc["q50"] == pytest.approx([50.0, 500.0])
    assert doc["q90"] == pytest.approx([90.0, 900.0])
    assert doc["q99"] == pytest.approx([99.0, 990.0])

    ident = identity()
    source = PackageInput(
        identity=ident,
        source_sha256="1" * 64,
        processor_version="test-quantiles/1",
        configuration_sha256="2" * 64,
        schema_snapshot_id="quantiles-v1",
        required_features=("observation.state",),
    )
    rows = [
        StepRecord(
            rollout_id=ident.rollout_id,
            step_index=i,
            timestamp_ns=i * 100_000_000,
            modalities={"observation.state": [float(i), float(i + 10)]},
            valid={"observation.state": True},
        )
        for i in range(11)
    ]
    token = bind_request_context(
        RequestContext(
            organization_id=ident.organization_id,
            project_id=ident.project_id,
            region_code=ident.region_code,
        )
    )
    root = tmp_path / "ep_q"
    try:
        write_episode(root, source, rows, PreparedAssets(ident, "attempt", {}), fps=10, metadata={})
    finally:
        reset_request_context(token)
    stats = json.loads((root / "meta/stats.json").read_bytes())["observation.state"]
    assert stats["q50"] == pytest.approx([5.0, 15.0])
    assert stats["q01"] == pytest.approx([0.1, 10.1])
    assert stats["q99"] == pytest.approx([9.9, 19.9])


def test_infer_robot_type_detects_x1_and_openarm():
    from hc_data_platform.continuous_recordings.package import _infer_robot_type

    assert _infer_robot_type({"robot_type": "custom_x1"}, None, "r1") == "custom_x1"
    assert _infer_robot_type({}, {"training_timeline": "x1-lerobot-record-replay/v3"}, "r1") == "hc_x1"
    assert (
        _infer_robot_type(
            {"output": {"features": {"observation.state": {"names": ["Joint1_R", "leg_1", "zhi"]}}}},
            {},
            "r1",
        )
        == "hc_x1"
    )
    assert _infer_robot_type({}, {"training_timeline": "lerobot-record-replay/3"}, "openarm-01") == "openarm"
