"""Run a fixed-upstream LeRobot recording and compare one real MCAP ingress case.

Pass one case on the command line or --manifest <JSONL> with the same options using
underscores. Workers read the manifest serially and reuse imported ML libraries.
The caller runs platform preparation/QC and supplies its published package on PASS.
"""
import argparse
import contextlib
import gc
import gzip
import hashlib
import json
import os
import resource
import shutil
import sys
import tempfile
import time
import traceback
from pathlib import Path
from types import SimpleNamespace


def read_json(path):
    return json.loads(path.read_bytes())


def save_json(path, value):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n")
    tmp.replace(path)


def file_sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def failure(exc):
    return {"type": type(exc).__name__, "message": str(exc), "traceback": traceback.format_exc(limit=12)}


def operation(report, key, func):
    mark = time.monotonic()
    try:
        result = func()
        report[key] = {"status": "OK", "result": result}
        return result
    except Exception as exc:
        report[key] = {"status": "ERROR", **failure(exc)}
        if isinstance(exc, TimeoutError) and any(
            frame.name == "_read_latest" and frame.filename.endswith("/camera_realsense.py")
            for frame in traceback.extract_tb(exc.__traceback__)
        ):
            report[key]["status"] = "OFFICIAL_CAMERA_TIMEOUT"
        return None
    finally:
        report[key]["elapsed_seconds"] = round(time.monotonic() - mark, 3)


def archive_trace(source, target):
    if source.is_file():
        with source.open("rb") as src, target.open("wb") as out:
            with gzip.GzipFile(filename="", mode="wb", fileobj=out, compresslevel=1, mtime=0) as sink:
                shutil.copyfileobj(src, sink, 1 << 20)


