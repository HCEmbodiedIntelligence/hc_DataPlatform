"""Exercise the native platform worker's frozen-task MCAP input and reconstruction."""

import hashlib
import json
from copy import deepcopy

import pytest
from mcap.reader import make_reader
from mcap_ros2.writer import Writer

from hc_data_platform.capture_schemes.common import digest
from hc_data_platform.capture_schemes.models import OutputContract
from hc_data_platform.capture_schemes.processing import validate_mcap_output
from hc_data_platform.continuous_recordings.mcap_contracts import McapProcessingConfig
from hc_data_platform.continuous_recordings.mcap_native import decoded, prepare
from hc_data_platform.continuous_recordings.mcap_selection import select_mcap
from hc_data_platform.continuous_recordings.motion_task_input import motion_task_input
from hc_data_platform.hc_lerobot.motion_capture_projection import (
    COMMAND,
    GRIPS,
    MOTION_CAPTURE_KEY,
    MOTION_CAPTURE_VERSION,
    REQUEST,
    STATE,
)
from hc_data_platform.verification.ports import McapRos2DecoderProbe
from tests.capture_schemes.test_mcap_v3 import JOINT

BASE = 3_000_000_000
NAMES = ["right_joint", "hand", "left_joint"]


def specimen(path, *, missing=None, marked=True, backend="motion", pause=False):
    features = {
        key: dict(
            dtype="float64",
            shape=[3],
            names=NAMES,
            units=["rad", "1", "rad"],
            role=role,
            required_axes=NAMES,
            validity_feature=key + ".valid",
        )
        for key, role in (("observation.state", "state"), ("action", "action"))
    }
    features.update(
        {
            key + ".valid": dict(dtype="bool", shape=[3], names=NAMES, role="validity")
            for key in ("observation.state", "action")
        }
    )
    output = OutputContract(
        algorithm="capture-structure/v2", time_source="FRAME_TIMESTAMP", features=features
    )
    cfg = McapProcessingConfig(
        collection_mode="JOINT_ONLY",
        time_source="STATE_LOG_TIME",
        state_topic=STATE,
        action_topic=REQUEST,
        state_joint_names=NAMES,
        action_joint_names=NAMES,
        state_joint_units=["rad", "1", "rad"],
        action_joint_units=["rad", "1", "rad"],
        semantic_output=output.model_dump(mode="json"),
    )
    snap = dict(
        source_format="MCAP",
        recording_id="test-run",
        schema_version="capture-recording-snapshot/v1",
        effective_adapter=dict(configuration=cfg.model_dump(mode="json")),
        output=output.model_dump(mode="json"),
    )
    snap["snapshot_sha256"] = digest(snap)
    info = dict(
        schema="hc-robot-api/v1",
        profile_id="robot",
        revision="rev",
        endpoints=dict(joint_states=STATE, commanded_joint_states=COMMAND, grip_targets=GRIPS),
        groups=dict(left_hand=dict(joint_names=["hand"])),
        joints=[
            dict(public_name=n, model_name=n + "_joint", scale=1.0, offset=0.0, unit="rad")
            for n in ("left", "right")
        ]
        + [dict(public_name="hand", unit="1")],
        recording=dict(
            state=dict(name_domain="public_name"),
            hands=["left_hand"],
            body=dict(
                joint_names=["left", "right"],
                model_names=["left_joint", "right_joint"],
                units=["rad", "rad"],
            ),
        ),
    )
    meta = dict(
        robot_api_schema=info["schema"],
        robot_api_revision=info["revision"],
        robot_api_info=json.dumps(info),
        profile_id="robot",
        recording_id="test-run",
        capture_snapshot=json.dumps(snap),
    )
    if backend == "v23":
        info["recording"]["state"]["name_domain"] = "model_name"
        info["endpoints"]["joint_states"] = "/status/motion/joint_states"
        meta.pop("robot_api_schema")
        meta.pop("robot_api_revision")
        meta.update(
            hc_capture_driver_backend="v23",
            hc_capture_driver_revision=info["revision"],
            robot_api_info=json.dumps(info),
        )
    if marked:
        meta[MOTION_CAPTURE_KEY] = MOTION_CAPTURE_VERSION
    with path.open("wb") as f:
        w = Writer(f)
        w._writer.add_metadata("hc_teleop.session", meta)
        schema = w.register_msgdef("sensor_msgs/msg/JointState", JOINT)
        for ms in range(0, 51, 10):
            if pause and ms in (10, 20, 30):
                continue

            def write(topic, offset, names, values, ms=ms):
                ns = BASE + (ms + offset) * 10**6
                w.write_message(
                    topic,
                    schema,
                    dict(
                        header=dict(stamp=dict(sec=3, nanosec=ns - BASE), frame_id=""),
                        name=names,
                        position=values,
                    ),
                    ns + 700000,
                    ns,
                )

            write(REQUEST, 0, NAMES, [99.0, 99.0, 99.0])
            write(COMMAND, 0, ["left"], [2.0])
            if missing != "right" or ms == 0:
                write(COMMAND, 1, ["right"], [4.0])
            if missing != "hand":
                write(GRIPS, 2, ["hand.state", "hand.action"], [0.0, 1.0])
            write(
                STATE,
                3,
                ["left", "right"] if backend == "motion" else ["left_joint", "right_joint"],
                [5.0, 6.0],
            )
        w.finish()
    return cfg, snap, output


