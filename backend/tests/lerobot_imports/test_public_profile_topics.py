"""Public LeRobot feature names must survive the internal topic namespace."""

import re

from hc_data_platform.lerobot_imports.feature_names import native_feature_topic
from hc_data_platform.lerobot_imports.profiles import profile_for_info
from hc_data_platform.publishing.feature_names import feature_names
from hc_data_platform.recording_fields import SCHEMA


def test_new_public_rgbd_uses_valid_topics_and_reversible_numeric_names():
    info = dict(
        robot_type="generic",
        fps=30,
        recording_field_schema=SCHEMA,
        features={
            "observation.state": dict(dtype="float32", shape=[2], names=["a", "b"]),
            "action": dict(dtype="float32", shape=[2], names=["a", "b"]),
            "observation.images.head": dict(dtype="video", shape=[480, 640, 3]),
            "observation.images.head_depth": dict(
                dtype="video", shape=[400, 640, 1], info={"is_depth_map": True}
            ),
            "source.timestamp_ns": dict(dtype="int64", shape=[1]),
        },
    )
    new = profile_for_info(info, preserve_features=True)
    assert all(re.fullmatch(r"/[A-Za-z0-9_./-]+", topic) for topic in new.topics)
    assert [c.feature_key for c in new.cameras] == [
        "observation.images.head",
        "observation.images.head_depth",
    ]
    mapping = feature_names(sorted(new.topics))
    assert mapping[new.cameras[0].topic] == "observation.images.head"
    assert mapping[new.cameras[1].topic] == "observation.images.head_depth"
    assert new.source_timestamp_topic == native_feature_topic("source.timestamp_ns")
    assert mapping[new.source_timestamp_topic] == "source.timestamp_ns"
    # Do not silently rewrite historical workflow topic identities.
    old = profile_for_info(info)
    assert old.cameras[0].topic == "observation.images.head"
    assert old.source_timestamp_topic == "source.timestamp_ns"


def test_profile_for_info_requires_explicit_non_empty_info_and_uses_v6_quality_engine():
    import pytest

    from hc_data_platform.lerobot_imports.profiles import quality_profile
    from hc_data_platform.quality.boundaries import EXTENDED_QUALITY_ENGINE_VERSION
    from hc_data_platform.quality.models import DEFAULT_INGEST_QUALITY_ENGINE_VERSION

    assert DEFAULT_INGEST_QUALITY_ENGINE_VERSION == EXTENDED_QUALITY_ENGINE_VERSION == "be06-qc/6"
    for missing in ({}, None):
        with pytest.raises(ValueError, match="LEROBOT_INFO_REQUIRED"):
            profile_for_info(missing)  # type: ignore[arg-type]

    g1 = profile_for_info({"robot_type": "unitree_g1"})
    assert g1.legacy_g1 is True
    assert g1.profile_id == "native-g1-v3"
    assert quality_profile(g1, 30).engine_version == "be06-qc/6"

    generic = profile_for_info(
        {
            "robot_type": "generic",
            "fps": 30,
            "features": {
                "observation.state": {"dtype": "float32", "shape": [1], "names": ["j0"]},
                "action": {"dtype": "float32", "shape": [1], "names": ["j0"]},
            },
        }
    )
    assert quality_profile(generic, 30).engine_version == "be06-qc/6"
