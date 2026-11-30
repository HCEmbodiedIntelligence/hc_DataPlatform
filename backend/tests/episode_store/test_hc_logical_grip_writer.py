import json

import numpy as np
import pyarrow.parquet as pq
import pytest

from hc_data_platform.hc_lerobot.dataset import write_dataset
from hc_data_platform.hc_lerobot.features import features_for


def manifest(episodes):
    keys = ["observation.state", "action"]
    axis, hand = "pinch_jaw", "center_hand"
    data = []
    for episode in episodes:
        rows = []
        for index, (state, action) in enumerate(episode):
            stamp = 1_000_000_000 + round(index * 1e9 / 30)
            row = dict(
                grid_time=index / 30,
                source_times=[index / 30] * 2,
                source_valid=[True] * 2,
                source_available=[True] * 2,
                source_age=[0.0] * 2,
                state_valid=[True, state is not None],
                action_valid=[True, action is not None],
            )
            row["values"] = {
                key: [float(index), value] for key, value in zip(keys, (state, action), strict=True)
            }
            row["observation.timestamp_ns"] = [stamp]
            row["observation.source_timestamp_ns"] = [stamp] * 2
            row["observation.state_time_ns"] = [stamp, stamp if state is not None else -1]
            row["action.source_time_ns"] = [stamp, stamp if action is not None else -1]
            rows.append(row)
        data.append(rows)
    return dict(
        episodes=data,
        fps=30,
        robot_type="test",
        task="fixture",
        dimensions={},
        source_keys=keys,
        source_topics={},
        source_frame_ids={},
        origin_log_time_ns=1_000_000_000,
        joint_names=["arm", axis],
        action_joint_names=["arm", axis],
        joint_units={key: ["rad", "1"] for key in keys},
        action_semantics="demo",
        action_axis_validity=True,
        state_axis_validity=True,
        sync_audit={},
        live_camera_keys=[],
        binary_hand_sources={key: {axis: "/logical-gripper"} for key in keys},
        binary_hand_groups=[hand],
        grip_contract_version=1,
        nullable_logical_grips=[axis],
    )


def test_numeric_writer_weights_only_real_logical_grips_across_episodes_and_sources(tmp_path):
    a = manifest([[(None, None), (None, None)], [(0.0, 1.0), (None, 1.0)]])
    b = manifest([[(1.0, 0.0), (None, None), (0.0, None)]])
    # A stale present float with a false mask must not enter training or statistics.
    a["episodes"][0][1]["values"]["action"][1] = 0.0
    a["episodes"][0][1]["action.source_time_ns"][1] = 91
    dst = tmp_path / "logical"
    info = write_dataset(dst, [(a, None), (b, None)])
    assert (info["total_episodes"], info["total_frames"]) == (3, 7)
    assert info["features"]["action"]["hc.hand_semantics"] == {"center_hand": "binary_grasp"}
    assert info["features"]["action"]["hc.grip_contract_version"] == 1
    assert (
        info["features"]["observation.state"]["hc.grip_state_semantics"]
        == "previous_command_target"
    )
    rows = [
        r for p in sorted((dst / "data").rglob("*.parquet")) for r in pq.read_table(p).to_pylist()
    ]
    assert np.isnan(rows[1]["action"][1]) and not rows[1]["action.valid"][1]
    assert rows[1]["action.source_time_ns"][1] == 91
    assert rows[4]["action"][1] == 0 and rows[4]["action.valid"][1]
    assert [r["frame_index"] for r in rows] == [0, 1, 0, 1, 0, 1, 2]
    meta = pq.read_table(next((dst / "meta/episodes").rglob("*.parquet"))).to_pylist()
    assert meta[0]["stats/action/mean"][1] == 0 and meta[0]["stats/action/std"][1] == 1
    assert meta[1]["stats/action/min"][1] == meta[1]["stats/action/max"][1] == 1.0
    stats = json.loads((dst / "meta/stats.json").read_text())
    for key, expectation in (("action", [1.0, 1.0, 0.0]), ("observation.state", [0.0, 1.0, 0.0])):
        assert stats[key]["count"] == [7]
        for field, func in (("mean", np.mean), ("std", np.std), ("min", np.min), ("max", np.max)):
            assert stats[key][field][1] == pytest.approx(func(expectation))
        assert stats[key]["q50"][1] == np.median(expectation)
    sync = json.loads((dst / "meta/teleop_sync.json").read_text())
    assert sync["logical_grip_valid_counts"] == {
        "observation.state": {"pinch_jaw": 3},
        "action": {"pinch_jaw": 3},
    }
    assert [
        r["logical_grip_valid_counts"]["observation.state"]["pinch_jaw"] for r in sync["recordings"]
    ] == [1, 2]


def test_legacy_grip_features_do_not_claim_logical_state():
    legacy = manifest([[(0.0, 0.0)]])
    for k in ("grip_contract_version", "nullable_logical_grips", "binary_hand_groups"):
        del legacy[k]
    features = features_for(legacy)
    assert "hc.grip_contract_version" not in features["action"]
    assert "hc.grip_state_semantics" not in features["observation.state"]


def test_valid_logical_grip_requires_a_real_bit_and_failure_is_atomic(tmp_path):
    data = manifest([[(None, 0.0)]])
    data["episodes"][0][0]["state_valid"][-1] = True
    with pytest.raises(ValueError, match="Invalid logical gripper bit marked valid"):
        write_dataset(tmp_path / "bad", [(data, None)])
    assert not (tmp_path / "bad").exists()
