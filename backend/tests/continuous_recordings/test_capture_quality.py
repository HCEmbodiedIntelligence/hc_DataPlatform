from types import SimpleNamespace

import pytest

from hc_data_platform.continuous_recordings.capture_quality import aggregate


def test_qc_offsets_include_accepted_state_and_rejected_nearest_action(tmp_path):
    import json

    from mcap.writer import Writer

    from hc_data_platform.continuous_recordings.capture_quality import alignment_offsets

    path = tmp_path / "sensor.mcap"
    with path.open("wb") as file:
        writer = Writer(file)
        writer.start()
        schema = writer.register_schema("value", "jsonschema", b"{}")
        for topic, value in {
            "source.timestamp_ns": 1_000_000_000,
            "/observation/state": {"source_timestamp_ns": 998_000_000},
            "/action": {
                "source_timestamp_ns": None,
                "nearest_source_timestamp_ns": 950_000_000,
                "alignment_reference_timestamp_ns": 1_000_000_000,
            },
        }.items():
            channel = writer.register_channel(topic, "json", schema)
            writer.add_message(channel, 0, json.dumps(value).encode(), 0)
        writer.finish()
    assert alignment_offsets([path], 0, 100_000_000) == {
        "/action": [-50_000_000],
        "/observation/state": [-2_000_000],
    }


def profile():
    return SimpleNamespace(
        complete_step=SimpleNamespace(minimum_ratio_reject=0.8, minimum_ratio_risk=0.98),
        default_timing=SimpleNamespace(
            target_frequency_hz=30,
            maximum_consecutive_missing_reject=29,
            maximum_consecutive_missing_risk=2,
        ),
    )


