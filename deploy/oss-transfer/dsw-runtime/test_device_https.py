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
    host = HOST
    san = "DNS:" + HOST
    @classmethod
    def setUpClass(cls):
        cls.nginx = os.environ.get("NGINX") or shutil.which("nginx")
        if not cls.nginx:
            raise unittest.SkipTest("requires nginx with HTTP TLS support (or set NGINX)")
        temp = TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)
        cls.authority = f"[{cls.host}]" if ":" in cls.host else cls.host
        openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                "-subj", "/CN=Device gateway test CA", "-out", "ca.pem", "-keyout", "ca.key",
                "-addext", "basicConstraints=critical,CA:TRUE", cwd=cls.root)
        openssl("req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=Test intermediate",
                "-out", "issuer.csr", "-keyout", "issuer.key", cwd=cls.root)
        (cls.root / "ca-extensions").write_text("basicConstraints=critical,CA:TRUE,pathlen:0\n"
                                                "keyUsage=critical,keyCertSign,cRLSign\n")
        openssl("x509", "-req", "-in", "issuer.csr", "-CA", "ca.pem", "-CAkey", "ca.key",
                "-CAcreateserial", "-days", "1", "-extfile", "ca-extensions", "-out", "issuer.pem", cwd=cls.root)
        openssl("req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=" + cls.host,
                "-out", "leaf.csr", "-keyout", "leaf.key", cwd=cls.root)
        (cls.root / "extensions").write_text(
            "basicConstraints=critical,CA:FALSE\nextendedKeyUsage=serverAuth\nsubjectAltName=" + cls.san + "\n"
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
            sys.executable, str(SCRIPT), "--hostname", cls.host, "--port", str(cls.port),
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

    def request(self, method, path, body=b"", headers=None, hostname=None):
        conn = LoopbackHTTPS(hostname or self.host, self.port, timeout=3, context=self.trust)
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
            ("GET", "/api/v1/robot-ingest/private/../me", 404), ("GET", "/api/v1//robot-ingest/me", 404),
        ]:
            with self.subTest(method=method, path=path):
                self.assertEqual(self.request(method, path)[0], expected)
        self.assertEqual(self.request("GET", ME, headers={"Host": "other.example.test"})[0], 421)
        with self.assertRaises(ssl.SSLCertVerificationError):
            self.request("GET", ME, hostname="other.example.test")
        self.assertEqual(len(self.backend.calls), count)

    def raw_status(self, sni, request_target, host=None):
        # Trust the test chain; isolate the gateway's own SNI and Host decisions.
        context = ssl.create_default_context(cafile=str(self.root / "ca.pem"))
        context.check_hostname = False
        with socket.create_connection(("127.0.0.1", self.port), timeout=3) as sock:
            with context.wrap_socket(sock, server_hostname=sni) as tls:
                fields = [f"GET {request_target} HTTP/1.0", "Authorization: " + AUTH]
                if host is not None:
                    fields.append("Host: " + host)
                tls.sendall(("\r\n".join(fields) + "\r\n\r\n").encode("ascii"))
                with tls.makefile("rb") as response:
                    return int(response.readline().split()[1])

    def test_wrong_sni_never_proxies(self):
        count = len(self.backend.calls)
        self.assertEqual(self.raw_status("other.example.test", ME, self.authority), 421)
        self.assertEqual(len(self.backend.calls), count)

    def test_sni_optional_only_for_an_ip(self):
        self.assertEqual(self.raw_status(None, ME, self.authority), 421)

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


class IPGatewayTest(GatewayTest):
    # A documentation address in the certificate/Host; all sockets stay on loopback.
    host = "192.0.2.42"
    san = "IP:" + host

    def test_sni_optional_only_for_an_ip(self):
        self.assertEqual(self.raw_status(None, ME, self.authority), 200)
        self.assertEqual(self.raw_status(None, ME, f"{self.authority}:{self.port}"), 200)
        # Normal Python HTTPS verifies the IP SAN without sending a DNS SNI.
        self.assertEqual(self.request("GET", ME, headers={"Authorization": AUTH})[0], 200)
        count = len(self.backend.calls)
        for target, host in ((ME, None), (ME, "192.0.2.43"), (ME, "192.0.2.42.example.test"),
                             ("https://" + self.authority + ME, "other.example.test")):
            with self.subTest(target=target, host=host):
                self.assertEqual(self.raw_status(None, target, host), 421)
        self.assertEqual(len(self.backend.calls), count)

    def test_matching_ip_san_required_even_when_cn_matches(self):
        for name, extension in (("absent", ""), ("dns", "DNS:" + self.host), ("other-ip", "IP:192.0.2.43")):
            with self.subTest(san=extension):
                ext = self.root / (name + ".ext")
                ext.write_text("basicConstraints=CA:FALSE\nextendedKeyUsage=serverAuth\n" +
                               ("subjectAltName=" + extension + "\n" if extension else ""))
                leaf = self.root / (name + ".pem")
                openssl("x509", "-req", "-in", "leaf.csr", "-CA", "issuer.pem", "-CAkey", "issuer.key",
                        "-CAcreateserial", "-days", "1", "-extfile", str(ext), "-out", str(leaf), cwd=self.root)
                with leaf.open("ab") as stream:
                    stream.write((self.root / "issuer.pem").read_bytes())
                result = subprocess.run(self.cli + ["--fullchain", str(leaf)], capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, b"")


class IPv6GatewayTest(IPGatewayTest):
    host = "2001:db8::42"
    san = "IP:" + host


if __name__ == "__main__":
    unittest.main()
