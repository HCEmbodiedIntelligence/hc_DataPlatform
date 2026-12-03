"""Read an HC recorder directory as one immutable, image-bearing MCAP input."""

import hashlib
import json
import re
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from hc_data_platform.continuous_recordings.takeovers import add_bundle_takeovers
from hc_data_platform.continuous_recordings.topic_video import VERSION, restore
from hc_data_platform.object_storage.immutable import MultipartImmutableWriter
from hc_data_platform.storage.oss_zip import is_member

from .mcap_reference import materialize, receipt_key
from .mcap_workspace import mcap_workspace

OPTIONAL_FILES = {"correction.json", "intervention-session.json", "takeovers.json"}


def bundle_members(source_path, paths):
    source = PurePosixPath(source_path)
    if source.name != "raw.mcap":
        return {}
    prefix = source.parent.as_posix() + "/" if source.parent.parts else ""
    members = {}
    for path in paths:
        if not path.startswith(prefix):
            continue
        relative = path[len(prefix) :]
        if relative in {
            "raw.mcap",
            "session.json",
            "manifest.json",
            *OPTIONAL_FILES,
        } or relative.startswith("videos/"):
            normalized = PurePosixPath(relative)
            if ".." in normalized.parts or "\\" in relative or normalized.as_posix() != relative:
                raise ValueError("unsafe topic-video member path")
            members[relative] = path
    if not {"session.json", "manifest.json"} <= members.keys():
        return {}
    return members


def restore_bundle(root, destination, progress=lambda: None):
    for name in ("manifest.json", "session.json"):
        if (root / name).stat().st_size > 16 * 1024**2:
            raise ValueError(f"topic-video {name} exceeds size limit")
    manifest = json.loads((root / "manifest.json").read_bytes())
    session = json.loads((root / "session.json").read_bytes())
    canonical = json.dumps(
        session, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    if (
        session.get("schema_version") != VERSION
        or manifest.get("state") != "completed"
        or manifest.get("session_sha256") != hashlib.sha256(canonical.encode()).hexdigest()
    ):
        raise ValueError("invalid topic-video session or incomplete recording manifest")
    entries = manifest["committed"]
    inventory = {entry["path"]: entry for entry in entries}
    expected = {"raw.mcap", *(video["path"] for video in session["videos"])}
    expected.update(name for name in OPTIONAL_FILES if (root / name).exists())
    if len(inventory) != len(entries) or set(inventory) != expected:
        raise ValueError("topic-video assets differ from committed inventory")
    for relative, receipt in inventory.items():
        path = root / relative
        if (
            not path.resolve().is_relative_to(root.resolve())
            or not path.is_file()
            or path.stat().st_size != receipt["size_bytes"]
        ):
            raise ValueError("missing or invalid topic-video asset: " + relative)
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            while block := stream.read(1024**2):
                digest.update(block)
                progress()
        if digest.hexdigest() != receipt["sha256"]:
            raise ValueError("topic-video asset checksum mismatch: " + relative)
    return restore(root, destination, progress)


def recover_zip_members(storage, registered, prefix):
    """Legacy ZIP imports registered only raw.mcap. Bind companions to that exact ZIP version."""
    locator, path = registered["object_key"], registered["path"]
    if (
        not registered.get("verification_key")
        or PurePosixPath(path).name != "raw.mcap"
        or not is_member(locator)
    ):
        return {}
    inventory = storage.zip_sources.inventory(locator.split("#zip=", 1)[0])
    files = {entry["path"]: entry for entry in inventory["files"]}
    raw = files.get(path)
    etag = registered["source_etag"]
    if (
        inventory["archive"]["etag"] != etag
        or not raw
        or raw["object_key"] != locator
        or raw["size"] != registered["size"]
    ):
        raise ValueError("OSS_IMPORT_SOURCE_CHANGED: registered ZIP or raw.mcap has changed")
    members = {}
    for relative, member_path in bundle_members(path, files).items():
        entry = files[member_path]
        if entry["etag"] != etag:
            raise ValueError(
                "OSS_IMPORT_SOURCE_CHANGED: recording members must share one ZIP version"
            )
        if relative == "raw.mcap":
            members[relative] = {
                k: registered[k]
                for k in ("path", "size", "object_key", "sha256", "source_etag", "verification_key")
            }
        else:
            members[relative] = dict(
                path=member_path,
                size=entry["size"],
                object_key=entry["object_key"],
                sha256=None,
                source_etag=etag,
                verification_key=receipt_key(prefix, member_path),
            )
    return members


def projected_source(storage, registered, prefix, snapshot, cfg, checkpoint):
    """Freeze the projection used by native readers. Raw still owns every uploaded member."""
    if frozen := registered.get("projection"):
        sha = frozen["sha256"]
        if (
            not re.fullmatch(r"[0-9a-f]{64}", sha)
            or frozen["object_key"] != f"{prefix}/{sha}/restored.mcap"
            or frozen["path"] != registered["path"]
        ):
            raise ValueError("topic-video projection differs from its registered input")
        if storage.head(frozen["object_key"]) is not None:
            return frozen
    members = registered.get("bundle_members") or (frozen or {}).get("recovered_bundle_members")
    if not members:
        members = recover_zip_members(storage, registered, prefix)
        if not members:
            return None
    if any(members[name]["size"] > 16 * 1024**2 for name in ("session.json", "manifest.json")):
        raise ValueError("topic-video descriptor exceeds size limit")
    with (
        mcap_workspace(
            sum(item["size"] for item in members.values()), checkpoint, needs_source=True
        ),
        TemporaryDirectory(prefix="topic-video-input-") as tmp,
    ):
        root = Path(tmp) / "bundle"
        for relative, item in members.items():
            target = root / relative
            if not target.resolve().is_relative_to(root.resolve()):
                raise ValueError("unsafe topic-video member path")
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("wb") as stream:
                materialize(storage, item, stream, checkpoint)
        session = json.loads((root / "session.json").read_bytes())
        if session.get("schema_version") != VERSION:
            return None
        if session.get("capture_snapshot") and session["capture_snapshot"] != snapshot:
            raise ValueError("CAPTURE_SNAPSHOT_MISMATCH: bundled recording uses a different plan")
        decoded = restore_bundle(root, Path(tmp) / "restored.mcap", checkpoint)
        evidence = {"clock": "mcap_log_time"}
        add_bundle_takeovers(root, cfg.postprocessing_rules, evidence)
        with decoded.open("rb") as stream:
            sha = hashlib.file_digest(stream, "sha256").hexdigest()
            if frozen and sha != frozen["sha256"]:
                raise ValueError("rebuilt topic-video projection differs from its frozen digest")
            key = f"{prefix}/{sha}/restored.mcap"
            size = decoded.stat().st_size
            stream.seek(0)
            MultipartImmutableWriter(storage).write_immutable(
                key, stream, size=size, sha256=sha, checkpoint=checkpoint
            )
        return {
            "path": registered["path"],
            "object_key": key,
            **(
                {"recovered_bundle_members": members}
                if not registered.get("bundle_members")
                else {}
            ),
            "size": size,
            "sha256": sha,
            "bundle_takeovers": [list(pair) for pair in evidence["takeover_intervals_ns"]]
            if "takeover_intervals_ns" in evidence
            else None,
        }
