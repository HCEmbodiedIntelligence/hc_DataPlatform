"""Store and recover the device timings of a specific native MCAP reference recording."""

import hashlib
import json
import re
from pathlib import Path
from urllib.parse import quote

from hc_data_platform.data_formats.depth_evidence import file_hash
from hc_data_platform.object_storage.immutable import MultipartImmutableWriter


_FILES = ("run.json", "deliveries.jsonl", "rows.jsonl")
_SCHEMA = "openarm-native-read-receipt/1"


def _prefix(scope, raw_sha256):
    if not re.fullmatch(r"[0-9a-f]{64}", raw_sha256) or len(scope) != 3 or not all(scope):
        raise ValueError("A scoped MCAP SHA-256 is required")
    return "/".join(("native-read-receipts", *("id-" + quote(s, safe="") for s in scope), raw_sha256))


def _read(storage, key):
    if storage.head(key) is None:
        return None
    return json.loads(b"".join(storage.read_chunks(key)))


def _claim(storage, key, value):
    current = _read(storage, key)
    if current is not None:
        return current
    try:
        storage.put_json(key, value, if_none_match=True)
        return value
    except Exception:
        # A simultaneous first publisher may have won the conditional write.
        current = _read(storage, key)
        if current is None:
            raise
        return current


def register_native_timing(storage, scope, raw_sha256, receipt_dir):
    """Register a compact receipt produced by a trusted reference run; never replace it."""
    prefix = _prefix(scope, raw_sha256)
    directory = Path(receipt_dir)
    manifest = json.loads((directory / "run.json").read_bytes())
    if (manifest.get("schema") != "native-mcap-cli/v1" or manifest.get("raw_sha256") != raw_sha256
            or manifest.get("input_error") is not None or not manifest.get("rows")):
        raise ValueError("Native reference does not identify a successful run of this MCAP")
    count = 0
    with (directory / "rows.jsonl").open() as rows:
        for line in rows:
            row = json.loads(line)
            if set(row) != {"frame_index", "read_ns"} or row["frame_index"] != count:
                raise ValueError("Expected only frame_index and read_ns in reference timing rows")
            count += 1
    if count != manifest["rows"]:
        raise ValueError("Native timing row count does not match run manifest")
    writer = MultipartImmutableWriter(storage)
    files = {}
    for name in _FILES:
        path = directory / name
        digest, size = file_hash(path), path.stat().st_size
        with path.open("rb") as data:
            writer.write_immutable(f"{prefix}/files/{digest}/{name}", data, size=size, sha256=digest)
        files[name] = {"sha256": digest, "size": size}
    entry = {"schema": _SCHEMA, "raw_sha256": raw_sha256, "files": files}
    if _claim(storage, f"{prefix}/reference.json", entry) != entry:
        raise ValueError("This MCAP already has a different canonical reference in this scope")
    return entry


def load_native_timing_for_raw(storage, scope, raw_sha256, destination, *, processing_id):
    """Freeze the reference (including its absence) on the first attempt of a job."""
    prefix = _prefix(scope, raw_sha256)
    job = "id-" + quote(str(processing_id), safe="")
    key = f"{prefix}/jobs/{job}.json"
    decision = _read(storage, key)
    if decision is None:
        decision = _claim(storage, key, {"reference": _read(storage, f"{prefix}/reference.json")})
    entry = decision["reference"]
    if entry is None:
        return None
    if (entry.get("schema") != _SCHEMA or entry.get("raw_sha256") != raw_sha256
            or set(entry.get("files", {})) != set(_FILES)):
        raise ValueError("Invalid immutable native timing manifest")
    directory = Path(destination)
    directory.mkdir(parents=True, exist_ok=False)
    for name in _FILES:
        metadata = entry["files"][name]
        digest, size = metadata["sha256"], metadata["size"]
        if not re.fullmatch(r"[0-9a-f]{64}", digest) or not isinstance(size, int) or size < 0:
            raise ValueError("Invalid native timing file receipt")
        observed = hashlib.sha256()
        with (directory / name).open("xb") as output:
            for block in storage.read_chunks(f"{prefix}/files/{digest}/{name}"):
                output.write(block)
                observed.update(block)
            if output.tell() != size or observed.hexdigest() != digest:
                raise ValueError(f"Native timing content differs from receipt: {name}")
    return directory
