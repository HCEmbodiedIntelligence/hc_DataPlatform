"""Host-side, single-session Responses proxy. The project credential stays here."""

import hashlib
import json
import secrets
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import ThreadingMixIn, UnixStreamServer
from urllib.parse import urlsplit

import httpx

_MAX_REQUEST = 32 * 1024**2
_MAX_RESPONSE = 32 * 1024**2


def responses_endpoint(endpoint: str) -> str:
    url = urlsplit(endpoint)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username is not None
        or url.password is not None
        or url.query
        or url.fragment
    ):
        raise ValueError("a complete HTTPS provider address is required")
    path = url.path.rstrip("/")
    if path.endswith("/chat/completions"):
        path = path.removesuffix("/chat/completions")
    if not path.endswith("/responses"):
        path += "/responses"
    return url._replace(path=path).geturl()


def _jpeg_digests(payload):
    # Code mode returns tool images under output; direct multimodal messages use content.
    digests = set()
    for item in payload.get("input") or []:
        if not isinstance(item, dict):
            continue
        parts = item.get("output") or item.get("content")
        if not isinstance(parts, list):
            continue
        for part in parts:
            if not isinstance(part, dict) or part.get("type") != "input_image":
                continue
            url = part.get("image_url")
            if isinstance(url, str) and url.startswith("data:image/jpeg;base64,"):
                encoded = url.removeprefix("data:image/jpeg;base64,")
                if encoded.isascii():
                    digests.add(hashlib.sha256(encoded.encode("ascii")).hexdigest())
    return digests


class ResponsesRelay(ThreadingMixIn, UnixStreamServer):
    # An upstream stalled in a socket read must not block the outer job deadline.
    daemon_threads = True

    def __init__(self, socket_path: Path, endpoint: str, model: str, key: str, deadline: float):
        self.endpoint = responses_endpoint(endpoint)
        self.model = model
        self.token = secrets.token_hex(32)
        self.key = key
        self.deadline = deadline
        self.requests = 0
        self.sent_digests = set()
        self.guard = threading.Lock()
        self.last_status = None
        super().__init__(str(socket_path), _Handler)

    def handle_error(self, request, client_address):
        # Never log request bodies, bearer tokens, provider responses or video bytes.
        pass


class _Handler(BaseHTTPRequestHandler):
    server: ResponsesRelay

    def log_message(self, format, *args):
        pass

    def do_POST(self):
        srv = self.server
        if self.path != "/v1/responses" or not secrets.compare_digest(
            self.headers.get("Authorization", ""), "Bearer " + srv.token
        ):
            self.send_error(403)
            return
        self.connection.settimeout(15)
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if n <= 0 or n > _MAX_REQUEST:
                self.send_error(413)
                return
            payload = json.loads(self.rfile.read(n))
        except (ValueError, OSError, RecursionError):
            self.send_error(400)
            return
        if not isinstance(payload, dict) or payload.get("model") != srv.model:
            self.send_error(400)
            return
        remaining = srv.deadline - time.monotonic()
        with srv.guard:
            if srv.requests >= 64 or remaining <= 0:
                self.send_error(429)
                return
            srv.requests += 1
        payload["store"] = False
        digests = _jpeg_digests(payload)
        response_started = False
        try:
            with (
                httpx.Client(
                    timeout=httpx.Timeout(min(remaining, 120), connect=12), follow_redirects=False
                ) as client,
                client.stream(
                    "POST",
                    srv.endpoint,
                    json=payload,
                    headers={
                        "Authorization": "Bearer " + srv.key,
                        "Accept": self.headers.get("Accept", "text/event-stream"),
                    },
                ) as response,
            ):
                srv.last_status = response.status_code
                if not response.is_success:
                    self.send_error(response.status_code if response.is_error else 502)
                    return
                self.send_response(response.status_code)
                self.send_header(
                    "Content-Type", response.headers.get("content-type", "application/json")
                )
                self.end_headers()
                response_started = True
                with srv.guard:
                    srv.sent_digests.update(digests)
                sent = 0
                for block in response.iter_bytes():
                    sent += len(block)
                    if sent > _MAX_RESPONSE or time.monotonic() > srv.deadline:
                        break
                    self.wfile.write(block)
                    self.wfile.flush()
        except (OSError, httpx.HTTPError):
            if not response_started:
                self.send_error(502)


@contextmanager
def relay(socket_path: Path, endpoint: str, model: str, key: str, deadline: float):
    with ResponsesRelay(socket_path, endpoint, model, key, deadline) as srv:
        # The only client runs inside the per-job network namespace.
        worker = threading.Thread(
            target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True
        )
        worker.start()
        try:
            yield srv
        finally:
            srv.shutdown()
            worker.join()