def selected_values(path, topic):
    decoder = McapRos2DecoderProbe()
    with path.open("rb") as f:
        return [
            list(decoded(s, c, m, decoder).position)
            for s, c, m in make_reader(f).iter_messages(topics=[topic])
        ]


@pytest.mark.parametrize("backend", ["motion", "v23"])
def test_worker_uses_actual_commands_and_logical_hands_and_rebuilds_selection(tmp_path, backend):
    path = tmp_path / "raw.mcap"
    cfg, snapshot, output = specimen(path, backend=backend)
    original = hashlib.sha256(path.read_bytes()).hexdigest()
    work = tmp_path / "derived"
    _, evidence = prepare(path, work, cfg, preserve_source=True, capture_snapshot=snapshot)
    validate_mcap_output(output, cfg, evidence)
    receipt = evidence["selected_mcap"]
    selection = work / receipt["path"]
    raw = evidence["motion_capture"]["raw_timing"]
    assert raw["source"] == "original_mcap" and raw["axis_issues"] == []
    assert (
        raw["topics"][COMMAND]["log"]["count"] == 12 and raw["topics"][STATE]["log"]["count"] == 6
    )
    assert raw["topics"][COMMAND]["header"]["first_ns"] == BASE
    assert raw["topics"][COMMAND]["log"]["first_ns"] == BASE + 700000
    assert evidence["inventory"][REQUEST]["message_count"] == 6
    assert evidence["inventory"][COMMAND]["message_count"] == 12
    assert selected_values(selection, REQUEST) == [[4.0, 1.0, 2.0]] * 6
    assert selected_values(selection, STATE) == [[6.0, 0.0, 5.0]] * 6
    assert (
        receipt["source_sha256"] == original and receipt["source_size_bytes"] == path.stat().st_size
    )
    assert selected_values(path, REQUEST) == [[99.0, 99.0, 99.0]] * 6
    rebuild = tmp_path / "rebuilt.mcap"
    cooked = McapProcessingConfig.model_validate(evidence["config"])
    with motion_task_input(path, cooked, snapshot) as view:
        select_mcap(view, rebuild, cooked, metadata_output=receipt["format_metadata_output"])
    assert rebuild.read_bytes() == selection.read_bytes()
    assert hashlib.sha256(path.read_bytes()).hexdigest() == original


@pytest.mark.parametrize("missing", ["right", "hand"])
def test_worker_never_substitutes_candidate_or_feedback_for_missing_sources(tmp_path, missing):
    path = tmp_path / "raw.mcap"
    cfg, snapshot, _ = specimen(path, missing=missing)
    with pytest.raises(ValueError, match="Missing fresh Motion"):
        prepare(path, tmp_path / "out", cfg, capture_snapshot=snapshot)


def test_unmarked_skips_projection_and_marked_rejects_snapshot_mismatch(tmp_path):
    raw = tmp_path / "unmarked.mcap"
    cfg, snap, _ = specimen(raw, marked=False)
    with motion_task_input(raw, cfg, snap) as view:
        assert view == raw
    marked = tmp_path / "marked.mcap"
    cfg, snap, _ = specimen(marked)
    wrong = deepcopy(snap)
    wrong["recording_id"] = "other"
    with pytest.raises(ValueError, match="embedded snapshot"):
        prepare(marked, tmp_path / "out", cfg, capture_snapshot=wrong)


