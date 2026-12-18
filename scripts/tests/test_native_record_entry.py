"""End-to-end native-entry checks for the offline OpenArm recording experiment."""

import base64
import io
import json
import traceback
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from mcap.writer import Writer
from PIL import Image
from scripts.openarm_eval import record_openarm_mcap_reference as reference

ENTRY_NS = 1_700_000_000_000_000_000
MS = 1_000_000


def write_source(path, first_pair_offset_ms):
    """Supply a warm motor bus, two image pairs, and hands that arrive after entry."""
    with path.open("wb") as stream:
        writer = Writer(stream)
        writer.start()
        schema = writer.register_schema("fixture", "jsonschema", b"{}")
        channels = {kind: writer.register_channel(topic, "json", schema)
                    for kind, topic in reference.TOPICS.items()}

        def send(kind, offset_ms, payload, sequence=0):
            at = ENTRY_NS + offset_ms * MS
            payload["header"] = {"frame_id": "eye", "stamp": {"sec": at // 10**9, "nanosec": at % 10**9}}
            writer.add_message(channels[kind], at, json.dumps(payload).encode(), at, sequence)

        for kind, position in (("state", 10.0), ("action", 20.0)):
            send(kind, -2, {"name": ["joint"], "position": [position]})
        for index, offset in enumerate((first_pair_offset_ms, 70)):
            for kind, pixels in (("rgb", np.full((24, 32, 3), 10 + index, np.uint8)),
                                 ("depth", np.full((24, 32), 1000 + index, np.uint16))):
                encoded = io.BytesIO()
                Image.fromarray(pixels).save(encoded, format="PNG")
                send(kind, offset, {"data_base64": base64.b64encode(encoded.getvalue()).decode()}, index)
        for kind in ("left_hand", "right_hand"):
            send(kind, 50, {"name": ["finger"], "position": [1.0]})
        writer.finish()


def run_recording(tmp_path, first_pair_offset_ms):
    raw = tmp_path / "source.mcap"
    write_source(raw, first_pair_offset_ms)
    output = tmp_path / "recording"
    reference.record(SimpleNamespace(raw=raw, output=output, fps=30, frameset="paired", media="image",
                                     start_policy="native", start_ns=ENTRY_NS, offset_ns=0, no_hands=False))
    return output


def test_cold_camera_fails_at_first_native_observation(tmp_path):
    with pytest.raises(RuntimeError) as exc:
        run_recording(tmp_path, first_pair_offset_ms=10)

    stack = {(Path(frame.filename).name, frame.name) for frame in traceback.extract_tb(exc.value.__traceback__)}
    assert ("lerobot_record.py", "record_loop") in stack
    assert ("openarm_follower.py", "get_observation") in stack
    assert ("camera_realsense.py", "_read_latest") in stack
    report = json.loads((tmp_path / "recording/report.json").read_text())
    assert report["status"] == "native_read_failed"
    assert report["first_attempt_ns"] == ENTRY_NS
    assert not (tmp_path / "recording/rows.jsonl").read_text().strip()


def test_warm_observation_records_at_entry_before_hands_arrive(tmp_path):
    output = run_recording(tmp_path, first_pair_offset_ms=-1)
    rows = [json.loads(line) for line in (output / "rows.jsonl").read_text().splitlines()]
    assert [row["tick_ns"] - ENTRY_NS for row in rows] == [0, 33_333_333, 66_666_667]
    assert [row["frame_index"] for row in rows] == [0, 1, 2]
    assert rows[0]["observation.state"] == [10.0] and rows[0]["action"] == [20.0]
    for kind in ("rgb", "depth"):
        assert rows[0]["channels"][kind]["arrival_ns"] == ENTRY_NS - MS
    for kind in ("left_hand", "right_hand"):
        assert kind not in rows[0]["channels"] and kind not in rows[1]["channels"]
        assert rows[2]["channels"][kind]["arrival_ns"] == ENTRY_NS + 50 * MS
