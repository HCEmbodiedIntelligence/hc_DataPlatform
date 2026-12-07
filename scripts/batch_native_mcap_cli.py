"""Run one isolated stock LeRobot recording per MCAP and retain its finished dataset."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def write_json(path, value):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n")
    temp.replace(path)


def sources(cases):
    result = []
    labels, identities = set(), set()
    for label, filename in cases:
        if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", label)
                or label in labels or label in {"report.json", "report.tmp"}):
            raise ValueError(f"Invalid or duplicate case label: {label}")
        path = Path(filename).resolve(strict=True)
        if not path.is_file():
            raise ValueError(f"Expected MCAP file: {path}")
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(4 * 1024 * 1024), b""):
                digest.update(block)
        sha = digest.hexdigest()
        if sha in identities:
            raise ValueError(f"Same MCAP content supplied twice: {path}")
        labels.add(label)
        identities.add(sha)
        result.append((label, path, sha))
    return result


def verify_finished(stage, expected_sha):
    run = json.loads((stage / "run.json").read_bytes())
    info = json.loads((stage / "dataset/meta/info.json").read_bytes())
    frames = info["total_frames"]
    if (run["raw_sha256"] != expected_sha or run["input_error"] is not None
            or run["rows"] != frames or frames < 1 or info["total_episodes"] != 1
            or run["fps"] != info["fps"] or not (stage / "eof").is_file()):
        raise ValueError("Native run receipt and finalized dataset disagree")
    dataset = stage / "dataset"
    members = [dataset / info["data_path"].format(chunk_index=0, file_index=0),
               dataset / "meta/tasks.parquet", dataset / "meta/stats.json",
               dataset / "meta/episodes/chunk-000/file-000.parquet"]
    for feature, spec in info["features"].items():
        if spec["dtype"] == "video":
            members.append(dataset / info["video_path"].format(
                video_key=feature, chunk_index=0, file_index=0))
    if any(not member.is_file() or member.stat().st_size == 0 for member in members):
        raise ValueError("A required native dataset member is absent or empty")
    log = (stage / "cli.log").read_text(errors="replace")
    cadence = re.search(r"effective cadence:\s*([0-9.]+) Hz", log)
    return dict(frames=frames, target_fps=info["fps"], playback_rate=run.get("playback_rate", 1),
                native_cadence_hz=float(cadence.group(1)) if cadence else None,
                upstream=run.get("upstream"))


def record(source, output, cli, playback_rate, recording_fps):
    label, raw, sha = source
    case_dir = output / label
    case_dir.mkdir()
    stage = case_dir / "partial"
    log = case_dir / "wrapper.log"
    wrapper = Path(__file__).resolve().with_name("record_native_mcap_cli.py")
    argv = [sys.executable, str(wrapper), str(raw), str(stage), "--cli", cli]
    argv += ["--playback-rate", str(playback_rate), "--recording-fps", str(recording_fps)]
    report = dict(case=label, raw=str(raw), raw_sha256=sha, command=argv, started_utc=utc_now())
    start = time.monotonic_ns()
    try:
        with tempfile.TemporaryDirectory(prefix="hf-cache-", dir=case_dir) as scratch:
            cache = Path(scratch)
            env = dict(os.environ, HF_HOME=scratch, HF_DATASETS_CACHE=str(cache / "datasets"),
                       HF_HUB_CACHE=str(cache / "hub"), HF_LEROBOT_HOME=str(cache / "lerobot"),
                       HF_LEROBOT_CALIBRATION=str(cache / "lerobot/calibration"))
            with log.open("xb") as file, subprocess.Popen(
                argv, env=env, stdout=file, stderr=subprocess.STDOUT
            ) as proc:
                report["cache_scope"] = "private-per-case"
                report["wrapper_pid"] = proc.pid
                report["exit_code"] = proc.wait()
        if report["exit_code"]:
            raise RuntimeError(f"Native recording exited with code {report['exit_code']}")
        report.update(verify_finished(stage, sha))
        stage.rename(case_dir / "native")
        report.update(status="complete", dataset=f"{label}/native/dataset", cli_log=f"{label}/native/cli.log")
    except Exception as error:
        report.update(status="failed", error=f"{type(error).__name__}: {error}",
                      cli_log=f"{label}/partial/cli.log")
    report.update(ended_utc=utc_now(), elapsed_s=(time.monotonic_ns() - start) / 1e9,
                  wrapper_log=f"{label}/wrapper.log")
    write_json(case_dir / "report.json", report)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", nargs=2, action="append", required=True, metavar=("LABEL", "RAW_MCAP"))
    parser.add_argument("--output", required=True, type=Path, help="New directory for this entire experiment")
    parser.add_argument("--jobs", type=int, default=2, help="Maximum concurrent native recorders")
    parser.add_argument("--cli", default="lerobot-record", help="Stock lerobot-record executable")
    parser.add_argument("--playback-rate", type=int, choices=(1, 2), default=1)
    parser.add_argument("--recording-fps", type=int, choices=(30, 60), default=30)
    args = parser.parse_args(argv)
    if args.jobs < 1:
        parser.error("--jobs must be positive")
    executable = shutil.which(args.cli)
    if not executable:
        parser.error(f"Native CLI executable unavailable: {args.cli}")
    try:
        inputs = sources(args.case)
        output = args.output.resolve()
        output.mkdir(parents=True, exist_ok=False)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    started = utc_now()
    start = time.monotonic_ns()
    with ThreadPoolExecutor(max_workers=min(args.jobs, len(inputs))) as pool:
        jobs = [pool.submit(record, source, output, executable, args.playback_rate, args.recording_fps) for source in inputs]
        cases = [job.result() for job in jobs]
    complete = all(case["status"] == "complete" for case in cases)
    report = dict(schema="native-mcap-batch/1", status="complete" if complete else "failed",
                  jobs=args.jobs, playback_rate=args.playback_rate, recording_fps=args.recording_fps,
                  started_utc=started, ended_utc=utc_now(),
                  elapsed_s=(time.monotonic_ns() - start) / 1e9, cases=cases)
    write_json(output / "report.json", report)
    print(json.dumps(report, ensure_ascii=False))
    return 0 if complete else 1


if __name__ == "__main__":
    sys.exit(main())
