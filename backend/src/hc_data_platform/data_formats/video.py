"""Inspect locally supplied RGB/depth media with bounded decode memory."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import tempfile
from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager, contextmanager, suppress
from contextvars import ContextVar
from fractions import Fraction
from functools import wraps
from pathlib import Path
from typing import Any, Literal

import numpy as np
from numpy.typing import NDArray

from hc_data_platform.core.errors import ProblemException, problem

_UNSET: Any = object()


def format_error(code: str, detail: str) -> ProblemException:
    return problem(status=409, code=code, title="Export source is incomplete", detail=detail)
_DEFAULT_TIMING_HOOK: Callable[[str], AbstractContextManager[Any]] | None = None
_TIMING_HOOK: ContextVar[Any] = ContextVar("data_formats_timing_hook", default=_UNSET)


def configure_timing_hook(hook: Callable[[str], AbstractContextManager[Any]] | None) -> None:
    global _DEFAULT_TIMING_HOOK
    _DEFAULT_TIMING_HOOK = hook


def set_timing_hook(hook: Callable[[str], AbstractContextManager[Any]] | None) -> Any:
    return _TIMING_HOOK.set(hook)


def reset_timing_hook(token: Any) -> None:
    _TIMING_HOOK.reset(token)


def timed(stage: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(fn)
        def measured(*args: Any, **kwargs: Any) -> Any:
            current = _TIMING_HOOK.get()
            hook = _DEFAULT_TIMING_HOOK if current is _UNSET else current
            if hook is None:
                return fn(*args, **kwargs)
            with hook(stage):
                return fn(*args, **kwargs)

        return measured

    return decorate


RGB_STATISTICS_HISTOGRAM = "uint8-histogram/1"


def preview_timescale(offsets_ns: Iterable[int]) -> int:
    """Keep the finest decimal clock that fits each MP4 packet duration in int32."""
    previous = largest = 0
    for offset in offsets_ns:
        largest = max(largest, offset - previous)
        previous = offset
    scale = 1_000_000_000
    while scale > 1 and largest * scale > (2**31 - 1) * 1_000_000_000:
        scale //= 10
    return scale


class RgbHistogram:
    """Exact counts of all RGB pixels, without full-frame float64 reductions."""

    def __init__(self) -> None:
        self.counts = np.zeros((3, 256), dtype=np.int64)

    def add(self, frame: bytes) -> None:
        pixels = np.frombuffer(frame, dtype=np.uint8)
        for channel in range(3):
            self.counts[channel] += np.bincount(pixels[channel::3], minlength=256)

    def statistics(self) -> dict[str, Any]:
        samples = self.counts.sum(axis=1)
        if np.any(samples == 0):
            raise ValueError("RGB statistics require a nonempty stream")
        values = np.arange(256, dtype=np.float64) / 255
        mean = self.counts @ values / samples
        # Centered variance avoids cancellation for constant/near-constant images.
        variance = (self.counts * np.square(values - mean[:, None])).sum(axis=1) / samples
        present = self.counts > 0
        minimum = present.argmax(axis=1) / 255
        maximum = (255 - present[:, ::-1].argmax(axis=1)) / 255
        return {
            key: value.reshape(3, 1, 1).tolist()
            for key, value in {
                "min": minimum,
                "max": maximum,
                "mean": mean,
                "std": np.sqrt(variance),
            }.items()
        }


@contextmanager
def video_process(command: list[str], *, encode: bool = False) -> Iterator[subprocess.Popen[bytes]]:
    with tempfile.TemporaryFile() as errors:
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE if encode else subprocess.DEVNULL,
            stdout=subprocess.DEVNULL if encode else subprocess.PIPE,
            stderr=errors,
            start_new_session=True,
        )
        try:
            yield process
            if encode and process.stdin:
                process.stdin.close()
            if process.wait(timeout=1800):
                errors.seek(0)
                raise format_error(
                    "EXPORT_VIDEO_INVALID", errors.read()[-1000:].decode(errors="replace")
                )
        finally:
            if process.poll() is None:
                with suppress(ProcessLookupError, PermissionError, OSError):
                    os.killpg(process.pid, signal.SIGKILL)
                with suppress(ProcessLookupError, OSError):
                    process.kill()
            process.wait()
            if process.stdout:
                process.stdout.close()
            if process.stdin and not process.stdin.closed:
                process.stdin.close()


@timed("RGB_INSPECTION")
def inspect_video(
    path: Path,
    *,
    frame_count: int,
    fps: float,
    statistics_method: Literal["legacy", "uint8-histogram/1"] = "legacy",
) -> tuple[dict[str, Any], dict[str, Any]]:
    if statistics_method not in {"legacy", RGB_STATISTICS_HISTOGRAM}:
        raise ValueError("unsupported RGB statistics method")
    histogram = RgbHistogram() if statistics_method == RGB_STATISTICS_HISTOGRAM else None
    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_streams",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        check=True,
        timeout=60,
        start_new_session=True,
    )
    stream = json.loads(probe.stdout)["streams"][0]
    width, height = int(stream["width"]), int(stream["height"])
    numerator, denominator = map(int, stream["avg_frame_rate"].split("/"))
    if numerator != fps * denominator or int(stream.get("nb_frames", -1)) != frame_count:
        raise format_error("EXPORT_VIDEO_INVALID", "MP4 FPS/frame count does not match Parquet.")
    if width * height * 3 > 64 * 1024**2:
        raise format_error(
            "EXPORT_MEDIA_DIMENSIONS_INVALID", "Camera frame exceeds the decode limit."
        )
    total, square = np.zeros(3), np.zeros(3)
    minimum, maximum = np.ones(3), np.zeros(3)
    command = [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-threads",
        "1",
        "-i",
        str(path),
        "-map",
        "0:v:0",
        "-an",
        "-threads",
        "1",
        "-fps_mode",
        "passthrough",
        "-pix_fmt",
        "rgb24",
        "-f",
        "rawvideo",
        "pipe:1",
    ]
    with video_process(command) as decoder:
        assert decoder.stdout is not None
        for frame_idx in range(frame_count):
            frame = decoder.stdout.read(width * height * 3)
            if len(frame) != width * height * 3:
                rc = decoder.poll()
                if rc is None:
                    with suppress(subprocess.TimeoutExpired):
                        rc = decoder.wait(timeout=5)
                if rc is not None and (rc < 0 or rc == 255 or rc >= 128):
                    raise problem(
                        status=503,
                        code="EXPORT_VIDEO_DECODE_INTERRUPTED",
                        title="Video decode interrupted",
                        detail=(
                            f"ffmpeg decode process exited abnormally (rc={rc}) "
                            f"at frame {frame_idx}/{frame_count}."
                        ),
                        retryable=True,
                    )
                raise format_error(
                    "EXPORT_MEDIA_FRAMES_MISSING",
                    "Exported MP4 contains a damaged or missing frame.",
                )
            if histogram is not None:
                histogram.add(frame)
            else:
                # Preserve byte-for-byte statistics for frozen older package inputs.
                pixels = (
                    np.frombuffer(frame, dtype=np.uint8).reshape(-1, 3).astype(np.float64) / 255
                )
                total += pixels.sum(axis=0)
                square += np.square(pixels).sum(axis=0)
                minimum = np.minimum(minimum, pixels.min(axis=0))
                maximum = np.maximum(maximum, pixels.max(axis=0))
        if decoder.stdout.read(1):
            raise format_error(
                "EXPORT_MEDIA_FRAME_COUNT_MISMATCH", "Exported MP4 contains extra frames."
            )
    mean = total / (frame_count * width * height)
    std = np.sqrt(np.maximum(0, square / (frame_count * width * height) - np.square(mean)))
    stats = {
        key: value.reshape(3, 1, 1).tolist()
        for key, value in {"min": minimum, "max": maximum, "mean": mean, "std": std}.items()
    }
    if histogram is not None:
        stats = histogram.statistics()
    stats["count"] = [frame_count]
    feature: dict[str, Any] = {
        "dtype": "video",
        "shape": [height, width, 3],
        "names": ["height", "width", "channels"],
        "info": {
            "video.fps": fps,
            "video.codec": stream["codec_name"],
            "video.pix_fmt": stream["pix_fmt"],
            "is_depth_map": False,
            "has_audio": False,
        },
    }
    return feature, stats


@timed("DEPTH_INSPECTION")
def inspect_depth_video(
    path: Path,
    frame_count: int,
    fps: float | Fraction,
    info: dict[str, Any],
    *,
    masks: Iterator[NDArray[np.bool_]] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    import av

    from .holobrain_depth import DepthProfile, dequantize, parallel_decode

    total = square = 0.0
    low, high = float("inf"), float("-inf")
    count = samples = 0
    profile = DepthProfile(
        depth_min=info["video.depth_min"],
        depth_max=info["video.depth_max"],
        shift=info["video.shift"],
        use_log=info["video.use_log"],
    )
    with av.open(str(path)) as container:
        stream = container.streams.video[0]
        parallel_decode(stream)
        if (
            stream.codec_context.pix_fmt != "gray12le"
            or stream.codec_context.name != "hevc"
            or stream.average_rate != Fraction(str(fps))
        ):
            raise format_error("EXPORT_DEPTH_FORMAT_INVALID", "Depth video codec/FPS changed.")
        for index, frame in enumerate(container.decode(video=0)):
            if (
                frame.pts is None
                or frame.time_base is None
                or abs(float(frame.pts * frame.time_base) - index / fps) > 1e-6
            ):
                raise format_error(
                    "EXPORT_DEPTH_TIME_INVALID", "Depth PTS differs from the dataset grid."
                )
            pixels = dequantize(
                frame.to_ndarray(format="gray12le"), profile, output_unit=info["depth_unit"]
            ).astype(np.float64)
            if masks is not None:
                valid = next(masks, None)
                if valid is None or valid.shape != pixels.shape:
                    raise ValueError("depth statistics require a mask for every frame")
                pixels = pixels[valid]
            total += pixels.sum()
            square += np.square(pixels).sum()
            if pixels.size:
                low, high = min(low, float(pixels.min())), max(high, float(pixels.max()))
            samples += pixels.size
            count += 1
        height, width = stream.height, stream.width
    if count != frame_count:
        raise format_error(
            "EXPORT_DEPTH_FRAME_COUNT_INVALID", "Depth frame count differs from data rows."
        )
    if masks is not None and next(masks, None) is not None:
        raise ValueError("depth statistics have extra masks")
    if count == 0:
        raise ValueError("depth statistics require a nonempty stream")
    mean = total / samples if samples else 0.0
    stats: dict[str, Any] = (
        {
            k: [[[float(v)]]]
            for k, v in {
                "min": low,
                "max": high,
                "mean": mean,
                "std": np.sqrt(max(0, square / samples - mean * mean)),
            }.items()
        }
        if samples
        else {}
    )
    if samples:
        stats["count"] = [count]
    feature: dict[str, Any] = {
        "dtype": "video",
        "shape": [height, width, 1],
        "names": ["height", "width", "channels"],
        "info": {**info, "video.fps": fps, "video.height": height, "video.width": width},
    }
    if masks is not None:
        feature["info"]["hc.stats_valid_pixels"] = samples
        if not samples:
            # No finite placeholder is a measured min/max/mean/std. Official
            # readers can read the video without that feature's statistics;
            # normalization consumers must handle their explicit absence.
            feature["info"]["hc.stats_status"] = "NO_VALID_PIXELS"
    return feature, stats
