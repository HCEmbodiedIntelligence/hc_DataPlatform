"""Check the historical MCAP device clock without recording the original sources."""
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "openarm_eval"))

from lerobot_robot_mcap_inputs import Replay


@pytest.mark.parametrize("rate,fps", [(1, 30), (2, 30), (2, 60)])
def test_device_clock_and_receipt(tmp_path, monkeypatch, rate, fps):
    replay = object.__new__(Replay)
    replay.playback_rate, replay.recording_fps = rate, fps
    replay.begin, replay.host_begin = 1_700_000_000_000_000_000, 4_000_000_000
    now = replay.host_begin + 10_000_000
    monkeypatch.setattr("lerobot_robot_mcap_inputs.time.perf_counter_ns", lambda: now)
    replay.stopped = Mock()
    assert replay.now() == replay.begin + rate * 10_000_000
    replay.at(replay.now() + 40_000_000)
    replay.stopped.wait.assert_called_once_with(0.04 / rate)

    replay.output, replay.sha = tmp_path, "a" * 64
    replay.error, replay.axes, replay.pending = None, ["joint"], {}
    replay.end, replay.host_eof = replay.begin + rate * 20_000_000, now + 10_000_000
    replay.thread, replay.camera = Mock(), SimpleNamespace()
    replay.rows = [{"read_ns": {"state": replay.now()}}]
    replay.deliveries = [{"mapped_ns": replay.now()}]
    replay.close()
    assert json.loads((tmp_path / "rows.jsonl").read_bytes())["read_host_monotonic_ns"]["state"] == now
    assert json.loads((tmp_path / "deliveries.jsonl").read_bytes())["host_monotonic_ns"] == now
    report = json.loads((tmp_path / "run.json").read_bytes())
    assert (report["playback_rate"], report["fps"]) == (rate, fps)
    assert report["playback_host_monotonic_eof_ns"] - report["playback_host_monotonic_origin_ns"] == 20_000_000
    assert (report["schema"] == "native-mcap-cli/v1") == (rate == 1 and fps == 30)


@pytest.mark.parametrize("rate,fps", [(0, 30), (3, 30), (1, 0), (2, 120)])
def test_invalid_timing_rejected_before_reading_mcap(tmp_path, rate, fps):
    with pytest.raises(ValueError):
        Replay(tmp_path / "unused.mcap", tmp_path, rate, fps)


@pytest.mark.parametrize("flags,rate,fps", [
    ([], 1, 30),
    (["--playback-rate", "2"], 2, 30),
    (["--playback-rate", "2", "--recording-fps", "60"], 2, 60),
])
def test_wrapper_forwards_native_rate_separately(tmp_path, flags, rate, fps):
    cli = tmp_path / "fake-cli"
    cli.write_text("""#!/usr/bin/env python3
from pathlib import Path
import json, sys, time
args = dict(arg[2:].split("=", 1) for arg in sys.argv[1:])
out = Path(args["robot.evidence"])
info = Path(args["dataset.root"]) / "meta/info.json"
info.parent.mkdir(parents=True)
info.write_text(json.dumps({"fps": int(args["dataset.fps"]), "total_frames": 1}))
(out / "run.json").write_text(json.dumps(dict(input_error=None, rows=1, delivery_count=4,
    playback_rate=int(args.get("robot.playback_rate", 1)), fps=int(args.get("robot.recording_fps", 30)))))
(out / "eof").touch()
time.sleep(0.05)
""")
    cli.chmod(0o755)
    out = tmp_path / "native"
    wrapper = Path(__file__).resolve().parents[1] / "openarm_eval" / "record_native_mcap_cli.py"
    subprocess.run([sys.executable, str(wrapper), str(tmp_path / "mock.mcap"), str(out),
                    "--cli", str(cli), *flags], check=True)
    args = dict(arg[2:].split("=", 1) for arg in json.loads((out / "argv.json").read_bytes())[1:])
    assert int(args["dataset.fps"]) == fps
    assert int(args.get("robot.playback_rate", 1)) == rate
    if not flags:
        assert "robot.playback_rate" not in args and "robot.recording_fps" not in args