def test_raw_qc_finds_gap_between_state_frames_even_if_projected_rows_have_complete_actions(
    tmp_path,
):
    from types import SimpleNamespace

    from hc_data_platform.continuous_recordings.motion_source_timing import RawTaskTiming

    path = tmp_path / "pause.mcap"
    cfg, snapshot, _ = specimen(path, pause=True)
    work = tmp_path / "derived"
    _, evidence = prepare(path, work, cfg, capture_snapshot=snapshot)
    assert len(selected_values(work / evidence["selected_mcap"]["path"], REQUEST)) == 3
    timing = RawTaskTiming(path, snapshot)
    raw = timing.report()
    assert raw["topics"][COMMAND]["axes"]["left"]["max_gap_ns"] == 40_000_000
    assert raw["topics"][COMMAND]["log"]["count"] == 6
    assert raw["axis_issues"]
    profile = SimpleNamespace(joint_topic="measured", action=SimpleNamespace(topic="published"))
    sources = [obs.timestamp_ns for obs in timing.observations(profile) if obs.topic == "published"]
    assert sources == [
        BASE,
        BASE + 10**6,
        BASE + 40 * 10**6,
        BASE + 41 * 10**6,
        BASE + 50 * 10**6,
        BASE + 51 * 10**6,
    ]
    assert set(timing.offsets["/action"]) == {-3_000_000, -2_000_000, -1_000_000}
    with pytest.raises(ValueError, match="active|actual publications"):
        prepare(path, tmp_path / "filled", cfg, capture_snapshot=snapshot, fill_action_gaps=True)


def test_workbench_report_counts_raw_publications_not_aligned_frames(tmp_path):
    from contextlib import contextmanager
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from hc_data_platform.continuous_recordings.asset_models import (
        RecordingAssetRole,
        RecordingConfigurationV1,
    )
    from hc_data_platform.continuous_recordings.processing import ContinuousEpisodeProcessingService
    from hc_data_platform.lerobot_imports.mcap_original import ORIGINAL_PATH
    from hc_data_platform.quality.engine import QualityEngine
    from hc_data_platform.quality.models import QualityProfileV1
    from hc_data_platform.verification.ports import RegisteredDecoderProbe

    raw = tmp_path / "raw.mcap"
    cfg, snapshot, _ = specimen(raw, pause=True)
    work = tmp_path / "output"
    config, evidence = prepare(raw, work, cfg, capture_snapshot=snapshot, preserve_source=True)
    files = {
        "recording-config.json": RecordingAssetRole.RECORDING_CONFIG,
        "sensors/robot.mcap": RecordingAssetRole.SENSOR_DATA,
        "mcap-provenance.json": RecordingAssetRole.AUXILIARY,
        ORIGINAL_PATH: RecordingAssetRole.AUXILIARY,
    }
    paths = {name: raw if name == ORIGINAL_PATH else work / name for name in files}
    assets = [
        SimpleNamespace(
            asset_id=name,
            relative_path=name,
            role=role,
            content_sha256=hashlib.sha256(paths[name].read_bytes()).hexdigest(),
        )
        for name, role in files.items()
    ]

    @contextmanager
    def localized(request, *, roles, extra_paths=()):
        yield {
            a.asset_id: paths[a.relative_path]
            for a in assets
            if a.role in roles or a.relative_path in extra_paths
        }

    service = ContinuousEpisodeProcessingService.__new__(ContinuousEpisodeProcessingService)
    service._localized_assets = localized
    service._quality = QualityEngine()
    service._decoder = RegisteredDecoderProbe(
        {("json", "jsonschema"): lambda schema, v: json.loads(v)}
    )
    origin = evidence["source_origin_ns"]
    request = SimpleNamespace(
        assets=assets,
        recording_config=RecordingConfigurationV1.model_validate(config),
        storage_format="lance",
        capture_snapshot=snapshot,
        start_offset_ns=0,
        end_offset_ns=evidence["duration_ns"],
        quality_profile=QualityProfileV1(
            profile_id="task",
            required_topics=frozenset({"/humanoid/action"}),
            joint_topic="/humanoid/observation/state",
            action={"topic": "/humanoid/action"},
        ),
        projection=SimpleNamespace(
            source_sha256="b" * 64,
            started_at=datetime.fromtimestamp(origin / 1e9, timezone.utc),
            ended_at=datetime.fromtimestamp((origin + evidence["duration_ns"]) / 1e9, timezone.utc),
            rollout_id="test-rollout",
            recording_id="test-recording",
            episode_id="00",
        ),
    )
    report = service.inspect_quality(request, recording_quality=True)
    assert "HC_TASK_RAW_JOINT_COVERAGE" in report["finding_codes"]
    assert report["raw_task_sources"]["topics"][COMMAND]["header"]["count"] == 6
    assert report["raw_task_sources"]["topics"][STATE]["header"]["count"] == 3
    assert (
        report["raw_task_sources"]["source_sha256"] == hashlib.sha256(raw.read_bytes()).hexdigest()
    )
