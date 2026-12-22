"""Unit tests for export format table, transforms, HoloBrain heuristics, and X1 anchors."""

from __future__ import annotations

from functools import partial

import pytest

from hc_data_platform.continuous_recordings.joint_normalization import X1_CAMERAS
from hc_data_platform.data_formats.baselines import DEFAULT_ANCHOR_CAMERA
from hc_data_platform.episode_store import (
    collection_export,
    export_formats,
    x1_aligned,
)
from hc_data_platform.episode_store.capture import frame_policy
from hc_data_platform.episode_store.holobrain import schema as holobrain_schema


def _writer_identity(writer):
    if isinstance(writer, partial):
        return writer.func, dict(writer.keywords)
    return writer, {}


_DEF_TF = export_formats.DEFAULT_FRAME_FILTER_TRANSFORMS
_LEG_TF = export_formats.LEGACY_NON_COMPACT_FRAME_TRANSFORMS
_RAW_TF = export_formats.PRESERVE_RAW_TRANSFORMS
_HB16_TITLE = "HoloBrain（16维，双臂和夹爪）"
_HB16_V1 = "hc_tj_16dof_robo_orchard_0.1.0/v1"
_HB19_V1 = "hc_tj_19dof_robo_orchard_0.1.0/v1"


@pytest.mark.parametrize(
    ("archive", "expected"),
    [
        (
            "lerobot_collection_zip/1",
            ("lerobot", "LeRobot", True, export_formats.lerobot, {}, False,
             "lerobot/0.6.1", False, True, _DEF_TF),
        ),
        (
            "lerobot_collection_zip/2",
            ("lerobot", "LeRobot（历史完整包）", False, export_formats.committed_lerobot, {}, False,
             "lerobot/0.6.1", True, True, _DEF_TF),
        ),
        (
            "hc_lerobot_collection_zip/1",
            ("hc_lerobot", "LeRobot（原始 MCAP，HC 对齐）", False, export_formats.hc_lerobot,
             {"archive_version": 1}, True, "hc-raw-lerobot/1", True, False, _DEF_TF),
        ),
        (
            "hc_lerobot_collection_zip/2",
            ("hc_lerobot", "LeRobot（原始 MCAP，HC 对齐）", False, export_formats.hc_lerobot,
             {"archive_version": 2}, True, "hc-raw-lerobot/2", True, False, _DEF_TF),
        ),
        (
            "mcap_collection_zip/1",
            ("mcap", "MCAP（历史原话题）", False, export_formats.legacy_mcap, {}, True,
             "mcap/1", False, True, _RAW_TF),
        ),
        (
            "mcap_collection_zip/2",
            ("mcap", "MCAP（历史断段策略）", False, export_formats.legacy_selected_mcap, {}, False,
             "hc-selected-mcap/2", False, True, _LEG_TF),
        ),
        (
            "mcap_collection_zip/3",
            ("mcap", "MCAP", False, export_formats.mcap, {"split_annotations": False}, False,
             "hc-selected-mcap/2", False, True, _DEF_TF),
        ),
        (
            "mcap_collection_zip/4",
            ("mcap", "MCAP", False, export_formats.mcap, {}, False,
             "hc-selected-mcap/2", False, True, _DEF_TF),
        ),
        (
            "mcap_collection_zip/5",
            ("mcap", "MCAP", False, export_formats.mcap, {"committed_rows": True}, False,
             "hc-selected-mcap/3", False, True, _DEF_TF),
        ),
        (
            "mcap_collection_zip/6",
            ("mcap", "MCAP", False, export_formats.mcap,
             {"committed_rows": True, "upload_names": True}, False,
             "hc-selected-mcap/3", False, True, _DEF_TF),
        ),
        (
            "mcap_collection_zip/7",
            ("mcap", "MCAP", False, export_formats.mcap,
             {"committed_rows": True, "upload_names": True}, False,
             "hc-selected-mcap/3", False, True, _DEF_TF),
        ),
        (
            "mcap_collection_zip/8",
            ("mcap", "MCAP", False, export_formats.mcap,
             {"committed_rows": True, "upload_names": True, "legacy_sync": False}, False,
             "hc-selected-mcap/3", False, True, _DEF_TF),
        ),
        (
            "mcap_collection_zip/9",
            ("mcap", "MCAP", False, export_formats.mcap,
             {"committed_rows": True, "upload_names": True, "legacy_sync": False, "fast_png": True},
             False, "hc-selected-mcap/3", False, True, _DEF_TF),
        ),
        (
            "mcap_collection_zip/10",
            ("mcap", "MCAP", False, export_formats.mcap,
             {"committed_rows": True, "upload_names": True, "legacy_sync": False, "aligned_x1": True},
             False, "hc-x1-aligned-mcap/1", False, True, _DEF_TF),
        ),
        (
            "holobrain_collection_zip/1",
            ("holobrain", "HoloBrain（历史断段策略）", False, export_formats.legacy_holobrain, {},
             False, _HB19_V1, False, True, _LEG_TF),
        ),
        (
            "holobrain_collection_zip/2",
            ("holobrain", "HoloBrain（历史附加报告）", False, export_formats.holobrain,
             {"reference_layout": False, "split_annotations": False, "config_name": "19dof"},
             False, _HB19_V1, False, True, _DEF_TF),
        ),
        (
            "holobrain_collection_zip/3",
            ("holobrain", "HoloBrain", False, export_formats.holobrain,
             {"split_annotations": False, "config_name": "19dof"},
             False, _HB19_V1, True, True, _DEF_TF),
        ),
        (
            "holobrain_collection_zip/4",
            ("holobrain", "HoloBrain（19维，含腰部）", False, export_formats.holobrain,
             {"config_name": "19dof"}, False, _HB19_V1, True, True, _DEF_TF),
        ),
        (
            "holobrain_collection_zip/5",
            ("holobrain", _HB16_TITLE, False, export_formats.holobrain,
             {"config_name": "16dof"}, False, _HB16_V1, True, True, _DEF_TF),
        ),
        (
            "holobrain_collection_zip/6",
            ("holobrain", _HB16_TITLE, False, export_formats.holobrain,
             {"config_name": "16dof", "use_committed_actions": True},
             False, _HB16_V1, True, True, _DEF_TF),
        ),
        (
            "holobrain_collection_zip/7",
            ("holobrain", _HB16_TITLE, False, export_formats.holobrain,
             {"config_name": "16dof", "use_committed_actions": True, "legacy_sync": False},
             False, _HB16_V1, True, True, _DEF_TF),
        ),
        (
            "holobrain_collection_zip/8",
            ("holobrain", _HB16_TITLE, False, export_formats.holobrain,
             {"config_name": "16dof", "use_committed_actions": True,
              "legacy_sync": False, "single_arrow": True},
             False, _HB16_V1, True, True, _DEF_TF),
        ),
        (
            "holobrain_collection_zip/9",
            ("holobrain", _HB16_TITLE, False, export_formats.holobrain,
             {"config_name": "16dof", "use_committed_actions": True,
              "legacy_sync": False, "single_arrow": True, "include_conversion_report": False},
             False, "hc_tj_16dof_robo_orchard_0.1.0/v2", True, True, _DEF_TF),
        ),
    ],
)
def test_from_archive_legacy_table_preserves_exact_contracts(archive, expected) -> None:
    adapter = export_formats.from_archive(archive)
    (
        exp_name,
        exp_title,
        exp_homogeneous,
        exp_func,
        exp_kwargs,
        exp_originals,
        exp_reader,
        exp_standalone,
        exp_annotations,
        exp_transforms,
    ) = expected
    fn, kwargs = _writer_identity(adapter.writer)
    assert adapter.name == exp_name
    assert adapter.archive == archive
    assert adapter.title == exp_title
    assert adapter.homogeneous is exp_homogeneous
    assert fn is exp_func
    assert kwargs == exp_kwargs
    assert adapter.originals is exp_originals
    assert adapter.reader_version == exp_reader
    assert adapter.standalone_dataset is exp_standalone
    assert adapter.supports_annotations is exp_annotations
    assert adapter.transforms == exp_transforms


