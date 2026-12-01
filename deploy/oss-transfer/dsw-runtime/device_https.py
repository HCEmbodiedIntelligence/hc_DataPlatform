"""Render a standalone DSW nginx configuration for the robot HTTPS API."""

import argparse
import ipaddress
from pathlib import Path
import re
import subprocess


ROUTES = (
    ("GET", "/api/v1/robot-ingest/me"),
    ("POST", "/api/v1/robot-ingest/teleoperation/sync"),
    ("POST", "/api/v1/robot-ingest/connections:redeem"),
)
PLATFORM = "127.0.0.1:8089"


def pem_path(value):
    path = Path(value)
    if not path.is_absolute() or not path.is_file():
        raise argparse.ArgumentTypeError("expected an existing absolute PEM file")
    if not re.fullmatch(r"[\w ./+-]+", str(path)):
        raise argparse.ArgumentTypeError("unsupported character in PEM path")
    return path


def ip_literal(value):
    if "%" in value:
        raise ValueError("expected an unscoped IP address")
    return ipaddress.ip_address(value)


def host_name(value):
    try:
        return ip_literal(value)
    except ValueError:
        pass
    value = value.lower()
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if len(value) > 253 or not re.fullmatch(rf"{label}(?:\.{label})+", value) or re.fullmatch(r"[0-9.]+", value):
        raise argparse.ArgumentTypeError("expected a DNS hostname or IP address")
    return value


def render(host, listen, port, chain, key):
    address = f"[{listen}]" if listen.version == 6 else str(listen)
    ip_mode = not isinstance(host, str)
    authority = f"[{host}]" if isinstance(host, ipaddress.IPv6Address) else str(host)
    # Standard IP clients omit TLS SNI. In that case require an explicit matching
    # HTTP Host even for HTTP/1.0 and absolute-form targets (nginx $host has fallbacks).
    empty_sni = '\n        "" 1;' if ip_mode else ""
    raw_host_guard = (f'\n        if ($http_host !~* "^{re.escape(authority)}(:[0-9]+)?$") {{ return 421; }}'
                      if ip_mode else "")
    routes = []
    for method, path in ROUTES:
        # Match the original request target as well as nginx's normalized location.
        routes.append(f"""        location = {path} {{
            if ($request_uri != "{path}") {{ return 404; }}
            if ($request_method != {method}) {{ return 405; }}
            proxy_pass http://{PLATFORM}{path};
        }}""")
    return f"""worker_processes 1;
pid device-https.pid;
error_log stderr crit;
events {{ worker_connections 512; }}
http {{
    access_log off;
    server_tokens off;
    map $ssl_server_name $device_sni {{
        default 0;
        {host} 1;{empty_sni}
    }}
    client_body_temp_path device-body;
    proxy_temp_path device-proxy;
    fastcgi_temp_path device-fastcgi;
    uwsgi_temp_path device-uwsgi;
    scgi_temp_path device-scgi;
    server {{
        listen {address}:{port} ssl default_server;
        server_name {authority};
        ssl_certificate "{chain}";
        ssl_certificate_key "{key}";
        ssl_protocols TLSv1.2 TLSv1.3;
        if ($device_sni = 0) {{ return 421; }}
        if ($host != "{authority}") {{ return 421; }}{raw_host_guard}
        client_max_body_size 4m;
        proxy_http_version 1.1;
        proxy_request_buffering off;
        proxy_buffering off;
        proxy_hide_header Cache-Control;
        add_header Cache-Control "no-store" always;
        proxy_pass_request_headers off;
        proxy_set_header Host {PLATFORM};
        proxy_set_header Connection "";
        proxy_set_header Authorization $http_authorization;
        proxy_set_header Content-Type $http_content_type;
        proxy_set_header X-Forwarded-Proto https;

{chr(10).join(routes)}
        location / {{ return 404; }}
    }}
}}
"""


def main():
    parser = argparse.ArgumentParser(
        description="Print a standalone device HTTPS nginx config to stdout. "
                    "Supply the resulting file to nginx -t with a separate writable -p prefix."
    )
    parser.add_argument("--hostname", required=True, type=host_name, help="certificate DNS hostname or unbracketed IP literal")
    parser.add_argument("--fullchain", required=True, type=pem_path)
    parser.add_argument("--key", required=True, type=pem_path)
    parser.add_argument("--ca-file", type=pem_path, help="trusted CA bundle for a private PKI (default: system trust)")
    parser.add_argument("--listen-ip", type=ip_literal, default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8443)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("expected port 1..65535")
    # OpenSSL matches an IP by its binary iPAddress SAN (never by a DNS SAN or CN).
    # nginx -t additionally checks the key/certificate match on the deployment host.
    dns = isinstance(args.hostname, str)
    verify = ["openssl", "verify", "-purpose", "sslserver",
              "-verify_hostname" if dns else "-verify_ip", str(args.hostname)]
    if args.ca_file:
        verify += ["-CAfile", str(args.ca_file)]
    verify += ["-untrusted", str(args.fullchain), str(args.fullchain)]
    if subprocess.run(verify, stdout=subprocess.DEVNULL).returncode:
        parser.error("certificate validity, identity or issuer trust check failed")
    # Modern clients verify DNS identities in subjectAltName, not a legacy CN.
    if dns:
        san = subprocess.run(
            ["openssl", "x509", "-in", str(args.fullchain), "-noout", "-ext", "subjectAltName"],
            capture_output=True, text=True,
        )
        if san.returncode or not re.search(r"(?:^|,)\s*DNS:[^,\s]+", san.stdout, re.MULTILINE):
            parser.error("certificate requires a DNS subjectAltName")
    print(render(args.hostname, args.listen_ip, args.port, args.fullchain, args.key), end="")


if __name__ == "__main__":
    main()
