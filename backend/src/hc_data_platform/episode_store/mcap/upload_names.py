"""Name MCAP exports from the uploaded MCAP bytes and their frozen file names."""

import hashlib
import re
import threading
import unicodedata
from collections import Counter, OrderedDict
from pathlib import Path

from ..selected_cache import original_reference

_MD5_CACHE_MAX = 16384
_MD5_CACHE_LOCK = threading.Lock()
_MD5_BY_SHA256: OrderedDict[str, str] = OrderedDict()


def _cache_get(sha256_hex: str) -> str | None:
    with _MD5_CACHE_LOCK:
        value = _MD5_BY_SHA256.get(sha256_hex)
        if value is not None:
            _MD5_BY_SHA256.move_to_end(sha256_hex)
        return value


def _cache_put(sha256_hex: str, md5_hex: str) -> None:
    with _MD5_CACHE_LOCK:
        _MD5_BY_SHA256[sha256_hex] = md5_hex
        _MD5_BY_SHA256.move_to_end(sha256_hex)
        while len(_MD5_BY_SHA256) > _MD5_CACHE_MAX:
            _MD5_BY_SHA256.popitem(last=False)


def _hash_blocks(blocks, expected_size: int, expected_sha256: str, checkpoint, *, copy_to=None) -> str:
    md5 = hashlib.md5(usedforsecurity=False)
    sha256 = hashlib.sha256()
    size = 0
    for block in blocks:
        checkpoint()
        size += len(block)
        if size > expected_size:
            raise ValueError("MCAP upload exceeds its frozen size")
        sha256.update(block)
        md5.update(block)
        if copy_to is not None:
            copy_to.write(block)
    if size != expected_size or sha256.hexdigest() != expected_sha256:
        raise ValueError("MCAP upload differs from its frozen receipt")
    return md5.hexdigest()


def _iter_file_chunks(path: Path, chunk_size: int = 1024 * 1024):
    with path.open("rb") as stream:
        while block := stream.read(chunk_size):
            yield block


def upload_stem(provenance, storage, checkpoint, digests, *, copy_to=None, local_path=None):
    original = original_reference(provenance).object
    path = provenance["source_object"]["path"].replace("\\", "/")
    name = Path(path).name
    if not name.lower().endswith(".mcap"):
        raise ValueError("MCAP upload name is missing from its source receipt")

    if copy_to is None and original.sha256 in digests:
        pass
    elif copy_to is None and (cached := _cache_get(original.sha256)) is not None:
        digests[original.sha256] = cached
    elif copy_to is None and local_path is not None and Path(local_path).is_file():
        md5_hex = _hash_blocks(
            _iter_file_chunks(Path(local_path)),
            original.size,
            original.sha256,
            checkpoint,
        )
        _cache_put(original.sha256, md5_hex)
        digests[original.sha256] = md5_hex
    else:
        md5_hex = _hash_blocks(
            storage.read_chunks(original.key),
            original.size,
            original.sha256,
            checkpoint,
            copy_to=copy_to,
        )
        _cache_put(original.sha256, md5_hex)
        digests[original.sha256] = md5_hex

    stem = unicodedata.normalize("NFC", name[:-5])
    stem = re.sub(r'[<>:"|?*\x00-\x1f\x7f]', "_", stem)
    if re.match(r"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])\.", stem, re.I):
        stem = "_" + stem
    # Leave space for the MD5 and the longest sidecar suffix on common filesystems.
    stem = stem.encode("utf-8")[:200].decode("utf-8", errors="ignore")
    return f"{stem}_{digests[original.sha256]}"


def name_members(root, members, stems):
    names = [stems[m["data"]["data_version_id"]] for m in members]
    counts = Counter(name.casefold() for name in names)
    for member, name in zip(members, names, strict=True):
        old = root / member["path"]
        directory = root / old.stem if counts[name.casefold()] > 1 else root
        directory.mkdir(exist_ok=True)
        target = directory / (name + ".mcap")
        old.rename(target)
        for suffix in ("-frames.json", "-normalization.json"):
            sidecar = old.with_name(old.stem + suffix)
            if sidecar.exists():
                sidecar.rename(directory / (name + suffix))
        member["path"] = target.relative_to(root).as_posix()