def test_current_formats_expose_explicit_default_transforms() -> None:
    by_id = {item["id"]: item for item in export_formats.formats()}
    assert set(by_id) == {"lerobot", "lerobot_rgbd", "mcap", "original", "holobrain"}

    for key in ("lerobot", "lerobot_rgbd"):
        assert by_id[key]["default_transforms"] == {
            "float_downcast": "float64->float32",
            "float_downcast_safe": False,
            "strip_hc_columns": True,
            "strip_diagnostic_columns": True,
            "drop_invalid_frames": True,
            "drop_excluded_frames": True,
            "frame_policy": frame_policy.PROCESSING_POLICY,
        }
    assert by_id["original"]["default_transforms"] == {
        "float_downcast": None,
        "float_downcast_safe": None,
        "strip_hc_columns": False,
        "strip_diagnostic_columns": False,
        "drop_invalid_frames": False,
        "drop_excluded_frames": False,
        "frame_policy": "preserve_raw_bytes/v1",
    }
    for key in ("mcap", "holobrain"):
        assert by_id[key]["default_transforms"] == {
            "float_downcast": None,
            "float_downcast_safe": None,
            "strip_hc_columns": False,
            "strip_diagnostic_columns": False,
            "drop_invalid_frames": True,
            "drop_excluded_frames": True,
            "frame_policy": frame_policy.PROCESSING_POLICY,
        }
    with pytest.raises(ValueError, match="unsupported export archive"):
        export_formats.from_archive("unknown_collection_zip/99")