def run_case(job):
    from record_openarm_mcap_reference import record
    from compare_openarm_mcap_ingest import verify
    from compare_openarm_training_rows import compare

    case = Path(job["case_dir"]).resolve()
    prepared = Path(job["prepared"]).resolve()
    qc_path = Path(job["qc"]).resolve()
    package = Path(job["package"]).resolve() if job.get("package") else None
    report_dir = Path(job["report_dir"]).resolve()
    scratch = Path(job["scratch"]).resolve()
    receipt = read_json(case/"input.json") if (case/"input.json").exists() else {}
    captured_fps = receipt.get("evidence", {}).get("config", {}).get("fps")
    if captured_fps is None:
        frozen = read_json(case/"frozen.json") if (case/"frozen.json").exists() else receipt.get("evidence", {}).get("capture_snapshot", {})
        captured_fps = frozen.get("effective_adapter", {}).get("configuration", {}).get("fps")
    explicit_fps = job.get("fps")
    if captured_fps is None and explicit_fps is None:
        raise ValueError("Missing frozen input FPS; supply --fps from a documented source")
    if captured_fps is not None and explicit_fps is not None and float(captured_fps) != float(explicit_fps):
        raise ValueError(f"Requested FPS {explicit_fps} conflicts with frozen source FPS {captured_fps}")
    fps_value = float(captured_fps if captured_fps is not None else explicit_fps)
    if not fps_value.is_integer():
        raise ValueError(f"LeRobotDataset requires an integer FPS; source specifies {fps_value}")
    fps, axes = int(fps_value), int(job.get("axes", 17))
    if fps < 1 or axes < 1:
        raise ValueError("fps and axes must be positive")
    raw = case / "raw.mcap"
    scratch.mkdir(parents=True, exist_ok=True)
    report_dir.mkdir(parents=True, exist_ok=True)
    # Prevent concurrent writes or accidental replacement of an earlier report.
    with (report_dir / "oracle-started.json").open("x") as claim:
        json.dump({"source": str(raw), "pid": os.getpid(), "at": time.time()}, claim)
    started = time.monotonic()
    report = {"case": str(case), "raw": str(raw), "prepared": str(prepared), "qc": str(qc_path), "frozen_fps": captured_fps,
              "package": str(package) if package else None, "fps": fps, "frameset": job.get("frameset", "paired"),
              "media": "h264", "retained_reference": None}
    try:
        try:
            qc = read_json(qc_path)
            report["platform_qc"] = qc.get("status") or "QC_STATUS_UNKNOWN"
        except (OSError, ValueError) as exc:
            report["platform_qc"] = "QC_UNAVAILABLE"
            report["qc_error"] = str(exc)
        is_pass = report["platform_qc"] == "PASS"
        report["input_sha256"] = file_sha256(raw)
        report["raw_bytes"] = raw.stat().st_size
        report["declared_input_sha256"] = receipt.get("original_sha")
        if report["declared_input_sha256"] and report["input_sha256"] != report["declared_input_sha256"]:
            raise ValueError("raw.mcap checksum differs from the case receipt")
        prov_path = prepared / "mcap-provenance.json"
        if prov_path.is_file():
            prov = read_json(prov_path)
            report["prepared_config_fps"] = prov.get("config", {}).get("fps")
            report["prepared_source_sha256"] = prov.get("selected_mcap", {}).get("source_sha256")
        with contextlib.ExitStack() as stack:
            if job.get("keep_reference"):
                work = Path(tempfile.mkdtemp(prefix="official-case-",dir=scratch))
                report["retained_reference"] = str(work/"gold")
            else:
                work = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="official-case-",dir=scratch)))
            gold = work/"gold"
            def make_reference():
                options = SimpleNamespace(raw=raw, output=gold, fps=fps, frameset=report["frameset"],
                                         no_hands=bool(job.get("no_hands",False)), start_policy="first-ready", start_ns=None,
                                         offset_ns=0, media="h264")
                record(options)
                result = read_json(gold/"report.json")
                if result["media"] != "h264":
                    raise ValueError("Unexpected official recording encoder")
                return result
            ref = operation(report, "official", make_reference)
            archive_trace(gold/"rows.jsonl", report_dir/"official-rows.jsonl.gz")
            if ref:
                save_json(report_dir/"official-recording.json", ref)
                report["reference_bytes"] = sum(p.stat().st_size for p in gold.rglob("*") if p.is_file())
                if (prepared/"source/frames.jsonl").exists():
                    def check_prepared():
                        if report.get("prepared_config_fps") not in (None, fps):
                            raise ValueError("Prepared frame rate differs from supplied frozen FPS")
                        if report.get("prepared_source_sha256") not in (None, report["input_sha256"]):
                            raise ValueError("Prepared input hash differs from the independently recorded file")
                        # Use the physical file-order numeric index when a committed package is present.
                        return verify(gold, prepared, package, raw if package is not None else None)
                    alignment = operation(report,"prepared_comparison",check_prepared)
                    if alignment:
                        save_json(report_dir/"compare-ingest.json", alignment)
                        report["prepared_comparison"]["status"] = "DIFFERENT" if alignment["mismatches"] else "IDENTICAL"
                else:
                    report["prepared_comparison"] = {"status": "PREPARED_UNAVAILABLE"}
                if package is not None and (package/"meta/info.json").is_file():
                    training = operation(report,"training_comparison",lambda: compare(SimpleNamespace(
                        reference=gold/"dataset", platform=package, batch_index=None,
                        batch_size=int(job.get("batch_size",4)), axes=axes)))
                    if training:
                        save_json(report_dir/"compare-training.json", training)
                        report["training_comparison"]["status"] = training["status"]
                else:
                    report["training_comparison"] = {"status": "PASS_WITHOUT_PACKAGE" if is_pass else "NO_COMMITTED_PACKAGE"}
            else:
                report["prepared_comparison"] = {"status": "NO_COMPLETE_OFFICIAL_REFERENCE"}
                report["training_comparison"] = {"status": "NO_COMPLETE_OFFICIAL_REFERENCE"}
        statuses = [report[k]["status"] for k in ("official","prepared_comparison","training_comparison")]
        if is_pass and statuses == ["OK","IDENTICAL","IDENTICAL"]:
            report["status"] = "PASS"
        elif report["platform_qc"] in {"REJECT","FAIL","FAILED","QC_FAILED"}:
            if statuses == ["OK","IDENTICAL","NO_COMMITTED_PACKAGE"]:
                report["status"] = "PLATFORM_REJECT_OFFICIAL_RECORDED"
            elif statuses[0] == "OFFICIAL_CAMERA_TIMEOUT" and package is None:
                report["status"] = "PLATFORM_REJECT_OFFICIAL_CAMERA_TIMEOUT"
            else:
                report["status"] = "REVIEW_REQUIRED"
        else:
            report["status"] = "REVIEW_REQUIRED"
    except Exception as exc:
        report["status"] = "ERROR"
        report["error"] = failure(exc)
    finally:
        report["elapsed_seconds"] = round(time.monotonic() - started, 3)
        report["worker_peak_rss_kib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        save_json(report_dir/"result.json", report)
        gc.collect()
    return report


def jobs_from(args):
    if args.manifest:
        with args.manifest.open() as src:
            return [json.loads(line) for line in src if line.strip()]
    job = vars(args).copy()
    for k in ("case_dir", "prepared", "qc", "report_dir", "scratch"):
        if job[k] is None:
            raise ValueError(f"Missing required --{k.replace('_','-')}")
    return [job]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest",type=Path)
    for option in ("case-dir","prepared","qc","package","report-dir","scratch"):
        parser.add_argument("--"+option)
    parser.add_argument("--fps",type=int)
    parser.add_argument("--axes",type=int,default=17)
    parser.add_argument("--batch-size",type=int,default=4)
    parser.add_argument("--frameset",choices=("paired","independent"),default="paired")
    parser.add_argument("--no-hands",action="store_true")
    parser.add_argument("--keep-reference",action="store_true")
    args=parser.parse_args()
    jobs=jobs_from(args)
    if not jobs:
        parser.error("empty manifest")
    root=Path(__file__).resolve().parent
    stage_root=Path(os.environ.get("OPENARM_ORACLE_RUNTIME",root))
    if (stage_root/"upstream/src").is_dir() and os.environ.get("OPENARM_ORACLE_BOOTSTRAPPED") != str(stage_root):
        # dill classifies modules outside a path named site-packages as local. Import the
        # staged wheels under their site-packages symlink, from interpreter startup.
        env = os.environ.copy()
        env["OPENARM_ORACLE_BOOTSTRAPPED"] = str(stage_root)
        env["PYTHONPATH"] = os.pathsep.join((str(stage_root/"upstream/src"), str(stage_root/"site-packages"),
                                           env.get("PYTHONPATH", "")))
        os.execve(sys.executable, [sys.executable, *sys.argv], env)
    helpers=stage_root/"batch-oracle-tools"
    if helpers.is_dir():
        sys.path.insert(0,str(helpers))
    scratch=Path(jobs[0]["scratch"]).resolve()
    scratch.mkdir(parents=True,exist_ok=True)
    issues=False
    with tempfile.TemporaryDirectory(prefix="official-hf-",dir=scratch) as cache:
        os.environ.update(HF_HOME=cache, HF_HUB_OFFLINE="1", HF_DATASETS_OFFLINE="1", HF_DATASETS_DISABLE_PROGRESS_BARS="1",
                          OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1", TOKENIZERS_PARALLELISM="false")
        import torch
        torch.set_num_threads(1)
        from record_openarm_mcap_reference import verified_modules
        from compare_openarm_training_rows import check_reader
        verified_modules()
        check_reader()
        for job in jobs:
            try:
                rpt=run_case(job)
                issues |= rpt["status"] not in ("PASS","PLATFORM_REJECT_OFFICIAL_RECORDED","PLATFORM_REJECT_OFFICIAL_CAMERA_TIMEOUT")
                print(json.dumps({"case":rpt["case"],"status":rpt["status"],"report":str(Path(job["report_dir"])/"result.json"),
                                  "seconds":rpt["elapsed_seconds"]}),flush=True)
            except Exception as exc:
                issues=True
                print(json.dumps({"case":str(job.get("case_dir")),"status":"ERROR",**failure(exc)}),flush=True)
    return int(issues)


if __name__=="__main__":
    raise SystemExit(main())

