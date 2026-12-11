"""Single-pass vectorized visual quality metrics for QC frame inspection.

All calculations run on a downsampled frame (<=64x64) without OpenCV/SciPy so
video decoding pipelines incur sub-millisecond per-frame overhead.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

import numpy as np
from PIL import Image

_MAX_ANALYSIS_DIM = 64


@dataclass(frozen=True, slots=True)
class FrameVisualMetrics:
    """Visual features extracted in a single pass from one decoded RGB/gray frame."""

    luma_mean: float
    roi_luma_mean: float
    overexposed_pixel_ratio: float
    underexposed_pixel_ratio: float
    blur_score: float
    solid_color_ratio: float
    motion_score: float | None
    fingerprint: str | None
    gray_small: np.ndarray


def _downsample_array(array: np.ndarray, max_dim: int = _MAX_ANALYSIS_DIM) -> np.ndarray:
    """Return a strided view with height and width at most max_dim (zero copy)."""
    height, width = array.shape[:2]
    step_y = max(1, (height + max_dim - 1) // max_dim)
    step_x = max(1, (width + max_dim - 1) // max_dim)
    if step_y == 1 and step_x == 1:
        return array
    return array[::step_y, ::step_x]


def _compute_metrics_from_luma(
    gray: np.ndarray,
    *,
    solid_color_ratio: float,
    prev_gray: np.ndarray | None,
    compute_fingerprint: bool,
) -> FrameVisualMetrics:
    height, width = gray.shape
    luma_mean = float(gray.mean())

    # Center 50% x 50% ROI (matches EGO V2.1 ROI grayscale specification).
    y0, y1 = height // 4, height - height // 4
    x0, x1 = width // 4, width - width // 4
    roi = gray[y0:y1, x0:x1] if y1 > y0 and x1 > x0 else gray
    roi_luma_mean = float(roi.mean())

    total_pixels = float(gray.size) if gray.size > 0 else 1.0
    overexposed_pixel_ratio = float(np.count_nonzero(gray >= 245)) / total_pixels
    underexposed_pixel_ratio = float(np.count_nonzero(gray <= 15)) / total_pixels

    if height >= 3 and width >= 3:
        g16 = gray.astype(np.int16, copy=False)
        lap = (
            -4 * g16[1:-1, 1:-1]
            + g16[:-2, 1:-1]
            + g16[2:, 1:-1]
            + g16[1:-1, :-2]
            + g16[1:-1, 2:]
        )
        blur_score = float(np.var(lap))
    else:
        blur_score = 0.0

    motion_score: float | None = None
    if prev_gray is not None and prev_gray.shape == gray.shape:
        diff = np.abs(gray.astype(np.int16) - prev_gray.astype(np.int16))
        motion_score = float(diff.mean())

    fingerprint: str | None = None
    if compute_fingerprint:
        fingerprint = hashlib.blake2b(
            np.ascontiguousarray(gray[::2, ::2]).tobytes(),
            digest_size=8,
        ).hexdigest()

    return FrameVisualMetrics(
        luma_mean=round(luma_mean, 4),
        roi_luma_mean=round(roi_luma_mean, 4),
        overexposed_pixel_ratio=round(overexposed_pixel_ratio, 6),
        underexposed_pixel_ratio=round(underexposed_pixel_ratio, 6),
        blur_score=round(blur_score, 4),
        solid_color_ratio=round(solid_color_ratio, 6),
        motion_score=None if motion_score is None else round(motion_score, 4),
        fingerprint=fingerprint,
        gray_small=gray,
    )


def analyze_rgb_array(
    rgb: np.ndarray,
    *,
    prev_gray: np.ndarray | None = None,
    compute_fingerprint: bool = True,
) -> FrameVisualMetrics:
    """Extract luma, ROI luma, exposure, blur, solid ratio, and motion from uint8 RGB."""
    small = _downsample_array(rgb)
    if small.ndim != 3 or small.shape[2] < 3:
        gray = small if small.ndim == 2 else small[..., 0]
        return analyze_gray_array(
            gray,
            prev_gray=prev_gray,
            compute_fingerprint=compute_fingerprint,
        )
    r = small[:, :, 0]
    g = small[:, :, 1]
    b = small[:, :, 2]
    luma_u16 = 77 * r.astype(np.uint16) + 150 * g.astype(np.uint16) + 29 * b.astype(np.uint16)
    gray = (luma_u16 >> 8).astype(
        np.uint8
    )
    bins = (
        ((r.astype(np.uint16) >> 5) << 6)
        | ((g.astype(np.uint16) >> 5) << 3)
        | (b.astype(np.uint16) >> 5)
    ).ravel()
    total = float(bins.size) if bins.size > 0 else 1.0
    solid_color_ratio = float(np.bincount(bins, minlength=512).max()) / total
    return _compute_metrics_from_luma(
        gray,
        solid_color_ratio=solid_color_ratio,
        prev_gray=prev_gray,
        compute_fingerprint=compute_fingerprint,
    )


def analyze_gray_array(
    gray: np.ndarray,
    *,
    prev_gray: np.ndarray | None = None,
    compute_fingerprint: bool = True,
) -> FrameVisualMetrics:
    """Extract visual metrics from a 2D uint8 grayscale array."""
    small = _downsample_array(gray)
    if small.ndim == 3:
        small = small[:, :, 0]
    if small.dtype != np.uint8:
        small = np.clip(small, 0, 255).astype(np.uint8)
    bins = (small >> 4).ravel()
    total = float(bins.size) if bins.size > 0 else 1.0
    solid_color_ratio = float(np.bincount(bins, minlength=16).max()) / total
    return _compute_metrics_from_luma(
        small,
        solid_color_ratio=solid_color_ratio,
        prev_gray=prev_gray,
        compute_fingerprint=compute_fingerprint,
    )


def analyze_pil_image(
    image: Image.Image,
    *,
    prev_gray: np.ndarray | None = None,
    compute_fingerprint: bool = True,
) -> FrameVisualMetrics:
    """Resize PIL image once to <=64x64 and extract visual metrics."""
    target_w = min(max(1, image.width), _MAX_ANALYSIS_DIM)
    target_h = min(max(1, image.height), _MAX_ANALYSIS_DIM)
    resized = (
        image
        if image.width <= _MAX_ANALYSIS_DIM and image.height <= _MAX_ANALYSIS_DIM
        else image.resize((target_w, target_h), Image.Resampling.BILINEAR)
    )
    if resized.mode in {"L", "1"}:
        return analyze_gray_array(
            np.asarray(resized.convert("L"), dtype=np.uint8),
            prev_gray=prev_gray,
            compute_fingerprint=compute_fingerprint,
        )
    rgb = np.asarray(resized.convert("RGB"), dtype=np.uint8)
    return analyze_rgb_array(
        rgb,
        prev_gray=prev_gray,
        compute_fingerprint=compute_fingerprint,
    )
