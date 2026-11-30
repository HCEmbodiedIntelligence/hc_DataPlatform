"""Raw receipts must survive worker retries and cleanup of a failed projection."""

import hashlib
import io
import json
from types import SimpleNamespace

import pytest
from mcap.writer import Writer

from hc_data_platform.lerobot_imports.mcap_processing import _registered_identity, mcap_document
from hc_data_platform.lerobot_imports.topic_video_source import projected_source
from hc_data_platform.object_storage.memory import InMemoryObjectStorage


def test_replay_and_rebuild_use_same_recording_files():
    source = io.BytesIO()
    writer = Writer(source)
    writer.start()
    channel = writer.register_channel("/state", "json", 0)
    writer.add_message(channel, 1, b"{}", 1)
    writer.finish()
    session = b'{"schema_version":"hc-topic-video/v1","videos":[]}'
    raw = source.getvalue()
    manifest = dict(
        state="completed",
        session_sha256=hashlib.sha256(session).hexdigest(),
        committed=[
            dict(path="raw.mcap", size_bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
        ],
    )
    files = {}
    storage = InMemoryObjectStorage()
    for path, body in {
        "one/raw.mcap": raw,
        "one/session.json": session,
        "one/manifest.json": json.dumps(manifest).encode(),
        "two/raw.mcap": b"other recording",
    }.items():
        key = "upload/" + path
        storage.put_bytes(key, body, if_none_match=True)
        files[path] = dict(
            path=path, size=len(body), sha256=hashlib.sha256(body).hexdigest(), object_key=key
        )
    registered = mcap_document(
        files["one/raw.mcap"], files, SimpleNamespace(storage_prefix="upload")
    )
    cfg = SimpleNamespace(postprocessing_rules=None)

    def project(entry):
        return projected_source(storage, entry, "derived/one", None, cfg, lambda: None)

    frozen = project(registered)
    saved = {**registered, "projection": frozen}
    assert _registered_identity(saved) == registered
    assert set(saved["bundle_members"]) == {"raw.mcap", "manifest.json", "session.json"}
    assert project(saved) == frozen
    storage.delete_object(frozen["object_key"])
    assert project(saved) == frozen
    with pytest.raises(ValueError, match="registered input"):
        project({**saved, "projection": {**frozen, "object_key": "other/object"}})
