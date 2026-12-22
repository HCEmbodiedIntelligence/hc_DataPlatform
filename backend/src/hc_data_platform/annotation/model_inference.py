"""Vision model inference on numbered frames from a committed Episode."""

import base64
import hashlib
import io
import json
from bisect import bisect_left
from typing import Literal
from urllib.parse import urlsplit
from uuid import uuid4

import av
import httpx
import pyarrow.parquet as pq
from pydantic import BaseModel, ConfigDict, Field, field_validator

from hc_data_platform.core.errors import problem
from hc_data_platform.data_formats.lerobot_layout import DATA_PATH, VIDEO_PATH

from .models import AnnotationTag

InferenceMethod = Literal["sampled_frames", "codex_rgb_video"]


def failure(status, code, detail):
    return problem(status=status, code=code, title="Model annotation", detail=detail)


class ModelConnection(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    endpoint: str = Field(min_length=1, max_length=2048)
    model: str = Field(min_length=1, max_length=256)
    sample_frames: int = Field(default=16, ge=2, le=48)
    camera: str | None = Field(default=None, min_length=1, max_length=256)

    @field_validator("endpoint")
    @classmethod
    def validate_endpoint(cls, value):
        url = urlsplit(value)
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username is not None
            or url.password is not None
            or url.query
            or url.fragment
        ):
            raise ValueError("请填写 HTTPS 服务地址或 Chat Completions 接口完整地址")
        return value

    @property
    def completion_endpoint(self) -> str:
        url = urlsplit(self.endpoint)
        if url.path in {"", "/", "/v1", "/v1/"}:
            return url._replace(path="/v1/chat/completions").geturl()
        return self.endpoint


class ModelSpan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    label_id: int = Field(ge=1)
    start_step: int = Field(ge=0)
    end_step: int = Field(gt=0)


class ModelAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    segments: list[ModelSpan] = Field(max_length=2000)


def rgb_camera(info, configured):
    cameras = sorted(
        name
        for name, feature in info["features"].items()
        if feature["dtype"] == "video" and not feature.get("info", {}).get("is_depth_map")
    )
    camera = configured or next(iter(cameras), None)
    if camera not in cameras:
        raise failure(422, "MODEL_CAMERA_UNAVAILABLE", "此 Episode 没有所选 RGB 相机画面")
    return camera


def video_frame_indices(package, info):
    """Map each annotation step to the frame in its bound RGB media file."""
    count = package.receipt.data.frame_count
    media_count = info.get("hc.media_frame_count", count)
    if count == media_count:
        return range(count)
    with package.file(DATA_PATH) as path:
        indices = pq.ParquetFile(path).read(columns=["hc.video_frame_index"]).column(0).to_pylist()
    if (
        len(indices) != count
        or any(type(i) is not int or not 0 <= i < media_count for i in indices)
        or any(a >= b for a, b in zip(indices, indices[1:], strict=False))
    ):
        raise failure(409, "MODEL_FRAMES_INCOMPLETE", "视频帧映射与 Episode 不一致")
    return indices


def sample_images(package, config, camera, relative, indices):
    count = len(indices)
    steps = {i * (count - 1) // (config.sample_frames - 1) for i in range(config.sample_frames)}
    frames = {indices[step]: step for step in steps}
    images = []
    with package.file(relative) as path, av.open(str(path)) as video:
        for index, frame in enumerate(video.decode(video=0)):
            if index not in frames:
                continue
            step = frames[index]
            image = frame.to_image()
            image.thumbnail((640, 480))
            buffer = io.BytesIO()
            image.convert("RGB").save(buffer, format="JPEG", quality=80)
            encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
            images.extend(
                [
                    {"type": "text", "text": f"{camera} · step {step}"},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,{encoded}"},
                    },
                ]
            )
            if step == count - 1:
                break
    if len(images) != 2 * len(steps):
        raise failure(409, "MODEL_FRAMES_INCOMPLETE", "相机视频与 Episode 帧数不一致")
    return images


def completion(config, key, messages):
    try:
        with (
            httpx.Client(timeout=httpx.Timeout(90, connect=10), follow_redirects=False) as client,
            client.stream(
                "POST",
                config.completion_endpoint,
                headers={"Authorization": "Bearer " + key},
                json={"model": config.model, "messages": messages},
            ) as result,
        ):
            result.raise_for_status()
            output = bytearray()
            for chunk in result.iter_bytes():
                output.extend(chunk)
                if len(output) > 2 * 1024 * 1024:
                    raise ValueError("response exceeds limit")
        content = json.loads(output)["choices"][0]["message"]["content"]
        if not isinstance(content, str) or not content.strip():
            raise ValueError("empty content")
        return content
    except httpx.HTTPStatusError as exc:
        raise failure(
            502,
            "MODEL_PROVIDER_ERROR",
            f"模型服务返回 HTTP {exc.response.status_code}，请检查配置和额度",
        ) from None
    except (httpx.HTTPError, KeyError, IndexError, ValueError, TypeError):
        raise failure(502, "MODEL_RESPONSE_INVALID", "模型服务超时或返回了无效响应") from None