def summary(missing, count=120):
    frames = {
        i * 10**9 // 30: {
            "valid": i not in missing,
            "reasons": ["missing_rgb"] if i in missing else [],
        }
        for i in range(count)
    }
    return aggregate(frames, 0, count * 10**9 // 30, profile())


def test_isolated_drops_warn_without_rejecting_the_recording():
    result = summary({49, 81})
    assert result["reject_codes"] == []
    assert result["invalid_rows"] == 2
    assert result["longest_invalid_run"] == 1
    assert result["training_policy"] == "drop_invalid_rows_preserve_source_time/v1"


def test_major_loss_and_long_interruptions_still_reject():
    assert "CAPTURE_VALID_RATIO_LOW" in summary(set(range(40)))["reject_codes"]
    assert "CAPTURE_INTERRUPTION_TOO_LONG" in summary(set(range(30)), 300)["reject_codes"]


def test_missing_evidence_is_not_a_success():
    with pytest.raises(ValueError, match="cover"):
        aggregate({}, 0, 10**9, profile())


def test_null_source_timestamp_is_an_invalid_alignment_not_an_exception():
    from hc_data_platform.alignment.engine import AlignmentEngine
    from hc_data_platform.alignment.models import AlignmentStrategy, TimedSampleV1

    value = AlignmentEngine._single(
        TimedSampleV1(timestamp_ns=12, value=None), 12, AlignmentStrategy.RECENT, 100
    )
    assert not value.valid and value.value is None
    assert value.source_timestamps_ns == (12,)


@pytest.mark.parametrize("age", [None, 50_000_001])
def test_one_camera_failure_warns_without_rejecting(age):
    frames = {i * 10**9 // 30: {"valid": True, "reasons": []} for i in range(120)}
    offset = 31 * 10**9 // 30
    target = 10**12 + offset
    evidence = {
        "target_time_ns": target,
        "source_timestamp_ns": None if age is None else target - age,
        "age_ns": age,
        "limit_ns": 50_000_000,
    }
    frames[offset] = {
        "source_frame": 31, "valid": False, "reasons": ["front:missing" if age is None else "front:stale"],
        "camera_failures": {"/camera/front": evidence},
    }
    result = aggregate(frames, 0, 4_000_000_000, profile())
    assert result["reject_codes"] == []
    assert "MCAP_CAMERA_FRAME_UNAVAILABLE" in result["warning_codes"]
    assert result["camera_failures"] == {
        "/camera/front": {"count": 1, "first": {**evidence, "offset_ns": offset, "source_frame": 31}}
    }


def test_sustained_camera_failure_rejects():
    frames = {i * 10**9 // 30: {"valid": True, "reasons": []} for i in range(120)}
    for i in range(10, 40):
        offset = i * 10**9 // 30
        frames[offset] = {
            "source_frame": i,
            "valid": False,
            "reasons": ["front:stale"],
            "camera_failures": {"/camera/front": {"target_time_ns": offset, "age_ns": 60_000_000}},
        }
    result = aggregate(frames, 0, 4_000_000_000, profile())
    assert "MCAP_CAMERA_FRAME_UNAVAILABLE" in result["reject_codes"]


def test_enabled_codes_gates_capture_availability():
    from hc_data_platform.quality.models import QualityCode
    gated = profile()
    gated.enabled_codes = (QualityCode.REQUIRED_TOPIC_MISSING,)
    frames = {
        i * 10**9 // 30: {
            "valid": i >= 40,
            "reasons": ["missing"] if i < 40 else [],
        }
        for i in range(120)
    }
    result = aggregate(frames, 0, 4_000_000_000, gated)
    assert result["reject_codes"] == []
    assert result["warning_codes"] == ["CAPTURE_ROWS_MASKED"]


def test_preserved_rgb_observations_populate_luma_and_fingerprint(tmp_path):
    import av
    import numpy as np
    from hc_data_platform.continuous_recordings.asset_models import CameraRecordingConfigV1
    from hc_data_platform.continuous_recordings.processing import ContinuousEpisodeProcessingService

    def make_video(filename: str, luma: int):
        path = tmp_path / filename
        with av.open(str(path), "w") as container:
            stream = container.add_stream("mpeg4", rate=30)
            stream.width, stream.height, stream.pix_fmt = 32, 32, "yuv420p"
            arr = np.full((32, 32, 3), luma, dtype=np.uint8)
            for idx in range(3):
                frame = av.VideoFrame.from_ndarray(arr, format="rgb24")
                frame.pts = idx
                for pkt in stream.encode(frame):
                    container.mux(pkt)
            for pkt in stream.encode():
                container.mux(pkt)
        return path

    rgb_path = make_video("rgb.mp4", 0)
    rgb_cam = CameraRecordingConfigV1(
        camera_id="head", topic="/head/rgb", fps=30, width=32, height=32,
        codec="mpeg4", clock_domain="ros", time_base_numerator=1, time_base_denominator=30,
    )
    findings = set()
    obs = list(ContinuousEpisodeProcessingService._preserved_video_observations(
        rgb_path, rgb_cam, [(0, 0), (1, 33_333_333), (2, 66_666_666)], 0, findings
    ))
    assert not findings
    assert len(obs) == 3
    assert all(item.luma_mean is not None and item.luma_mean < 5 and item.fingerprint for item in obs)
    assert len({item.fingerprint for item in obs}) == 1

    depth_cam = CameraRecordingConfigV1(
        camera_id="head_depth", topic="/head/depth", fps=30, width=32, height=32,
        codec="mpeg4", clock_domain="ros", time_base_numerator=1, time_base_denominator=30,
    )
    depth_obs = list(ContinuousEpisodeProcessingService._preserved_video_observations(
        rgb_path, depth_cam, [(0, 0), (1, 33_333_333), (2, 66_666_666)], 0, set()
    ))
    assert all(item.luma_mean is None and item.fingerprint is None for item in depth_obs)

def test_source_timing_risk_preserves_valid_capture_rows():
    first = {"age_ns": 60_000_000, "cache_age_ns": 20_000_000}
    frames = {
        i * 10**9 // 30: {"source_frame": i, "valid": True, "reasons": [],
                           "camera_source_diagnostics": {"/depth": first}}
        for i in range(3)
    }
    result = aggregate(frames, 0, 100_000_000, profile())
    assert result["valid_rows"] == 3
    assert result["invalid_offsets_ns"] == []
    assert result["reject_codes"] == []
    assert result["warning_codes"] == ["MCAP_CAMERA_SOURCE_TIMING_RISK"]
    assert result["camera_source_diagnostics"]["/depth"] == {
        "count": 3, "first": {**first, "offset_ns": 0, "source_frame": 0},
    }
