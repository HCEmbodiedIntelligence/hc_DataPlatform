import hashlib
import json

import pytest
from mcap.reader import make_reader
from mcap.writer import Writer
from mcap_ros2._dynamic import serialize_dynamic

from hc_data_platform.continuous_recordings.joint_normalization import JOINTS
from hc_data_platform.continuous_recordings.mcap_contracts import McapProcessingConfig
from hc_data_platform.continuous_recordings.mcap_native import decoded
from hc_data_platform.continuous_recordings.mcap_selection import select_mcap
from hc_data_platform.verification.ports import McapRos2DecoderProbe

from .test_mcap_v3 import JOINT
from .test_mcap_v4 import config


def rules(**updates):
    ops = [
        {"kind":"zero_joints", "enabled":True, "axes":updates.get("zero_joints", ["head_1", "head_2"])},
        {"kind":"action_from_state", "enabled":True, "axes":updates.get("action_from_state", list(JOINTS[7:])), "match":"at_or_after"},
        {"kind":"generate_action", "enabled":True, "source":"state"},
    ]
    return McapProcessingConfig.model_validate({**config().model_dump(),
        "postprocessing_rules": {"version":2, "rules":updates.get("rules", ops)}})


def record(path, actions, *, state_times=(100, 140)):
    encode = serialize_dynamic("sensor_msgs/msg/JointState", JOINT)["sensor_msgs/msg/JointState"]
    with path.open("wb") as stream:
        w = Writer(stream); w.start(profile="ros2")
        schema = w.register_schema("sensor_msgs/msg/JointState", "ros2msg", JOINT.encode())
        for topic, times in (("/observation/joint_states", state_times), ("/action/joint_states", actions)):
            c = w.register_channel(topic, "cdr", schema)
            for i,t in enumerate(times):
                stamp = 10**12 + t * 10**6
                names = list(reversed((*JOINTS, "head_2", "head_1")))
                action = topic.startswith("/action")
                values = [float("nan") if n.startswith("head") or (action and n == "leg_1")
                          else (2000 if action else 0) + t + JOINTS.index(n) for n in names]
                obj = {"name": names, "position": values, "velocity": [v+1 for v in values],
                       "effort": [v+2 for v in values],
                       "header": {"stamp": {"sec": stamp//10**9, "nanosec": stamp%10**9}, "frame_id": "body"}}
                w.add_message(c, stamp + (70 if action else 0)*10**6, encode(obj), stamp, i)
        w.finish()


@pytest.mark.parametrize("actions", [[101, 140], []])
def test_forward_match_and_constant_heads_preserve_training_contract(tmp_path, actions):
    raw, out = tmp_path/"raw.mcap", tmp_path/"derived.mcap"
    record(raw, actions)
    cfg = rules()
    before = hashlib.sha256(raw.read_bytes()).digest()
    summary = select_mcap(raw, out, cfg)["normalization"]
    assert hashlib.sha256(raw.read_bytes()).digest() == before
    assert cfg.layout("action")[0] == cfg.layout("state")[0] == JOINTS
    assert summary["replaced_action_messages"] == len(actions)
    assert summary["generated_action_messages"] == (0 if actions else 2)
    with out.open("rb") as stream:
        rows = list(make_reader(stream).iter_messages())
    assert len(rows) == 4
    for s,c,m in rows:
        v = decoded(s,c,m,McapRos2DecoderProbe())
        action = c.topic == cfg.action_topic and bool(actions)
        ms = v.header.stamp.nanosec//10**6
        assert m.log_time == 10**12 + (ms + (70 if action else 0))*10**6
        for offset, field in enumerate(("position", "velocity", "effort")):
            by_name = dict(zip(v.name, getattr(v, field), strict=True))
            assert by_name["head_1"] == by_name["head_2"] == 0
            for i,n in enumerate(JOINTS):
                base = (140 if i >= 7 else 2000 + ms) if action else ms
                assert by_name[n] == base + i + offset
    if actions:
        audit = json.loads(out.with_suffix(".audit.json").read_text())
        refs = [r["axes"]["leg_1"] for r in audit["messages"] if r["topic"] == cfg.action_topic]
        assert [ref["delta_ns"] for ref in refs] == [39_000_000, 0]


def test_no_following_state_reports_error(tmp_path):
    raw = tmp_path/"raw.mcap"
    record(raw, [141])
    with pytest.raises(ValueError, match="MCAP_FOLLOWING_STATE_UNAVAILABLE"):
        select_mcap(raw, tmp_path/"derived.mcap", rules())


def test_conflicting_rules_or_unknown_copy_axis_rejected():
    with pytest.raises(ValueError, match="disjoint"):
        rules(zero_joints=["leg_1"])
    with pytest.raises(ValueError, match="named action joints"):
        rules(action_from_state=["typo"])

def test_independent_selection_preserves_other_commands(tmp_path):
    from .test_mcap_v4 import fixture
    raw = fixture(tmp_path/"raw.mcap", [(110,list(JOINTS))], corrupt="nan")
    target = tmp_path/"selected.mcap"
    ops = [
        {"kind":"action_from_state","enabled":False,"axes":list(JOINTS[7:]),"match":"at_or_after"},
        {"kind":"fill_position","enabled":True,"missing_position_axes":None,"nan_position_axes":["leg_1"],"max_state_delta_ms":20},
    ]
    result = select_mcap(raw,target,rules(rules=ops))
    assert result["normalization"]["fallback_by_axis"] == {"leg_1":1}
    assert result["normalization"]["replaced_action_messages"] == 0
    with target.open("rb") as stream:
        row, = make_reader(stream).iter_messages(topics=["/action/joint_states"])
        action = decoded(*row,McapRos2DecoderProbe())
        assert list(action.name) == list(JOINTS)
        assert action.position[7] == pytest.approx(7.11)
        assert action.position[14] == pytest.approx(14.1)


@pytest.mark.parametrize("algorithm", ["capture-structure/v1", "capture-structure/v2"])
def test_new_scheme_with_independent_layout_runs_full_decoder(tmp_path, algorithm):
    from hc_data_platform.capture_schemes.internal.automatic import complete_adapters
    from hc_data_platform.continuous_recordings.mcap_native import prepare
    axes = ["mast", "tilt", "lift"]
    actions = ["lift", "mast"]
    cfg = config().model_dump(mode="json")
    output = cfg["semantic_output"]
    output.pop("normalization", None)
    output["algorithm"] = algorithm
    output["time_source"] = "FRAME_TIMESTAMP"
    for key,names in (("observation.state",axes),("action",actions)):
        output["features"][key].update(names=names,shape=[len(names)],units=["rad"]*len(names))
        output["features"][key].pop("required_axes",None)
    ops = [{"kind":"zero_joints","enabled":True,"axes":["tilt"]},
           {"kind":"action_from_state","enabled":True,"axes":["mast"],"match":"at_or_after"}]
    cfg.update(normalization=None,maximum_time_error_ms=output.get("validity_max_age_ms",50),joint_names=[],joint_units=[],state_topic="/rig/status",action_topic="/rig/action",
        state_joint_names=axes,state_joint_units=["rad"]*3,action_joint_names=actions,action_joint_units=["rad"]*2,
        postprocessing_rules={"version":2,"rules":ops})
    doc = complete_adapters({"input_mode":"AUTO","output":output,"adapters":[{"source_format":"MCAP","configuration":cfg}]})
    assert doc["adapters"][1]["configuration"]["postprocessing_rules"]["rules"] == ops
    assert doc["adapters"][2]["configuration"]["postprocessing_rules"]["rules"] == ops
    assert doc["adapters"][0]["postprocessing_rules"]["rules"] == ops
    from hc_data_platform.capture_schemes.models import SchemeDraft
    draft=SchemeDraft.model_validate({**doc,"name":"new test rig","expected_revision":0})
    saved=next(a.configuration for a in draft.adapters if a.source_format=="MCAP")
    assert set(saved.postprocessing_rules.active) == {"zero_joints","action_from_state"}
    raw = tmp_path/"rig.mcap"
    encode=serialize_dynamic("sensor_msgs/msg/JointState",JOINT)["sensor_msgs/msg/JointState"]
    with raw.open("wb") as stream:
        writer=Writer(stream); writer.start(profile="ros2")
        schema=writer.register_schema("sensor_msgs/msg/JointState","ros2msg",JOINT.encode())
        for topic,names,offset in (("/rig/status",axes,0),("/rig/action",actions,100)):
            c=writer.register_channel(topic,"cdr",schema)
            for i in range(8):
                ms=100+i*40-(5 if offset else 0)
                obj={"header":{"stamp":{"sec":1,"nanosec":ms*10**6},"frame_id":"world"},"name":names,
                     "position":[offset+i+j+1 for j in range(len(names))],"velocity":[],"effort":[]}
                writer.add_message(c, 10**12+ms*10**6, encode(obj), 10**12+ms*10**6,i)
        writer.finish()
    dest=tmp_path/"derived"
    _,evidence=prepare(raw,dest,McapProcessingConfig.model_validate(doc["adapters"][1]["configuration"]))
    assert evidence["output_features"]["action"]["names"] == actions
    assert evidence["output_features"]["observation.state"]["names"] == axes
    assert evidence["selected_mcap"]["normalization"]["replaced_action_messages"]==8
    with (dest/"source/selected.mcap").open("rb") as stream:
        for s,c,m in make_reader(stream).iter_messages():
            v=decoded(s,c,m,McapRos2DecoderProbe())
            positions=dict(zip(v.name,v.position,strict=True))
            assert positions["tilt"]==0
            if c.topic=="/rig/action":
                assert positions["mast"]==m.sequence+1
                assert positions["lift"]==m.sequence+101


def test_initial_fill_stops_at_first_command_even_if_delivery_is_late(tmp_path):
    raw, out = tmp_path / "raw.mcap", tmp_path / "selected.mcap"
    record(raw, [120, 140], state_times=[100, 110, 120, 130, 140])
    operations = [op.model_dump() for op in rules().postprocessing_rules.rules if op.kind != "generate_action"]
    cfg = rules(rules=[*operations, {"kind": "fill_initial_action", "enabled": True}])
    summary = select_mcap(raw, out, cfg)["normalization"]
    assert summary["initial_action_messages"] == summary["generated_action_messages"] == 2
    assert summary["replaced_action_messages"] == 2
    assert summary["first_recorded_action_time_ns"] == 10**12 + 120 * 10**6
    with out.open("rb") as stream:
        actions = [decoded(s, c, m, McapRos2DecoderProbe())
                   for s, c, m in make_reader(stream).iter_messages(topics=[cfg.action_topic])]
    assert [a.header.stamp.nanosec // 10**6 for a in actions] == [100, 110, 120, 140]
    assert [a.position[list(a.name).index(JOINTS[0])] for a in actions] == [100, 110, 2120, 2140]
    record(raw, [])
    with pytest.raises(ValueError, match="MCAP_SELECTED_SOURCE_MISSING"):
        select_mcap(raw, out, cfg)


@pytest.mark.parametrize("commands", [[140], [], [260]])
def test_missing_actions_use_next_aligned_state_and_terminal_current(tmp_path, commands):
    from hc_data_platform.continuous_recordings.mcap_native import prepare
    raw, dest = tmp_path / "recording.mcap", tmp_path / "derived"
    stamps = [100, 140, 180, 220, 260]
    record(raw, commands, state_times=stamps)
    ops = [op.model_dump() for op in rules().postprocessing_rules.rules if op.kind != "generate_action"]
    cfg = rules(rules=[*ops, {"kind": "fill_action_from_next_frame", "enabled": True}])
    _, evidence = prepare(raw, dest, cfg)
    with (dest / "sensors/robot.mcap").open("rb") as stream:
        rows = {}
        for _, ch, m in make_reader(stream).iter_messages():
            rows.setdefault(m.sequence, {})[ch.topic] = json.loads(m.data)
    assert len(rows) == len(stamps)
    for i, stamp in enumerate(stamps):
        action = rows[i]["/action"]
        if stamp in commands:
            assert "action_origin" not in action
            assert action["values"][0] == 2000 + stamp
        else:
            j = min(i + 1, len(stamps) - 1)
            state = rows[j]["/observation/state"]
            assert action["values"] == state["values"]
            assert action["source_timestamp_ns"] == state["source_timestamp_ns"]
            assert action["action_origin"] == ("terminal_state" if i == j else "next_frame_state")
            assert rows[i]["/metadata/source"]["action_fill"]["source_frame"] == j
    assert evidence["action_gap_fill"]["filled_frames"] == len(stamps) - len(commands)


def test_interior_gaps_reject_but_edge_runs_are_filled(tmp_path):
    from types import SimpleNamespace

    from hc_data_platform.continuous_recordings.capture_quality import (
        interior_action_gaps,
        summarize,
    )
    from hc_data_platform.continuous_recordings.mcap_native import prepare
    raw, dest = tmp_path / "raw.mcap", tmp_path / "derived"
    record(raw, [140, 260], state_times=[100, 140, 180, 220, 260, 300])
    ops = [op.model_dump() for op in rules().postprocessing_rules.rules if op.kind != "generate_action"]
    cfg = rules(rules=[*ops, {"kind": "fill_action_from_next_frame", "enabled": True}])
    _, evidence = prepare(raw, dest, cfg)
    path = dest / "sensors/robot.mcap"
    with path.open("rb") as stream:
        rows = [json.loads(m.data) for _, _, m in make_reader(stream).iter_messages(topics=["/action"])]
    assert evidence["action_gap_fill"]["filled_frames"] == 2
    assert [rows[i]["action_origin"] for i in (0, 5)] == ["next_frame_state", "terminal_state"]
    assert all(rows[i]["source_timestamp_ns"] is None and not any(rows[i]["validity"]) for i in (2, 3))
    profile = SimpleNamespace(default_timing=SimpleNamespace(target_frequency_hz=25,
        maximum_consecutive_missing_reject=10, maximum_consecutive_missing_risk=10),
        complete_step=SimpleNamespace(minimum_ratio_reject=0.1, minimum_ratio_risk=0.1))
    qc = summarize([path], 0, 240_000_000, profile, output=cfg.semantic_output, check_action_gaps=True)
    assert "MCAP_INTERIOR_ACTION_MISSING" in qc["reject_codes"]
    assert [gap["frame"] for gap in qc["interior_action_gaps"]] == [2, 3]
    assert [gap["frame"] for gap in interior_action_gaps([path], 120_000_000, 160_000_000)] == [3]


def test_cut_terminal_never_uses_state_outside_slice(tmp_path):
    from hc_data_platform.continuous_recordings.action_labels import window_messages
    from hc_data_platform.continuous_recordings.mcap_native import prepare
    raw, dest = tmp_path / "raw.mcap", tmp_path / "derived"
    record(raw, [140], state_times=[100, 140, 180, 220, 260])
    ops = [op.model_dump() for op in rules().postprocessing_rules.rules if op.kind != "generate_action"]
    cfg = rules(rules=[*ops, {"kind": "fill_action_from_next_frame", "enabled": True}])
    prepare(raw, dest, cfg)
    with (dest / "sensors/robot.mcap").open("rb") as stream:
        rows = {}
        for _, ch, m in window_messages(make_reader(stream).iter_messages(), 40_000_000, 81_000_000,
                                        cfg.model_dump(mode="json")):
            rows.setdefault(m.sequence, {})[ch.topic] = json.loads(m.data)
    assert set(rows) == {1, 2}
    assert "action_origin" not in rows[1]["/action"]
    assert rows[2]["/humanoid/action"]["values"] == rows[2]["/observation/state"]["values"]
    assert rows[2]["/metadata/source"]["action_fill"]["source_frame"] == 2
    assert rows[2]["/action"]["action_origin"] == "terminal_state"


@pytest.mark.parametrize("tail", [[143], [141, 142, 143], [141, 240]])
def test_only_contiguous_unmatched_tail_is_trimmed(tmp_path, tail):
    raw, out = tmp_path / "raw.mcap", tmp_path / "derived.mcap"
    record(raw, [101, 140, *tail])
    cfg = rules()
    selection = select_mcap(raw, out, cfg)
    assert selection["message_counts"][cfg.state_topic] == 2
    assert selection["message_counts"][cfg.action_topic] == 2
    with out.open("rb") as stream:
        assert [m.sequence for _, _, m in make_reader(stream).iter_messages(topics=[cfg.action_topic])] == [0, 1]
    summary = selection["normalization"]["action_tail"]
    assert summary["action_count"] == len(tail)
    assert summary["tail_delta_ns"] == (tail[-1] - 140) * 1_000_000
    drops = json.loads(out.with_suffix(".audit.json").read_text())["dropped"]
    assert [d["action_number"] for d in drops] == list(range(3, 3 + len(tail)))
    assert [d["capture_time_ns"] - d["last_state_capture_time_ns"] for d in drops] == [
        (t - 140) * 1_000_000 for t in tail
    ]


@pytest.mark.parametrize("actions", [[141, 142], [101, 143, 140]])
def test_nonfinal_unmatched_action_is_still_rejected(tmp_path, actions):
    raw = tmp_path / "raw.mcap"
    record(raw, actions)
    with pytest.raises(ValueError, match="MCAP_FOLLOWING_STATE_UNAVAILABLE"):
        select_mcap(raw, tmp_path / "derived.mcap", rules())


@pytest.mark.parametrize("offset_ns,accepted", [(0, True), (1, False)])
def test_tail_limit_is_inclusive_to_the_nanosecond(tmp_path, offset_ns, accepted):
    from .test_mcap_v4 import fixture
    raw = fixture(tmp_path / "raw.mcap", [(101, list(JOINTS)), (240, list(JOINTS))],
                  command_offset_ns=offset_ns)
    out = tmp_path / "selected.mcap"
    if accepted:
        selection = select_mcap(raw, out, rules())
        assert selection["normalization"]["action_tail"]["tail_delta_ns"] == 100_000_000
    else:
        with pytest.raises(ValueError, match="tail_delta_ns=100000001"):
            select_mcap(raw, out, rules())


def test_long_tail_requires_review_and_frozen_legacy_still_rebuilds(tmp_path):
    raw, out = tmp_path / "raw.mcap", tmp_path / "selected.mcap"
    record(raw, [101, 142, 241])
    with pytest.raises(ValueError, match=r"tail_actions=2 tail_delta_ns=101000000 limit_ns=100000000"):
        select_mcap(raw, out, rules())
    assert select_mcap(raw, out, rules(), legacy_tail=True)["message_counts"]["/action/joint_states"] == 1


@pytest.mark.parametrize("actions,states", [
    ([101, 150, 149], [100, 140]), ([102, 101, 143], [100, 140]),
    ([101, 143], [140, 100]), ([101, 143, 143], [100, 140]),
])
def test_tail_requires_monotone_capture_times(tmp_path, actions, states):
    raw = tmp_path / "raw.mcap"
    record(raw, actions, state_times=states)
    with pytest.raises(ValueError, match="MCAP_TIME_DISCONTINUITY"):
        select_mcap(raw, tmp_path / "selected.mcap", rules())


def test_final_left_action_uses_same_aligned_state_by_joint_name():
    from hc_data_platform.alignment.models import AlignedRowV1, AlignedValueV1
    from hc_data_platform.continuous_recordings.action_labels import (
        aligned_left_action,
        left_action_axes,
    )
    from hc_data_platform.data_formats.feature_names import native_feature_topic

    selected = {"kind": "action_from_state", "enabled": True, "axes": ["Joint1_L", "Joint2_L"]}
    state_names = ["Joint1_R", "Joint1_L", "Joint2_L"]
    action_names = list(reversed(state_names))
    spec = lambda names: {"names": names, "dtype": "float64"}
    snapshot = {
        "effective_adapter": {"configuration": {"postprocessing_rules": {"rules": [selected]}}},
        "output": {"features": {"observation.state": spec(state_names), "action": spec(action_names)}},
    }
    state_key, action_key = map(native_feature_topic, ("observation.state", "action"))
    def value(values, mask):
        return AlignedValueV1(value={"values": values, "validity": mask}, valid=True,
                              source_timestamps_ns=(10,), time_error_ns=0, strategy="nearest")
    row = AlignedRowV1(rollout_id="recording", step_index=3, timestamp_ns=10, sample_valid=True,
                        modalities={state_key: value([1., 2., 3.], [True, True, False]),
                                    action_key: value([4., 5., 6.], [True, True, True])})
    corrected = aligned_left_action(snapshot, row.modalities)(row)
    command = corrected.modalities[action_key].value
    assert command["values"] == [3., 2., 6.]
    assert command["validity"] == [False, True, True]
    assert command["source_origins"] == {
        name: {"source": "aligned_observation_state", "frame": 3} for name in selected["axes"]
    }
    assert row.modalities[action_key].value["values"] == [4., 5., 6.]
    selected["enabled"] = False
    assert left_action_axes(snapshot) == ()


def test_replay_v2_reads_physical_actions_and_v1_retains_future_state_dependency(tmp_path):
    from hc_data_platform.continuous_recordings.mcap_native import prepare
    from hc_data_platform.hc_lerobot.recording_time import (
        LEROBOT_RECORD_REPLAY,
        LEROBOT_RECORD_REPLAY_V1,
    )

    from .test_mcap_v4 import fixture

    cfg = rules().model_copy(update={"fps": 100})
    names = [*JOINTS, "head_1", "head_2"]
    raw = fixture(tmp_path / "raw.mcap", [(131, names), (100, names), (111, names)],
                  state_stamps=(100, 115, 140))
    outputs = {}
    for version in (LEROBOT_RECORD_REPLAY, LEROBOT_RECORD_REPLAY_V1):
        folder = tmp_path / version.rsplit("/", 1)[1]
        _, provenance = prepare(raw, folder, cfg, training_alignment=version)
        with (folder / "sensors/robot.mcap").open("rb") as stream:
            actions = [json.loads(m.data)["values"] for _, _, m in make_reader(stream).iter_messages(topics=["/action"])]
        with (folder / "sensors/robot.mcap").open("rb") as stream:
            sources = [json.loads(m.data) for _, _, m in make_reader(stream).iter_messages(topics=["/metadata/source"])]
        outputs[version] = actions, provenance, sources

    direct, physical, direct_sources = outputs[LEROBOT_RECORD_REPLAY]
    edited, historical, historical_sources = outputs[LEROBOT_RECORD_REPLAY_V1]
    assert all("physical_numeric_sources" not in source for source in historical_sources)
    traces = [source["physical_numeric_sources"] for source in direct_sources]
    assert [r["action"]["message_index"] for r in traces] == [4, 4, 5, 5, 3]
    assert [r["action"]["topic_index"] for r in traces] == [1, 1, 2, 2, 0]
    assert [r["action"]["sequence"] for r in traces] == [1, 1, 2, 2, 0]
    assert [r["observation.state"]["message_index"] for r in traces] == [0, 0, 1, 1, 2]
    assert [r["action"]["header_ns"] for r in traces] == [
        10**12 + t * 10**6 for t in (100, 100, 111, 111, 131)
    ]
    assert all(r["action"]["arrival_ns"] == r["action"]["header_ns"] + 5_000_000 for r in traces)
    assert [a[7] for a in direct] == [7.1, 7.1, 7.111, 7.111, 7.131]
    assert [a[7] for a in edited] == [7.1, 7.1, 7.115, 7.115, 7.14]
    assert physical["output_features"]["recorded.action.position"]["names"] == ["head_1", "head_2"]
    assert "training_joint_values" not in historical
    assert physical["training_joint_values"] == "recorded_positions_by_name/v1"
    assert physical["selected_mcap"]["sha256"] == historical["selected_mcap"]["sha256"]


def test_capture_bundle_and_mcap_replay_v3_apply_postprocessing_rules(tmp_path):
    import av
    import numpy as np

    from hc_data_platform.continuous_recordings.mcap_native import prepare
    from hc_data_platform.continuous_recordings.topic_video import prepare as prepare_bundle
    from hc_data_platform.hc_lerobot.recording_time import LEROBOT_RECORD_REPLAY_V3
    IMAGE = "std_msgs/Header header\nstring format\nuint8[] data"

    axes = ["Joint1_R", "Joint1_L", "JGJ_Joint", "QG_Joint"]
    cfg_dict = config().model_dump(mode="json")
    output = cfg_dict["semantic_output"]
    output.pop("normalization", None)
    output["algorithm"] = "capture-structure/v2"
    output["time_source"] = "RGB_LOG_TIME"
    output["metadata_features"] = []
    output["features"] = {
        "observation.state": {
            "dtype": "float64", "shape": [4], "names": axes, "units": ["rad"] * 4,
            "role": "state", "required": True, "missing": "presence_and_validity",
            "validity_feature": None, "required_axes": None, "media": {},
        },
        "action": {
            "dtype": "float64", "shape": [4], "names": axes, "units": ["rad"] * 4,
            "role": "action", "required": True, "missing": "presence_and_validity",
            "validity_feature": None, "required_axes": None, "media": {},
        },
        "observation.images.head": {
            "dtype": "video", "shape": [24, 32, 3], "names": ["height", "width", "channels"], "units": [],
            "role": "rgb", "required": True, "missing": "presence_and_validity",
            "validity_feature": None, "required_axes": None, "media": {},
        },
    }
    ops = [
        {"kind": "zero_joints", "enabled": True, "axes": ["QG_Joint"]},
        {"kind": "action_from_state", "enabled": True, "axes": ["Joint1_L"], "match": "at_or_after"},
        {"kind": "fill_position", "enabled": True, "missing_position_axes": [], "nan_position_axes": ["JGJ_Joint"], "max_state_delta_ms": 50.0},
    ]
    cfg_dict.update(
        normalization=None,
        collection_mode="RGB",
        time_source="RGB_LOG_TIME",
        primary_camera="/observation/cameras/head/color/compressed",
        cameras=[{"camera_id": "head", "topic": "/observation/cameras/head/color/compressed",
                  "message_type": "sensor_msgs/msg/CompressedImage", "kind": "rgb", "required": True}],
        numeric_sources={},
        metadata_sources={},
        joint_names=axes, joint_units=["rad"] * 4,
        state_joint_names=axes, state_joint_units=["rad"] * 4,
        action_joint_names=axes, action_joint_units=["rad"] * 4,
        state_topic="/observation/joint_states", action_topic="/action/joint_states",
        semantic_output=output,
        postprocessing_rules={"version": 2, "rules": ops},
        fps=30,
    )
    cfg = McapProcessingConfig.model_validate(cfg_dict)

    # Build a hc-topic-video/v1 bundle with NaN on JGJ_Joint in /action/joint_states
    bundle_root = tmp_path / "bundle"
    (bundle_root / "videos").mkdir(parents=True)
    mp4_path = bundle_root / "videos/head.mp4"
    with av.open(str(mp4_path), mode="w") as container:
        stream = container.add_stream("h264", rate=30)
        stream.width, stream.height, stream.pix_fmt = 32, 24, "yuv420p"
        for i in range(6):
            frame = av.VideoFrame.from_ndarray(np.full((24, 32, 3), 40 + i * 10, dtype=np.uint8), format="rgb24")
            for pkt in stream.encode(frame):
                container.mux(pkt)
        for pkt in stream.encode():
            container.mux(pkt)
    session = {
        "schema_version": "hc-topic-video/v1",
        "videos": [{"topic": "/observation/cameras/head/color/compressed", "path": "videos/head.mp4",
                    "kind": "rgb", "codec": "h264", "pix_fmt": "yuv420p", "frame_count": 6}],
    }
    (bundle_root / "session.json").write_text(json.dumps(session))
    (bundle_root / "manifest.json").write_text(json.dumps({"committed": []}))

    encode_js = serialize_dynamic("sensor_msgs/msg/JointState", JOINT)["sensor_msgs/msg/JointState"]
    raw_mcap = bundle_root / "raw.mcap"
    origin = 1_790_000_000_000_000_000
    with raw_mcap.open("wb") as stream:
        writer = Writer(stream)
        writer.start(profile="ros2")
        s_js = writer.register_schema("sensor_msgs/msg/JointState", "ros2msg", JOINT.encode())
        s_img = writer.register_schema("sensor_msgs/msg/CompressedImage", "ros2msg", IMAGE.encode())
        c_cam = writer.register_channel("/observation/cameras/head/color/compressed", "hc-topic-video/v1", s_img)
        c_st = writer.register_channel("/observation/joint_states", "cdr", s_js)
        c_act = writer.register_channel("/action/joint_states", "cdr", s_js)
        for i in range(6):
            t = origin + round(i * 1_000_000_000 / 30)
            stamp = {"sec": t // 1_000_000_000, "nanosec": t % 1_000_000_000}
            writer.add_message(c_cam, t, json.dumps({
                "video_path": "videos/head.mp4", "frame_index": i, "width": 32, "height": 24,
                "kind": "rgb", "header": {"stamp": stamp, "frame_id": "eye"},
            }).encode(), t, i)
            writer.add_message(c_st, t, encode_js({
                "header": {"stamp": stamp, "frame_id": "base"},
                "name": axes,
                "position": [0.1 + i, 0.2 + i, -0.45, 0.99],
                "velocity": [], "effort": [],
            }), t, i)
            writer.add_message(c_act, t, encode_js({
                "header": {"stamp": stamp, "frame_id": "base"},
                "name": axes,
                "position": [1.1 + i, 9.9, float("nan"), 0.88],
                "velocity": [], "effort": [],
            }), t, i)
        writer.finish()

    snapshot = {
        "schema_version": "capture-recording-snapshot/v1",
        "organization_id": "01", "project_id": "01", "region_code": "global",
        "collection_task_id": "t1", "dataset_id": "d1", "robot_id": "r1",
        "recording_id": "rec1", "plan_revision": 1,
        "scheme": {"scheme_id": "s1", "version": 1, "content_sha256": "0" * 64},
        "source_format": "CAPTURE_BUNDLE",
        "effective_adapter": {"source_format": "CAPTURE_BUNDLE", "parser_version": "capture-bundle/1",
                              "configuration": cfg.model_dump(mode="json")},
        "output": output,
        "output_contract_sha256": "0" * 64,
        "quality_policy": {},
    }
    bundle_dst = tmp_path / "bundle_out"
    prepare_bundle(bundle_root, bundle_dst, {}, snapshot)
    with (bundle_dst / "sensors/robot.mcap").open("rb") as stream:
        states = [json.loads(m.data)["values"] for _, _, m in make_reader(stream).iter_messages(topics=["/observation/state"])]
    with (bundle_dst / "sensors/robot.mcap").open("rb") as stream:
        actions = [json.loads(m.data)["values"] for _, _, m in make_reader(stream).iter_messages(topics=["/action"])]
    assert len(actions) == 6
    for s_row, a_row in zip(states, actions, strict=True):
        assert s_row[3] == 0.0  # zero_joints on state
        assert a_row[3] == 0.0  # zero_joints on action
        assert a_row[1] == pytest.approx(s_row[1])  # Joint1_L action_from_state
        assert a_row[2] == pytest.approx(-0.45)  # JGJ_Joint NaN filled from state
        assert a_row[0] > 1.0  # Joint1_R kept raw action

    # Also test standalone MCAP under lerobot-record-replay/3
    from hc_data_platform.continuous_recordings.topic_video import restore
    decoded_mcap = restore(bundle_root, tmp_path / "decoded.mcap")
    mcap_dst = tmp_path / "mcap_out"
    _, mcap_prov = prepare(decoded_mcap, mcap_dst, cfg, training_alignment=LEROBOT_RECORD_REPLAY_V3)
    assert mcap_prov["action_origin"] == "sent_with_state_replacement"


def test_lerobot_v3_applies_postprocessing_rules(tmp_path):
    import math

    import pyarrow as pa
    import pyarrow.parquet as pq

    from hc_data_platform.capture_schemes.internal.contracts import compare_lerobot
    from hc_data_platform.capture_schemes.models import OutputContract
    from hc_data_platform.lerobot_imports.reader import read_episode

    root = tmp_path / "lerobot_ds"
    (root / "data/chunk-000").mkdir(parents=True)
    (root / "meta/episodes/chunk-000").mkdir(parents=True)
    axes = ["j_r", "j_l", "j_zero", "j_nan"]
    info = {
        "codebase_version": "v3.0",
        "fps": 10,
        "total_episodes": 1,
        "total_frames": 4,
        "total_tasks": 1,
        "data_path": "data/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet",
        "video_path": "videos/{video_key}/chunk-{chunk_index:03d}/file-{file_index:03d}.mp4",
        "features": {
            "observation.state": {"dtype": "float64", "shape": [4], "names": axes, "units": ["rad"] * 4},
            "action": {"dtype": "float64", "shape": [4], "names": axes, "units": ["rad"] * 4},
            "action.hand.left": {"dtype": "float64", "shape": [1], "names": ["gripper"], "units": ["command"]},
            "timestamp": {"dtype": "float64", "shape": [1], "names": None},
            "frame_index": {"dtype": "int64", "shape": [1], "names": None},
            "episode_index": {"dtype": "int64", "shape": [1], "names": None},
            "index": {"dtype": "int64", "shape": [1], "names": None},
            "task_index": {"dtype": "int64", "shape": [1], "names": None},
        },
    }
    (root / "meta/info.json").write_text(json.dumps(info))
    pq.write_table(pa.table({"task_index": [0], "task": ["test"]}), root / "meta/tasks.parquet")
    pq.write_table(
        pa.table({
            "episode_index": [0], "length": [4],
            "dataset_from_index": [0], "dataset_to_index": [4],
            "data/chunk_index": [0], "data/file_index": [0],
            "tasks": [["test"]],
        }),
        root / "meta/episodes/chunk-000/file-000.parquet",
    )
    pq.write_table(
        pa.table({
            "episode_index": [0, 0, 0, 0],
            "frame_index": [0, 1, 2, 3],
            "index": [0, 1, 2, 3],
            "task_index": [0, 0, 0, 0],
            "timestamp": [0.0, 0.1, 0.2, 0.3],
            "observation.state": [
                [0.1, 0.5, 9.0, 0.4],
                [0.2, 0.6, 9.0, 0.4],
                [0.3, 0.7, 9.0, 0.4],
                [0.4, 0.8, 9.0, 0.4],
            ],
            "action": [
                [1.1, 9.9, 8.8, math.nan],
                [math.nan, 9.9, 8.8, math.nan],
                [1.3, 9.9, 8.8, math.nan],
                [1.4, 9.9, 8.8, math.nan],
            ],
            "action.hand.left": [[0.25], [math.nan], [0.75], [math.nan]],
        }),
        root / "data/chunk-000/file-000.parquet",
    )

    rules_doc = {
        "version": 2,
        "rules": [
            {"kind": "zero_joints", "enabled": True, "axes": ["j_zero"]},
            {"kind": "action_from_state", "enabled": True, "axes": ["j_l"], "match": "at_or_after"},
            {"kind": "fill_position", "enabled": True, "missing_position_axes": [], "nan_position_axes": ["j_nan"], "max_state_delta_ms": 50.0},
            {"kind": "interpolate_short_gaps", "enabled": True},
            {"kind": "forward_fill_hands", "enabled": True},
        ],
    }
    output_doc = {
        "algorithm": "capture-structure/v2",
        "time_source": "FRAME_TIMESTAMP",
        "features": {
            "observation.state": {"dtype": "float64", "shape": [4], "names": axes, "units": ["rad"] * 4, "role": "state", "required": True, "missing": "presence_and_validity"},
            "action": {"dtype": "float64", "shape": [4], "names": axes, "units": ["rad"] * 4, "role": "action", "required": True, "missing": "presence_and_validity"},
            "action.hand.left": {"dtype": "float64", "shape": [1], "names": ["gripper"], "units": ["command"], "role": "numeric", "required": True, "missing": "presence_and_validity"},
        },
    }
    adapter = {"source_format": "LEROBOT_V3", "parser_version": "lerobot-v3/1", "codebase_version": "v3.0",
               "feature_sources": {}, "postprocessing_rules": rules_doc}
    _, _, episode = read_episode(root, 0, preserve_features=True,
                                 capture_snapshot={"output": output_doc, "effective_adapter": adapter})
    assert [s[2] for s in episode.joints] == [0.0, 0.0, 0.0, 0.0]
    assert [a[2] for a in episode.target_joints] == [0.0, 0.0, 0.0, 0.0]
    assert [a[1] for a in episode.target_joints] == pytest.approx([0.5, 0.6, 0.7, 0.8])
    assert [a[3] for a in episode.target_joints] == pytest.approx([0.4, 0.4, 0.4, 0.4])
    assert episode.target_joints[1][0] == pytest.approx(1.2)  # interpolated short gap
    assert episode.extra_values["action.hand.left"] == ([0.25], [0.25], [0.75], [0.75])

    # Also test generate_action when source LeRobot has no action column
    no_act_root = tmp_path / "lerobot_no_act"
    (no_act_root / "data/chunk-000").mkdir(parents=True)
    (no_act_root / "meta/episodes/chunk-000").mkdir(parents=True)
    info2 = {**info, "features": {k: v for k, v in info["features"].items() if k not in ("action", "action.hand.left")}}
    (no_act_root / "meta/info.json").write_text(json.dumps(info2))
    pq.write_table(pa.table({"task_index": [0], "task": ["test"]}), no_act_root / "meta/tasks.parquet")
    pq.write_table(
        pa.table({
            "episode_index": [0], "length": [4],
            "dataset_from_index": [0], "dataset_to_index": [4],
            "data/chunk_index": [0], "data/file_index": [0],
            "tasks": [["test"]],
        }),
        no_act_root / "meta/episodes/chunk-000/file-000.parquet",
    )
    pq.write_table(
        pa.table({
            "episode_index": [0, 0, 0, 0], "frame_index": [0, 1, 2, 3],
            "index": [0, 1, 2, 3], "task_index": [0, 0, 0, 0],
            "timestamp": [0.0, 0.1, 0.2, 0.3],
            "observation.state": [[0.1, 0.5, 9.0, 0.4]] * 4,
        }),
        no_act_root / "data/chunk-000/file-000.parquet",
    )
    gen_adapter = {"source_format": "LEROBOT_V3", "parser_version": "lerobot-v3/1", "codebase_version": "v3.0",
                   "feature_sources": {}, "postprocessing_rules": {"version": 2, "rules": [{"kind": "generate_action", "enabled": True, "source": "state"}]}}
    gen_out = {**output_doc, "features": {k: v for k, v in output_doc["features"].items() if k != "action.hand.left"}}
    cmp = compare_lerobot(OutputContract.model_validate(gen_out), gen_adapter, info2)
    assert cmp["differences"] == []
    _, _, gen_ep = read_episode(no_act_root, 0, preserve_features=True,
                                capture_snapshot={"output": gen_out, "effective_adapter": gen_adapter})
    assert gen_ep.target_joints == ((0.1, 0.5, 9.0, 0.4),) * 4



def _explicit_multi_adapter_scheme_doc(*, bundle_rules=None, lerobot_rules=None):
    from copy import deepcopy

    from hc_data_platform.capture_schemes.internal.automatic import complete_adapters

    axes = ["Joint1_R", "Joint1_L"]
    cfg = config().model_dump(mode="json")
    output = deepcopy(cfg["semantic_output"])
    output.pop("normalization", None)
    output["algorithm"] = "capture-structure/v2"
    output["time_source"] = "RGB_LOG_TIME"
    for key in ("observation.state", "action"):
        output["features"][key].update(names=axes, shape=[2], units=["rad", "rad"])
        output["features"][key].pop("required_axes", None)
    mcap_rules = {
        "version": 2,
        "rules": [{"kind": "action_from_state", "enabled": True, "axes": ["Joint1_L"], "match": "at_or_after"}],
    }
    cfg.update(
        normalization=None,
        maximum_time_error_ms=output.get("validity_max_age_ms", 50),
        joint_names=[],
        joint_units=[],
        state_topic="/observation/joint_states",
        action_topic="/action/joint_states",
        state_joint_names=axes,
        state_joint_units=["rad", "rad"],
        action_joint_names=axes,
        action_joint_units=["rad", "rad"],
        postprocessing_rules=mcap_rules,
    )
    base = complete_adapters({"input_mode": "AUTO", "output": output, "adapters": [{"source_format": "MCAP", "configuration": cfg}]})
    base["input_mode"] = "EXPLICIT"
    for adapter in base["adapters"]:
        if adapter["source_format"] == "MCAP":
            adapter["parser_version"] = "native-mcap-recording/3"
        elif adapter["source_format"] == "CAPTURE_BUNDLE":
            if bundle_rules is None:
                adapter["configuration"].pop("postprocessing_rules", None)
            else:
                adapter["configuration"]["postprocessing_rules"] = bundle_rules
        elif adapter["source_format"] == "LEROBOT_V3":
            if lerobot_rules is None:
                adapter.pop("postprocessing_rules", None)
            else:
                adapter["postprocessing_rules"] = lerobot_rules
    return base, mcap_rules


def test_explicit_scheme_unifies_v2_postprocessing_rules_across_all_adapters():
    from pydantic import ValidationError

    from hc_data_platform.capture_schemes.models import SchemeDraft

    doc, expected_rules = _explicit_multi_adapter_scheme_doc()
    draft = SchemeDraft.model_validate({**doc, "name": "x1l explicit test", "expected_revision": 0})
    dumped = draft.model_dump(mode="json")
    by_fmt = {a["source_format"]: a for a in dumped["adapters"]}
    assert by_fmt["MCAP"]["configuration"]["postprocessing_rules"] == expected_rules
    assert by_fmt["CAPTURE_BUNDLE"]["configuration"]["postprocessing_rules"] == expected_rules
    assert by_fmt["LEROBOT_V3"]["postprocessing_rules"] == expected_rules

    conflicting = {
        "version": 2,
        "rules": [{"kind": "zero_joints", "enabled": True, "axes": ["Joint1_R"]}],
    }
    bad_doc, _ = _explicit_multi_adapter_scheme_doc(bundle_rules=conflicting)
    with pytest.raises(ValidationError):
        SchemeDraft.model_validate({**bad_doc, "name": "conflicting rules", "expected_revision": 0})


def test_effective_adapter_applies_scheme_postprocessing_rules_to_all_formats_even_for_existing_v4_scheme():
    from hc_data_platform.capture_schemes.internal.contracts import effective_adapter
    from hc_data_platform.capture_schemes.models import DeviceMapping

    doc, expected_rules = _explicit_multi_adapter_scheme_doc()
    mcap_eff = effective_adapter(doc, "MCAP", DeviceMapping())
    bundle_eff = effective_adapter(doc, "CAPTURE_BUNDLE", DeviceMapping())
    lerobot_eff = effective_adapter(doc, "LEROBOT_V3", DeviceMapping())
    assert mcap_eff["configuration"]["postprocessing_rules"] == expected_rules
    assert bundle_eff["configuration"]["postprocessing_rules"] == expected_rules
    assert lerobot_eff["postprocessing_rules"] == expected_rules


def test_unifying_zero_joints_with_extra_ros_axes_allows_lerobot_adapter():
    from hc_data_platform.capture_schemes.models import CaptureDraftDefinition, SchemeDraft

    doc, expected_rules = _explicit_multi_adapter_scheme_doc()
    rules_with_extra_zero = {
        "version": 2,
        "rules": [
            {"kind": "zero_joints", "enabled": True, "axes": ["head_1", "head_2"]},
            *expected_rules["rules"],
        ],
    }
    for adapter in doc["adapters"]:
        if adapter["source_format"] == "MCAP":
            adapter["configuration"]["postprocessing_rules"] = rules_with_extra_zero
        elif adapter["source_format"] == "CAPTURE_BUNDLE":
            adapter["configuration"]["postprocessing_rules"] = rules_with_extra_zero

    draft_def = CaptureDraftDefinition.model_validate({**doc, "name": "extra zero joints"})
    scheme_draft = SchemeDraft.model_validate({**doc, "name": "extra zero joints", "expected_revision": 0})
    for validated in (draft_def, scheme_draft):
        dumped = validated.model_dump(mode="json")
        by_fmt = {a["source_format"]: a for a in dumped["adapters"]}
        assert by_fmt["MCAP"]["configuration"]["postprocessing_rules"] == rules_with_extra_zero
        assert by_fmt["CAPTURE_BUNDLE"]["configuration"]["postprocessing_rules"] == rules_with_extra_zero
        assert by_fmt["LEROBOT_V3"]["postprocessing_rules"] == rules_with_extra_zero
