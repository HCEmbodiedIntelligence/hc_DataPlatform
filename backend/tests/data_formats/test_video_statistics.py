import io
import json
import os
import subprocess
import sys

import numpy as np
import pytest

from hc_data_platform.core.errors import ProblemException
from hc_data_platform.data_formats.rgb_video import RgbVideoWriter
from hc_data_platform.data_formats.video import (
    RGB_STATISTICS_HISTOGRAM,
    RgbHistogram,
    inspect_video,
    video_process,
)


@pytest.mark.parametrize("constant", [False, True])
def test_rgb_histogram_counts_every_pixel_and_matches_direct_statistics(constant):
    frames = np.random.default_rng(43).integers(0, 256, (7, 48, 64, 3), dtype=np.uint8)
    if constant:
        frames[:] = [0, 127, 255]
    histogram = RgbHistogram()
    for frame in frames:
        histogram.add(frame.tobytes())
    pixels = frames.reshape(-1, 3).astype(np.float64) / 255
    expected = {
        "min": pixels.min(axis=0),
        "max": pixels.max(axis=0),
        "mean": pixels.mean(axis=0),
        "std": pixels.std(axis=0),
    }
    assert histogram.counts.sum(axis=1).tolist() == [7 * 48 * 64] * 3
    for key, actual in histogram.statistics().items():
        np.testing.assert_allclose(np.array(actual).reshape(3), expected[key], atol=1e-12)
    if constant:
        np.testing.assert_allclose(histogram.statistics()["std"], 0, atol=1e-15)


def test_fast_video_statistics_match_legacy_for_actual_mp4_and_keep_frame_checks(tmp_path):
    path = tmp_path / "rgb.mp4"
    writer = RgbVideoWriter(path, 29, (48, 64, 3), lossless_rgb=True)
    for frame in np.random.default_rng(5).integers(0, 256, (12, 48, 64, 3), dtype=np.uint8):
        writer.write(frame)
    writer.close()
    old_feature, old_stats = inspect_video(path, frame_count=12, fps=29)
    new_feature, new_stats = inspect_video(
        path, frame_count=12, fps=29, statistics_method=RGB_STATISTICS_HISTOGRAM
    )
    assert new_feature == old_feature
    for key in old_stats:
        np.testing.assert_allclose(new_stats[key], old_stats[key], rtol=1e-10, atol=1e-12)
    for method in ("legacy", RGB_STATISTICS_HISTOGRAM):
        with pytest.raises(ProblemException, match="EXPORT_VIDEO_INVALID"):
            inspect_video(path, frame_count=11, fps=29, statistics_method=method)


def test_empty_statistics_and_unknown_algorithm_are_rejected(tmp_path):
    with pytest.raises(ValueError, match="nonempty"):
        RgbHistogram().statistics()
    with pytest.raises(ValueError, match="unsupported"):
        inspect_video(tmp_path / "missing.mp4", frame_count=1, fps=30, statistics_method="bad")



def _fake_probe_result(width: int = 2, height: int = 2, frames: int = 2, fps: int = 30):
    payload = {
        "streams": [
            {
                "width": width,
                "height": height,
                "avg_frame_rate": f"{fps}/1",
                "nb_frames": str(frames),
                "codec_name": "h264",
                "pix_fmt": "yuv420p",
            }
        ]
    }
    return subprocess.CompletedProcess(
        args=["ffprobe"],
        returncode=0,
        stdout=json.dumps(payload).encode("utf-8"),
        stderr=b"",
    )


class _FakeDecoder:
    def __init__(self, payload: bytes, returncode: int) -> None:
        self.pid = 999999
        self.stdout = io.BytesIO(payload)
        self.stdin = None
        self._returncode = returncode

    def poll(self) -> int:
        return self._returncode

    def wait(self, timeout: float | None = None) -> int:
        return self._returncode

    def kill(self) -> None:
        return None


def test_video_process_isolates_child_in_new_session():
    with video_process([sys.executable, "-c", "import os; print(os.getsid(0))"]) as proc:
        assert proc.stdout is not None
        child_sid = int(proc.stdout.read().decode("utf-8").strip())
    assert child_sid != os.getsid(0)


@pytest.mark.parametrize("returncode", [-15, 255, 137])
def test_inspect_video_signal_killed_ffmpeg_is_retryable(tmp_path, monkeypatch, returncode):
    video_path = tmp_path / "killed.mp4"
    video_path.write_bytes(b"placeholder")
    one_frame = bytes(2 * 2 * 3)
    seen_probe_kwargs: dict[str, object] = {}

    def fake_run(*args, **kwargs):
        seen_probe_kwargs.update(kwargs)
        return _fake_probe_result()

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda *args, **kwargs: _FakeDecoder(one_frame, returncode),
    )

    with pytest.raises(ProblemException) as exc_info:
        inspect_video(video_path, frame_count=2, fps=30)

    assert seen_probe_kwargs.get("start_new_session") is True
    assert exc_info.value.problem.code == "EXPORT_VIDEO_DECODE_INTERRUPTED"
    assert exc_info.value.problem.status == 503
    assert exc_info.value.problem.retryable is True


def test_inspect_video_genuine_short_eof_stays_non_retryable(tmp_path, monkeypatch):
    video_path = tmp_path / "truncated.mp4"
    video_path.write_bytes(b"placeholder")
    one_frame = bytes(2 * 2 * 3)

    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: _fake_probe_result())
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda *args, **kwargs: _FakeDecoder(one_frame, 0),
    )

    with pytest.raises(ProblemException) as exc_info:
        inspect_video(video_path, frame_count=2, fps=30)

    assert exc_info.value.problem.code == "EXPORT_MEDIA_FRAMES_MISSING"
    assert exc_info.value.problem.retryable is False
