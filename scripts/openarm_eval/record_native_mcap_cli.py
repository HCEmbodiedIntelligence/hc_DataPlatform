"""Launch an unmodified native CLI against an asynchronous read-only MCAP peripheral."""
import argparse
import json
import os
import pty
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("raw", type=Path)
parser.add_argument("out", type=Path)
parser.add_argument("--cli", default=shutil.which("lerobot-record"), help="Native lerobot-record executable (default: PATH)")
parser.add_argument("--playback-rate", type=int, choices=(1, 2), default=1, help="MCAP seconds per real second")
parser.add_argument("--recording-fps", type=int, choices=(30, 60), default=30, help="Stock CLI dataset/loop FPS")
args = parser.parse_args()
if not args.cli:
    parser.error("The active environment must contain lerobot-record, or supply --cli")
out = args.out.resolve()
out.mkdir(exist_ok=False, parents=True)
with tempfile.TemporaryDirectory(prefix="mcap-peripheral-") as registration:
    # Native discovery uses distribution metadata. Scope it to this process.
    dist = Path(registration) / "lerobot_robot_mcap_inputs-1.0.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text("Metadata-Version: 2.1\nName: lerobot_robot_mcap_inputs\nVersion: 1.0\n")
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([registration, str(Path(__file__).resolve().parent),
                                                       os.environ.get("PYTHONPATH", "")]),
               HF_HUB_OFFLINE="1", HF_DATASETS_OFFLINE="1")
    env.pop("DISPLAY", None)
    env.pop("WAYLAND_DISPLAY", None)
    cli = [args.cli, "--robot.type=mcap_input", f"--robot.raw={args.raw.resolve()}", f"--robot.evidence={out}",
           "--teleop.type=mcap_command", "--dataset.repo_id=local/native_mcap", f"--dataset.root={out / 'dataset'}",
           "--dataset.single_task=Historical robot MCAP replay", f"--dataset.fps={args.recording_fps}", "--dataset.num_episodes=1",
           "--dataset.episode_time_s=inf", "--dataset.video=true", "--dataset.push_to_hub=false",
           "--dataset.no_stamp=true", "--dataset.rgb_encoder.vcodec=h264", "--dataset.rgb_encoder.g=30",
           "--dataset.rgb_encoder.crf=18", "--dataset.rgb_encoder.preset=veryfast",
           '--dataset.rgb_encoder.extra_options={"bf":"0","tune":"zerolatency"}', "--dataset.encoder_threads=1",
           "--play_sounds=false", "--display_data=false"]
    if args.playback_rate != 1:
        cli.append(f"--robot.playback_rate={args.playback_rate}")
    if args.recording_fps != 30:
        cli.append(f"--robot.recording_fps={args.recording_fps}")
    (out / "argv.json").write_text(json.dumps(cli, indent=2))
    master, slave = pty.openpty()
    try:
        with (out / "cli.log").open("wb") as log, subprocess.Popen(cli, env=env, stdin=slave, stdout=log,
                                                                   stderr=log) as proc:
            finish_key_sent = False
            try:
                while proc.poll() is None:
                    if not finish_key_sent and (out / "eof").exists():
                        os.write(master, b"n")
                        finish_key_sent = True
                    time.sleep(0.001 if not finish_key_sent else 0.05)
            except BaseException:
                proc.terminate()
                raise
            if proc.returncode or not finish_key_sent:
                raise RuntimeError(f"Native CLI failed or did not stop at EOF; see {out / 'cli.log'}")
    finally:
        os.close(master)
        os.close(slave)
report = json.loads((out / "run.json").read_text())
info = json.loads((out / "dataset/meta/info.json").read_text())
if (report["input_error"] or report["rows"] != info["total_frames"] or not report["rows"]
        or report["fps"] != info["fps"] or info["fps"] != args.recording_fps
        or report["playback_rate"] != args.playback_rate):
    raise ValueError("Native recording receipt and dataset disagree with requested settings")
print(out, info["total_frames"], report["delivery_count"])
