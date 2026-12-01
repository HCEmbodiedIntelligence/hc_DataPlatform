"""DSW-managed coturn. manage.sh serializes initialization with its site lock."""
import configparser
import io
import ipaddress
import json
import os
import pwd
import re
import secrets
import socket
import struct
import sys
import tempfile
from pathlib import Path


def endpoint(value):
    ip = ipaddress.IPv4Address(value)
    if ip.is_unspecified or ip.is_multicast or ip.is_link_local or ip.is_loopback or ip.is_reserved:
        raise ValueError("Expected a unicast IPv4 address for the TURN endpoint")
    return str(ip)


def load(path):
    settings = json.loads(path.read_text())
    public = endpoint(settings["public_ip"])
    local = endpoint(settings["local_ip"])
    key = settings["secret"]
    if not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{64}", key):
        raise ValueError("Invalid managed TURN signing key")
    return public, local, key


def initialize(path, public, local):
    endpoints = endpoint(public), endpoint(local)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind((local, 0))
    if path.exists():
        if load(path)[:2] != endpoints:
            raise ValueError("A different TURN endpoint is already configured")
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as tmp:
        try:
            json.dump(dict(public_ip=public, local_ip=local, secret=secrets.token_hex(32)), tmp)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.link(tmp.name, path)
        finally:
            os.unlink(tmp.name)


def api_environment(public, key):
    urls = [f"turn:{public}:3478?transport={transport}" for transport in ("udp", "tcp")]
    return {"HC_TELEOPERATION_TURN_URLS": json.dumps(urls), "HC_TELEOPERATION_TURN_SECRET": key}


def coturn_config(public, local, key, home):
    lines = [
        "realm=hc-teleoperation", "use-auth-secret", f"static-auth-secret={key}",
        f"listening-ip={local}", f"relay-ip={local}", "listening-port=3478",
        "min-port=49160", "max-port=49200", "no-tcp-relay", "no-multicast-peers",
        "no-cli", "no-tls", "no-dtls", "fingerprint", "log-file=stdout",
        f"pidfile={home}/turnserver.pid", f"userdb={home}/turn.sqlite",
        "denied-peer-ip=0.0.0.0-0.255.255.255",
        "denied-peer-ip=10.0.0.0-10.255.255.255",
        "denied-peer-ip=100.64.0.0-100.127.255.255",
        "denied-peer-ip=127.0.0.0-127.255.255.255",
        "denied-peer-ip=169.254.0.0-169.254.255.255",
        "denied-peer-ip=172.16.0.0-172.31.255.255",
        "denied-peer-ip=192.168.0.0-192.168.255.255",
    ]
    if public != local:
        lines.append(f"external-ip={public}/{local}")
    # Allocations on this relay can exchange data even on a private network.
    lines.append(f"allowed-peer-ip={public}")
    return "\n".join(lines) + "\n"


def replace_private(path, text, group=None):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as tmp:
        try:
            tmp.write(text)
            tmp.flush()
            if group is not None:
                os.fchown(tmp.fileno(), 0, group)
                os.fchmod(tmp.fileno(), 0o640)
            os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def render(base, service_gid):
    public, local, key = load(base / "config/teleoperation-turn.json")
    run, runtime = base / "service", base / "runtime"
    api_path = run / "api.json"
    env = json.loads(api_path.read_text())
    env.update(api_environment(public, key))

    conf = configparser.RawConfigParser()
    supervisor_path = run / "supervisor.conf"
    conf.read_string(supervisor_path.read_text())
    # Keep every live program and its settings, including site-specific overrides.
    turn = dict(conf["program:web"])
    turn.update(command=f"{runtime}/venv/bin/python {runtime}/ctl/service.py turn",
                priority="15", stdout_logfile=str(run / "turn.log"))
    turn.pop("environment", None)
    conf["program:turn"] = turn
    api = conf["program:api"]
    marker = 'HC_DSW_MANAGED_TURN="1"'
    original = api.get("environment", "")
    if marker not in original.split(","):
        api["environment"] = ",".join(filter(None, (original, marker)))
    output = io.StringIO()
    conf.write(output, space_around_delimiters=False)
    replace_private(run / "turnserver.conf", coturn_config(public, local, key, base / "cache/service-home"), service_gid)
    replace_private(api_path, json.dumps(env))
    replace_private(supervisor_path, output.getvalue())


def is_listening(local):
    # STUN Binding needs no credentials and confirms UDP service on this interface.
    tx = secrets.token_bytes(12)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.settimeout(1)
        probe.connect((local, 3478))
        probe.send(struct.pack("!HHI", 1, 0, 0x2112A442) + tx)
        try:
            reply = probe.recv(1024)
        except OSError:
            return False
    return len(reply) >= 20 and reply[:2] == bytes.fromhex("0101") and reply[4:20] == bytes.fromhex("2112a442") + tx


if __name__ == "__main__":
    base = Path("/mnt/workspace/hc-platform")
    path = base / "config/teleoperation-turn.json"
    if sys.argv[1:2] == ["init"] and len(sys.argv) == 4:
        initialize(path, *sys.argv[2:])
    elif sys.argv[1:] == ["render"]:
        render(base, pwd.getpwnam("hcplatform").pw_gid)
    elif sys.argv[1:] == ["ready"]:
        sys.exit(0 if is_listening(load(path)[1]) else 1)
    else:
        raise SystemExit("Expected init ADVERTISED_IPV4 LOCAL_IPV4, render or ready")
