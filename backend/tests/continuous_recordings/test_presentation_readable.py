from datetime import datetime, timezone

from hc_data_platform.continuous_recordings.presentation import (
    duration_seconds_from_ns,
    readable_source_display_name,
)


def test_duration_seconds_from_ns_handles_ns_and_timestamp_fallback():
    assert duration_seconds_from_ns(12_900_000_000) == 12.9
    assert duration_seconds_from_ns("5000000000") == 5.0
    assert duration_seconds_from_ns(0) is None
    start = datetime(2026, 12, 16, 2, 11, 48, tzinfo=timezone.utc)
    end = datetime(2026, 12, 16, 2, 12, 6, 760000, tzinfo=timezone.utc)
    assert duration_seconds_from_ns(None, started_at=start, ended_at=end) == 18.76


def test_readable_source_display_name_replaces_generic_raw_mcap():
    assert (
        readable_source_display_name("capture_bundle/teleop_20261203_161428/raw.mcap")
        == "teleop_20261203_161428"
    )
    assert readable_source_display_name("mcap/teleop_20261110_102952.mcap") == "teleop_20261110_102952.mcap"
    assert (
        readable_source_display_name(
            "raw.mcap",
            storage_prefix="oss://hc-x1-dataset/one_object/hc-datasets-20261203-161924.zip",
        )
        == "hc-datasets-20261203-161924.zip"
    )
    assert (
        readable_source_display_name(
            "raw.mcap",
            capture_started_at=datetime(2026, 12, 16, 2, 11, 48, tzinfo=timezone.utc),
        )
        == "录制 2026-12-16 10:11:48"
    )
