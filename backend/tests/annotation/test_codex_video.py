import base64
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest

from hc_data_platform.annotation import codex_video
from hc_data_platform.annotation.internal import codex_responses, codex_video_tool
from hc_data_platform.core.errors import ProblemException


@pytest.mark.parametrize(
    ("configured", "resolved"),
    [
        ("https://gateway.test", "https://gateway.test/responses"),
        ("https://gateway.test/v1/", "https://gateway.test/v1/responses"),
        ("https://gateway.test/p/v1/chat/completions", "https://gateway.test/p/v1/responses"),
        ("https://gateway.test/responses", "https://gateway.test/responses"),
    ],
)
def test_responses_route(configured, resolved):
    assert codex_video.responses_endpoint(configured) == resolved


@pytest.mark.parametrize(
    "value", ["http://gateway.test", "https://user@gateway.test", "https://gateway.test/#a"]
)
def test_responses_route_rejects_ambiguous_destinations(value):
    with pytest.raises(ValueError):
        codex_video.responses_endpoint(value)


@pytest.mark.parametrize("bad_frames", [[], [True], [1.0], [-1], [5], list(range(11))])
def test_tool_rejects_invalid_indices(bad_frames):
    with pytest.raises(ValueError):
        codex_video_tool.frame_indices({"frames": bad_frames}, 5)


@pytest.fixture
def video(tmp_path):
    if not Path("/usr/bin/ffmpeg").exists():
        pytest.skip("FFmpeg is required to create the RGB fixture")
    path = tmp_path / "color.mp4"
    subprocess.run(
        [
            "/usr/bin/ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=red:s=32x24:d=1:r=2",
            "-f",
            "lavfi",
            "-i",
            "color=blue:s=32x24:d=1:r=2",
            "-filter_complex",
            "concat=n=2:v=1:a=0",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(path),
        ],
        check=True,
    )
    return path


def test_decodes_requested_rgb_indices_and_records_hashes(video, tmp_path, monkeypatch):
    record = tmp_path / "hashes"
    monkeypatch.setattr(codex_video_tool, "VIDEO", str(video))
    monkeypatch.setattr(codex_video_tool, "RECEIPTS", str(record))
    indices = codex_video_tool.frame_indices({"frames": [3, 1, 3]}, 4)
    parts = codex_video_tool.inspect_video(indices, 2)
    assert [p["text"] for p in parts[0::2]] == [
        "Frame 1 at 0.5000 seconds.",
        "Frame 3 at 1.5000 seconds.",
    ]
    colors = []
    hashes = []
    for part in parts[1::2]:
        encoded = part["data"]
        pixel = subprocess.run(
            [
                "/usr/bin/ffmpeg",
                "-v",
                "error",
                "-f",
                "mjpeg",
                "-i",
                "pipe:0",
                "-vf",
                "scale=1:1",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "pipe:1",
            ],
            input=base64.b64decode(encoded),
            capture_output=True,
            check=True,
        ).stdout
        colors.append(pixel.index(max(pixel)))
        hashes.append(hashlib.sha256(encoded.encode()).hexdigest())
    assert colors == [0, 2]
    assert record.read_text().splitlines() == hashes


def _events(item, number):
    response = {
        "id": f"resp_{number}",
        "object": "response",
        "model": "gpt-6.2-astra",
        "status": "completed",
        "output": [item],
        "usage": {"input_tokens": 10, "output_tokens": 10, "total_tokens": 20},
    }
    events = [
        {
            "type": "response.created",
            "response": {**response, "status": "in_progress", "output": []},
        },
        {"type": "response.output_item.added", "output_index": 0, "item": item},
        {"type": "response.output_item.done", "output_index": 0, "item": item},
        {"type": "response.completed", "response": response},
    ]
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        content="".join("data: " + json.dumps(event) + "\n\n" for event in events),
    )


@pytest.mark.parametrize("request_images", [True, False])
def test_native_cli_rgb_evidence_with_mock_provider(video, monkeypatch, request_images):
    if not os.getenv("HC_CODEX_VIDEO_BIN") or not shutil.which(
        os.getenv("HC_CODEX_VIDEO_BWRAP", "bwrap")
    ):
        pytest.skip(
            "native Codex and unprivileged bubblewrap required for the CLI integration test"
        )
    requests = []

    def respond(request):
        data = json.loads(request.content)
        requests.append(data)
        assert request.url == "https://gateway.test/v1/responses"
        assert request.headers["authorization"] == "Bearer synthetic-provider-credential"
        assert data["store"] is False
        if request_images and len(requests) == 1:
            return _events(
                {
                    "id": "ct_1",
                    "type": "custom_tool_call",
                    "call_id": "call_1",
                    "namespace": "functions",
                    "name": "exec",
                    "status": "completed",
                    "input": "const r=await tools.mcp__rgb__inspect_video({frames:[1,3]}); "
                    "for(const item of r.content){if(item.type==='image') image(item);}",
                },
                1,
            )
        return _events(
            {
                "id": "msg_2",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": "{}", "annotations": []}],
            },
            2,
        )

    client = httpx.Client
    monkeypatch.setattr(
        codex_responses.httpx,
        "Client",
        lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs),
    )
    kwargs = {
        "video_path": video,
        "endpoint": "https://gateway.test/v1",
        "model": "gpt-6.2-astra",
        "api_key": "synthetic-provider-credential",
        "prompt": "Describe the observed colors.",
        "output_schema": {"type": "object", "properties": {}, "additionalProperties": False},
        "frame_count": 4,
        "fps": 2,
    }
    if request_images:
        assert json.loads(codex_video.run_video_annotation(**kwargs)) == {}
        assert len(requests) == 2
        assert len(codex_responses._jpeg_digests(requests[-1])) == 2
    else:
        with pytest.raises(ProblemException) as failure:
            codex_video.run_video_annotation(**kwargs)
        assert failure.value.problem.code == "MODEL_VIDEO_NOT_INSPECTED"