def predict(
    config,
    key,
    package,
    labels,
    guide,
    schema,
    *,
    method: InferenceMethod = "sampled_frames",
    cancel_event=None,
):
    info = package.document("meta/info.json")
    camera = rgb_camera(info, config.camera)
    relative = VIDEO_PATH.format(video_key=camera, chunk_index=0, file_index=0)
    indices = video_frame_indices(package, info)
    count = len(indices)
    media_count = info.get("hc.media_frame_count", count)
    vocabulary = dict(enumerate(labels, 1))
    context = {
        "标注规范": guide.instructions
        if guide
        else (
            "Use the project's exact action vocabulary. Prefer English verb-object actions "
            "when available. Mark only actions visible in the camera."
        ),
        "提示词": guide.prompt
        if guide
        else (
            "Inspect the beginning, middle, end and changes of action. Distinguish approaching "
            "or aligning from contact. Check final stillness. Skip uncertain or occluded actions."
        ),
        "标签候选": vocabulary,
        "总帧数": media_count if method == "codex_rgb_video" else count,
        "任务标签规范": schema.document.model_dump(mode="json"),
    }
    system = (
        "根据按时间排序的 Episode 画面进行标注。只返回 JSON 对象 "
        '{"segments":[{"label_id":1,"start_step":0,"end_step":1}]}。'
        "label_id 只能从标签候选中选取。使用从零开始、左闭右开的帧区间。"
        "没有足够证据时跳过该段，可返回空数组。"
    )
    if method == "codex_rgb_video":
        from .codex_video import run_video_annotation

        import os
        import shutil
        import tempfile
        from pathlib import Path

        # Copy/hardlink the video out of PackageCache so we do NOT hold PackageCache.lock
        # across the 30-60s Codex inference (which otherwise blocks all 4 workers AND UI reads!).
        with tempfile.TemporaryDirectory(prefix="hc-model-video-") as video_dir:
            local_video = Path(video_dir) / "episode.mp4"
            with package.file(relative) as path:
                try:
                    os.link(path, local_video)
                except OSError:
                    shutil.copy2(path, local_video)
            raw = run_video_annotation(
                video_path=local_video,
                endpoint=config.endpoint,
                model=config.model,
                api_key=key,
                prompt=system + "\n" + json.dumps(context, ensure_ascii=False),
                output_schema=ModelAnswer.model_json_schema(),
                frame_count=media_count,
                fps=info["fps"],
                cancel_event=cancel_event,
            )
        spans = parse_tags(raw, vocabulary, media_count)
        if count == media_count:
            return spans
        # Only selected training rows have annotation steps in older sparse Episodes.
        tags = []
        for tag in spans:
            start = bisect_left(indices, tag.start_step)
            end = bisect_left(indices, tag.end_step)
            if start < end:
                tags.append(tag.model_copy(update={"start_step": start, "end_step": end}))
        return tags

    if cancel_event is not None and cancel_event.is_set():
        raise failure(499, "MODEL_CANCELLED", "已停止标注")
    content = [
        {"type": "text", "text": json.dumps(context, ensure_ascii=False)},
        *sample_images(package, config, camera, relative, indices),
    ]
    if cancel_event is not None and cancel_event.is_set():
        raise failure(499, "MODEL_CANCELLED", "已停止标注")
    raw = completion(
        config, key, [{"role": "system", "content": system}, {"role": "user", "content": content}]
    )
    if cancel_event is not None and cancel_event.is_set():
        raise failure(499, "MODEL_CANCELLED", "已停止标注")
    return parse_tags(raw, vocabulary, package.receipt.data.frame_count)


def parse_tags(raw, vocabulary, count):
    try:
        answer = ModelAnswer.model_validate_json(raw)
        tags = []
        for span in answer.segments:
            label = vocabulary[span.label_id]
            if not span.start_step < span.end_step <= count:
                raise ValueError("invalid interval")
            tag_id = "model-label-" + hashlib.sha256(label.encode()).hexdigest()[:24]
            tags.append(
                AnnotationTag(
                    annotation_id=str(uuid4()),
                    tag_id=tag_id,
                    label=label,
                    path=(tag_id,),
                    start_step=span.start_step,
                    end_step=span.end_step,
                )
            )
        return tags
    except (KeyError, ValueError):
        raise failure(
            422, "MODEL_ANNOTATION_INVALID", "模型返回的标签或帧区间无效，本次结果未写入"
        ) from None
