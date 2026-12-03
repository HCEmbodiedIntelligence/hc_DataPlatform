"""Sandbox-only entrypoints. stdlib and /usr/bin/ffmpeg are the only dependencies."""

import base64
import hashlib
import json
import os
import selectors
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from socketserver import BaseRequestHandler, ThreadingTCPServer

VIDEO = "/work/episode.mp4"
SOCKET = "/cli/responses.sock"
RECEIPTS = "/session/frames.sha256"
PORT = 18281
TOOL_NAME = "inspect_video"
MAX_FRAMES_PER_CALL = 10


class _Forward(BaseRequestHandler):
    """Pass loopback HTTP to the single, read-only-mounted host socket."""

    def handle(self):
        with socket.socket(socket.AF_UNIX) as upstream, selectors.DefaultSelector() as poll:
            upstream.connect(SOCKET)
            poll.register(self.request, selectors.EVENT_READ, upstream)
            poll.register(upstream, selectors.EVENT_READ, self.request)
            while poll.get_map():
                events = poll.select(timeout=155)
                if not events:
                    break
                for key, _ in events:
                    data = key.fileobj.recv(65536)
                    if data:
                        key.data.sendall(data)
                    else:
                        poll.unregister(key.fileobj)
                        key.data.shutdown(socket.SHUT_WR)


def start_cli(args):
    with ThreadingTCPServer(("127.0.0.1", PORT), _Forward) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            return subprocess.call(["/cli/codex", *args])
        finally:
            server.shutdown()


def frame_indices(arguments, count):
    items = arguments.get("frames") if isinstance(arguments, dict) else None
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_FRAMES_PER_CALL:
        raise ValueError("Request 1–10 integer frame indices.")
    if any(type(i) is not int or not 0 <= i < count for i in items):
        raise ValueError(f"Frame indices must be integers from 0 to {count - 1}.")
    return sorted(set(items))


def inspect_video(indices, fps):
    # Decode by frame index, including non-keyframes; presentation time seeking can be off by one.
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        pattern = str(Path(directory) / "%03d.jpg")
        selection = "+".join(rf"eq(n\,{i})" for i in indices)
        subprocess.run(
            [
                "/usr/bin/ffmpeg",
                "-nostdin",
                "-loglevel",
                "error",
                "-protocol_whitelist",
                "file,pipe",
                "-threads",
                "2",
                "-filter_threads",
                "2",
                "-max_alloc",
                "134217728",
                "-f",
                "mov",
                "-i",
                VIDEO,
                "-map",
                "0:v:0",
                "-an",
                "-sn",
                "-dn",
                "-vf",
                f"select={selection},scale=640:480:force_original_aspect_ratio=decrease",
                "-vsync",
                "vfr",
                "-frames:v",
                str(len(indices)),
                "-q:v",
                "4",
                "-threads",
                "1",
                pattern,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=min(240, 60 + indices[-1] / fps),
        )
        content = []
        for number, idx in enumerate(indices, 1):
            path = Path(directory) / f"{number:03d}.jpg"
            if not path.is_file() or not 0 < path.stat().st_size <= 1024**2:
                raise ValueError("Cannot read the requested frame from the RGB MP4.")
            encoded = base64.b64encode(path.read_bytes())
            with open(RECEIPTS, "a", encoding="ascii") as receipts:
                receipts.write(hashlib.sha256(encoded).hexdigest() + "\n")
            content.extend(
                [
                    {"type": "text", "text": f"Frame {idx} at {idx / fps:.4f} seconds."},
                    {"type": "image", "mimeType": "image/jpeg", "data": encoded.decode("ascii")},
                ]
            )
        return content


def reply(method, params, metadata):
    count, fps = metadata["frame_count"], metadata["fps"]
    if method == "initialize":
        return {
            "protocolVersion": params.get("protocolVersion", "2024-11-05"),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "episode-rgb", "version": "1"},
        }
    if method == "tools/list":
        return {
            "tools": [
                {
                    "name": TOOL_NAME,
                    "description": f"View RGB images at selected zero-based frames of the MP4 "
                    f"({count} frames at {fps:g} fps). Inspect the full timeline "
                    "and request images near action boundaries as needed.",
                    "annotations": {
                        "readOnlyHint": True,
                        "destructiveHint": False,
                        "openWorldHint": False,
                        "idempotentHint": True,
                    },
                    "inputSchema": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["frames"],
                        "properties": {
                            "frames": {
                                "type": "array",
                                "minItems": 1,
                                "maxItems": MAX_FRAMES_PER_CALL,
                                "items": {"type": "integer", "minimum": 0, "maximum": count - 1},
                            }
                        },
                    },
                }
            ]
        }
    if method == "tools/call" and params.get("name") == TOOL_NAME:
        try:
            indices = frame_indices(params.get("arguments"), count)
            return {"content": inspect_video(indices, fps)}
        except (ValueError, OSError, subprocess.SubprocessError) as ex:
            message = str(ex) if isinstance(ex, ValueError) else "Could not decode the RGB video."
            return {"content": [{"type": "text", "text": message}], "isError": True}
    empty_lists = {
        "resources/list": "resources",
        "resources/templates/list": "resourceTemplates",
        "prompts/list": "prompts",
    }
    if method in empty_lists:
        return {empty_lists[method]: []}
    if method == "ping":
        return {}
    raise KeyError("unknown method")


def serve_tools():
    metadata = json.loads(Path("/work/media.json").read_text())
    for line in sys.stdin:
        msg = json.loads(line)
        if "id" not in msg:
            continue
        try:
            result = {"result": reply(msg.get("method"), msg.get("params", {}), metadata)}
        except KeyError:
            result = {"error": {"code": -32601, "message": "Method or tool does not exist"}}
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], **result}), flush=True)


if __name__ == "__main__":
    if sys.argv[1:] == ["mcp"]:
        serve_tools()
    elif sys.argv[1:2] == ["cli"]:
        # The CLI gets only a throwaway local token. Its environment never contains the API key.
        os.umask(0o077)
        raise SystemExit(start_cli(sys.argv[2:]))
    else:
        raise SystemExit(2)
