import hashlib
from types import SimpleNamespace

import pytest

from hc_data_platform.episode_store.export_formats import from_archive, get_format
from hc_data_platform.episode_store.mcap.upload_names import name_members, upload_stem


def receipt(path, data):
    sha = hashlib.sha256(data).hexdigest()
    return {
        "source_object": dict(path=path, object_key="original", size=len(data), sha256=sha),
        "selected_mcap": {"source_sha256": sha},
    }


def test_original_member_bytes_and_name_are_independent_of_output(tmp_path):
    blocks = [b"original", b" bytes"]
    reads = []

    def chunks(key):
        reads.append(key)
        return iter(blocks)

    storage = SimpleNamespace(read_chunks=chunks)
    origin = receipt("inside.zip/camera.v2.MCAP", b"original bytes")
    cache = {}
    name = upload_stem(origin, storage, lambda: None, cache)
    assert name == "camera.v2_" + hashlib.md5(b"original bytes", usedforsecurity=False).hexdigest()
    origin["source_object"]["path"] = "other/upload.mcap"
    alias = upload_stem(origin, storage, lambda: None, cache)
    assert reads == ["original"]
    members = []
    stems = {"first": name, "second": alias}
    for index, source in enumerate(("first", "first", "second")):
        old = f"episode-{index:06d}"
        for ext in (".mcap", "-frames.json", "-normalization.json"):
            (tmp_path / (old + ext)).write_text(str(index))
        members.append({"path": old + ".mcap", "data": {"data_version_id": source}})
    name_members(tmp_path, members, stems)
    expected = [f"episode-000000/{name}", f"episode-000001/{name}", alias]
    for index, stem in enumerate(expected):
        assert members[index]["path"] == stem + ".mcap"
        for suffix in (".mcap", "-frames.json", "-normalization.json"):
            assert (tmp_path / (stem + suffix)).read_text() == str(index)


def test_corrupt_original_cannot_supply_a_digest():
    origin = receipt("file.mcap", b"abc")
    with pytest.raises(ValueError, match="frozen receipt"):
        upload_stem(origin, SimpleNamespace(read_chunks=lambda key: [b"xyz"]), lambda: None, {})


def test_named_exports_have_separate_cache_identity(monkeypatch):
    from hc_data_platform.episode_store import episode_bundle
    from hc_data_platform.episode_store.collection_delivery_models import CollectionDeliveryPlan

    current = get_format("mcap")
    assert current.archive == "mcap_collection_zip/16"
    assert current.writer.keywords["aligned_x1"]
    assert current.writer.keywords["split_annotations"] is False
    assert current.writer.keywords["normalize_legacy_x1"] is True
    assert from_archive("mcap_collection_zip/15").writer.keywords["split_annotations"] is False
    assert "normalize_legacy_x1" not in from_archive("mcap_collection_zip/15").writer.keywords
    assert current.reader_version == "hc-x1-aligned-mcap/1"
    assert from_archive("mcap_collection_zip/10").writer.keywords["aligned_x1"]
    assert "split_annotations" not in from_archive("mcap_collection_zip/10").writer.keywords
    assert from_archive("mcap_collection_zip/9").writer.keywords["fast_png"]
    assert "fast_png" not in from_archive("mcap_collection_zip/8").writer.keywords
    assert from_archive("mcap_collection_zip/6").writer.keywords["upload_names"]
    assert "upload_names" not in from_archive("mcap_collection_zip/5").writer.keywords

    plan = CollectionDeliveryPlan.model_construct(archive_format="mcap_collection_zip/16")
    checked = []
    monkeypatch.setattr(episode_bundle, "read_part", lambda svc, pid: checked.append(pid) or None)
    assert episode_bundle.cached_part(None, plan, "part-10") is None
    assert checked == ["part-10"]


def test_original_contract_uses_frozen_channel_aliases(tmp_path):
    from mcap.writer import Writer

    from hc_data_platform.episode_store.committed_mcap import (
        IMAGE_TOPICS,
        PARAMETERS,
        source_contract,
    )

    topics = ("/observation/joint_states", *IMAGE_TOPICS.values(), *PARAMETERS)
    aliases = {f"/upload/{i}": topic for i, topic in enumerate(topics)}
    path = tmp_path / "upload.mcap"
    with path.open("wb") as stream:
        writer = Writer(stream)
        writer.start()
        for raw, topic in aliases.items():
            kind = ("std_msgs/String" if topic in PARAMETERS else
                    "sensor_msgs/CompressedImage" if topic in IMAGE_TOPICS.values() else "sensor_msgs/JointState")
            schema = writer.register_schema(kind, "ros2msg", b"string data")
            channel = writer.register_channel(raw, "cdr", schema)
            if topic in PARAMETERS:
                writer.add_message(channel, 123, raw.encode(), 123)
        writer.finish()

    schemas, parameters = source_contract(path, aliases)
    assert schemas["/action/joint_states"].name == "sensor_msgs/msg/JointState"
    assert parameters == {topic: [(123, raw.encode())] for raw, topic in aliases.items() if topic in PARAMETERS}
    ambiguous = {**aliases, "/upload/1": topics[0]}
    assert source_contract(path, ambiguous) is None


def test_upload_stem_local_path_and_process_lru_cache(tmp_path):
    payload = b"local-path-unique-mcap-bytes-1"
    origin = receipt("session/local_capture.mcap", payload)
    local_file = tmp_path / "local.mcap"
    local_file.write_bytes(payload)

    def fail_if_downloaded(key):
        raise AssertionError(f"unexpected storage download for {key}")

    failing_storage = SimpleNamespace(read_chunks=fail_if_downloaded)
    expected = "local_capture_" + hashlib.md5(payload, usedforsecurity=False).hexdigest()

    # 1. Local file path hashes locally without touching object storage.
    assert upload_stem(origin, failing_storage, lambda: None, {}, local_path=local_file) == expected

    # 2. Subsequent call with empty digests dict hits process-level LRU cache without downloading.
    assert upload_stem(origin, failing_storage, lambda: None, {}) == expected

    # 3. Corrupt local file fails frozen receipt check.
    bad_payload = b"corrupt-local-mcap-bytes-2"
    bad_origin = receipt("session/bad.mcap", bad_payload)
    bad_file = tmp_path / "bad.mcap"
    bad_file.write_bytes(b"different-bytes-with-same-size"[: len(bad_payload)])
    with pytest.raises(ValueError, match="frozen receipt"):
        upload_stem(bad_origin, failing_storage, lambda: None, {}, local_path=bad_file)