def test_frame_policy_and_export_transform_summaries() -> None:
    assert frame_policy.DEFAULT_FRAME_POLICY_SUMMARY["drop_invalid_frames"] is True
    assert frame_policy.DEFAULT_FRAME_POLICY_SUMMARY["drop_excluded_frames"] is True
    assert frame_policy.describe_frame_policy(compact_invalid=True) == {
        "policy": frame_policy.PROCESSING_POLICY,
        "drop_invalid_frames": True,
        "drop_excluded_frames": True,
        "compact_invalid_segments": True,
        "preserve_source_timestamps": True,
    }
    non_compact = frame_policy.describe_frame_policy(compact_invalid=False)
    assert non_compact["policy"] == frame_policy.POLICY

    summary = collection_export.describe_export_transforms(
        clean_dataset=True,
        cast_float64_to_float32=True,
        compact_invalid=True,
    )
    assert summary == {
        "clean_dataset": True,
        "strip_hc_columns": True,
        "strip_diagnostic_columns": True,
        "float_downcast": "float64->float32",
        "float_downcast_safe": False,
        "frame_policy": frame_policy.describe_frame_policy(compact_invalid=True),
    }


def test_holobrain_explicit_axis_roles_override_legacy_pinyin_heuristics() -> None:
    assert "qg" in holobrain_schema.HC_TJ_LEGACY_PINYIN_EXCLUDED_TOKENS
    assert "ban" in holobrain_schema.HC_TJ_LEGACY_PINYIN_GRIPPER_TOKENS
    assert holobrain_schema._EXCLUDED_AXIS_TOKENS == holobrain_schema.HC_TJ_EXCLUDED_AXIS_TOKENS
    assert holobrain_schema._GRIPPER_AXIS_TOKENS == holobrain_schema.HC_TJ_GRIPPER_AXIS_TOKENS

    cfg = {
        "state_joint_names": ["qg_arm_1", "ban_elbow", "custom_extra"],
        "action_joint_names": ["qg_arm_1", "ban_elbow", "custom_extra"],
        "axis_roles": {
            "qg_arm_1": "right_arm",
            "ban_elbow": "left_arm",
            "custom_extra": "exclude",
        },
        "cameras": [
            {"camera_id": "front", "topic": "/cam/front/color", "kind": "rgb"},
            {"camera_id": "front_depth", "topic": "/cam/front/depth", "kind": "depth"},
        ],
        "metadata_sources": {
            "front.camera_info": "/cam/front/camera_info",
            "front.extrinsics": "/cam/front/extrinsics",
        },
    }
    spec = holobrain_schema.resolve_holobrain_spec(cfg)
    assert spec.joint_names == ("qg_arm_1", "ban_elbow")
    assert spec.config_name == "2dof"
    assert spec.anchor_camera == "front"

    bad_cfg = {**cfg, "axis_roles": {"qg_arm_1": "mystery_role"}}
    with pytest.raises(ValueError, match="HOLOBRAIN_AXIS_ROLE_INVALID"):
        holobrain_schema.resolve_holobrain_spec(bad_cfg)

    assert holobrain_schema._preferred_hand_fields(["position.ban_stroke"])[-1] == "ban_stroke"


def test_x1_aligned_anchor_camera_and_detect_errors() -> None:
    with pytest.raises(ValueError, match="X1_CAMERA_SPECS_EMPTY"):
        x1_aligned.detect_active_cameras({}, camera_specs={})

    with pytest.raises(ValueError, match="X1_ANCHOR_CAMERA_UNKNOWN"):
        x1_aligned.detect_active_cameras({}, camera_specs=X1_CAMERAS, anchor_camera="missing_cam")

    partial_head = {
        X1_CAMERAS[DEFAULT_ANCHOR_CAMERA]["color"]: 1,
    }
    with pytest.raises(ValueError, match="X1_CAMERA_STREAMS_INCOMPLETE: head missing="):
        x1_aligned.detect_active_cameras(partial_head, require_rgbd_metadata=True)

    assert (
        x1_aligned._resolve_anchor_camera(
            {
                "primary_camera": "/cam/wrist/rgb",
                "cameras": [
                    {"camera_id": "head", "topic": "/cam/head/rgb", "kind": "rgb"},
                    {"camera_id": "wrist", "topic": "/cam/wrist/rgb", "kind": "rgb"},
                ],
            },
            require_holobrain=False,
        )
        == "wrist"
    )
    with pytest.raises(ValueError, match="X1_ANCHOR_CAMERA_UNRESOLVED"):
        x1_aligned._resolve_anchor_camera(
            {
                "primary_camera": "/cam/nonexistent/rgb",
                "cameras": [{"camera_id": "head", "topic": "/cam/head/rgb", "kind": "rgb"}],
            },
            require_holobrain=False,
        )
    with pytest.raises(ValueError, match="HOLOBRAIN_PROFILE_MISMATCH"):
        x1_aligned._resolve_anchor_camera({}, require_holobrain=True)
