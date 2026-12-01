"""Integration checks using nginx, a throwaway test CA, and a loopback API stub."""

from http.client import HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest


SCRIPT = Path(__file__).with_name("device_https.py")
HOST = "device.example.test"
ME = "/api/v1/robot-ingest/me"
SYNC = "/api/v1/robot-ingest/teleoperation/sync"
REDEEM = "/api/v1/robot-ingest/connections:redeem"
AUTH = "Bearer fixture-device"


class Stub(BaseHTTPRequestHandler):
    def do_GET(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        headers = dict(self.headers.items())
        self.server.calls.append((self.command, self.path, raw, headers))
        if self.path == REDEEM:
            status = 200 if raw == b'{"ticket":"fixture"}' else 403
        else:
            status = 200 if headers.get("Authorization") == AUTH else 401
        body = json.dumps({"stub": status}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_POST = do_GET

    def log_message(self, *args):
        pass


class LoopbackHTTPS(HTTPSConnection):
    def connect(self):
        sock = socket.create_connection(("127.0.0.1", self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def openssl(*args, cwd):
    subprocess.run(["openssl", *args], cwd=cwd, check=True, capture_output=True)


class GatewayTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.nginx = os.environ.get("NGINX") or shutil.which("nginx")
        if not cls.nginx:
            raise unittest.SkipTest("requires nginx with HTTP TLS support (or set NGINX)")
        temp = TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)
        openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                "-subj", "/CN=Device gateway test CA", "-out", "ca.pem", "-keyout", "ca.key",
                "-addext", "basicConstraints=critical,CA:TRUE", cwd=cls.root)
        openssl("req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=Test intermediate",
                "-out", "issuer.csr", "-keyout", "issuer.key", cwd=cls.root)
        (cls.root / "ca-extensions").write_text("basicConstraints=critical,CA:TRUE,pathlen:0\n"
                                                "keyUsage=critical,keyCertSign,cRLSign\n")
        openssl("x509", "-req", "-in", "issuer.csr", "-CA", "ca.pem", "-CAkey", "ca.key",
                "-CAcreateserial", "-days", "1", "-extfile", "ca-extensions", "-out", "issuer.pem", cwd=cls.root)
        openssl("req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=" + HOST,
                "-out", "leaf.csr", "-keyout", "leaf.key", cwd=cls.root)
        (cls.root / "extensions").write_text(
            "basicConstraints=critical,CA:FALSE\nextendedKeyUsage=serverAuth\nsubjectAltName=DNS:" + HOST + "\n"
        )
        openssl("x509", "-req", "-in", "leaf.csr", "-CA", "issuer.pem", "-CAkey", "issuer.key",
                "-CAcreateserial", "-days", "1", "-extfile", "extensions", "-out", "leaf.pem", cwd=cls.root)

        (cls.root / "fullchain.pem").write_bytes(
            (cls.root / "leaf.pem").read_bytes() + (cls.root / "issuer.pem").read_bytes()
        )
        cls.trust = ssl.create_default_context(cafile=str(cls.root / "ca.pem"))
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            cls.port = probe.getsockname()[1]
        cls.cli = [
            sys.executable, str(SCRIPT), "--hostname", HOST, "--port", str(cls.port),
            "--fullchain", str(cls.root / "fullchain.pem"), "--key", str(cls.root / "leaf.key"),
            "--ca-file", str(cls.root / "ca.pem"),
        ]
        config = subprocess.check_output(cls.cli, text=True)
        cls.canonical = config
        cls.file = cls.root / "nginx.conf"
        cls.file.write_text(config)
        cls.launch = [cls.nginx, "-p", str(cls.root) + "/", "-c", str(cls.file)]
        subprocess.run(cls.launch + ["-t"], check=True, capture_output=True)

        # Keep normal test discovery safe on machines that already run DSW's 8089.
        cls.backend = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
        cls.backend.calls = []
        cls.addClassCleanup(cls.backend.server_close)
        threading.Thread(target=cls.backend.serve_forever, daemon=True).start()
        cls.addClassCleanup(cls.backend.shutdown)
        cls.file.write_text(config.replace("127.0.0.1:8089", f"127.0.0.1:{cls.backend.server_port}"))
        cls.proc = subprocess.Popen(cls.launch + ["-g", "daemon off;"], stderr=subprocess.DEVNULL)
        cls.addClassCleanup(cls.stop_nginx)
        for _ in range(100):
            if cls.proc.poll() is not None:
                raise RuntimeError("nginx exited before HTTPS became available")
            try:
                with socket.create_connection(("127.0.0.1", cls.port), .1):
                    break
            except OSError:
                time.sleep(.02)
        else:
            raise TimeoutError("nginx did not listen")

    @classmethod
    def stop_nginx(cls):
        if cls.proc.poll() is None:
            cls.proc.terminate()
        cls.proc.wait(timeout=5)

    def request(self, method, path, body=b"", headers=None, hostname=HOST):
        conn = LoopbackHTTPS(hostname, self.port, timeout=3, context=self.trust)
        try:
            conn.request(method, path, body, headers or {})
            response = conn.getresponse()
            self.assertEqual(response.getheader("Cache-Control"), "no-store")
            return response.status, response.read()
        finally:
            conn.close()

    def test_routes_and_upstream_authentication(self):
        self.assertIn(f"listen 127.0.0.1:{self.port} ssl", self.canonical)
        for path in (ME, SYNC, REDEEM):
            self.assertIn(f"proxy_pass http://127.0.0.1:8089{path};", self.canonical)
        self.assertEqual(self.request("GET", ME)[0], 401)
        self.assertEqual(self.request("POST", SYNC, b"{}")[0], 401)
        self.assertEqual(self.request("POST", REDEEM, b"{}")[0], 403)
        for method, path, body in (("GET", ME, b""), ("POST", SYNC, b'{"name":"fixture"}'),
                                   ("POST", REDEEM, b'{"ticket":"fixture"}')):
            headers = {"Content-Type": "application/json", "Cookie": "fixture",
                       "X-Forwarded-For": "192.0.2.4", "X-Forwarded-Proto": "http"}
            if path != REDEEM:
                headers["Authorization"] = AUTH
            self.assertEqual(self.request(method, path, body, headers), (200, b'{"stub": 200}'))
            verb, uri, actual, passed = self.backend.calls[-1]
            self.assertEqual((verb, uri, actual), (method, path, body))
            self.assertEqual(passed.get("Authorization"), headers.get("Authorization"))
            self.assertEqual(passed.get("Content-Type"), "application/json")
            self.assertEqual(passed.get("X-Forwarded-Proto"), "https")
            self.assertNotIn("Cookie", passed)
            self.assertNotIn("X-Forwarded-For", passed)

    def test_closed_routes_methods_and_authority(self):
        count = len(self.backend.calls)
        for method, path, expected in [
            ("HEAD", ME, 405), ("POST", ME, 405), ("GET", SYNC, 405),
            ("PUT", REDEEM, 405), ("OPTIONS", SYNC, 405), ("GET", ME + "/", 404),
            ("GET", ME + "?query=fixture", 404), ("GET", "/api/v1/robot-ingest/tasks", 404),
            ("GET", "/health/ready", 404), ("GET", "/", 404),
        ]:
            with self.subTest(method=method, path=path):
                self.assertEqual(self.request(method, path)[0], expected)
        self.assertEqual(self.request("GET", ME, headers={"Host": "other.example.test"})[0], 421)
        with self.assertRaises(ssl.SSLCertVerificationError):
            self.request("GET", ME, hostname="other.example.test")
        self.assertEqual(len(self.backend.calls), count)

    def test_mismatched_private_key_rejected_by_nginx(self):
        path = self.root / "bad-key.conf"
        path.write_text(self.canonical.replace(str(self.root / "leaf.key"), str(self.root / "ca.key")))
        checked = subprocess.run([self.nginx, "-p", str(self.root) + "/", "-c", str(path), "-t"],
                                 capture_output=True)
        self.assertNotEqual(checked.returncode, 0)

    def test_certificate_identity_and_trust_required(self):
        for args in (self.cli + ["--hostname", "other.example.test"], self.cli[:-2]):
            rejection = subprocess.run(args, capture_output=True)
            self.assertNotEqual(rejection.returncode, 0)
            self.assertEqual(rejection.stdout, b"")


if __name__ == "__main__":
    unittest.main()
