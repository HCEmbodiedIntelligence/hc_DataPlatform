import json

import pytest

from hc_data_platform.lerobot_imports.native_timing import load_native_timing_for_raw, register_native_timing
from hc_data_platform.object_storage.memory import InMemoryObjectStorage


def test_sampling_evidence_is_immutable_scoped_and_pinned_on_retry(tmp_path):
    store = InMemoryObjectStorage()
    scope = ("org", "project", "region")
    sha = "7" * 64
    def load(job, folder, scope=scope):
        return load_native_timing_for_raw(store, scope, sha, tmp_path / folder, processing_id=job)

    assert load("old-job", "unused") is None
    receipt = tmp_path / "known"
    receipt.mkdir()
    manifest = {"schema": "native-mcap-cli/v1", "rows": 1, "raw_sha256": sha, "input_error": None}
    (receipt / "run.json").write_text(json.dumps(manifest))
    (receipt / "deliveries.jsonl").write_text('{"mapped_ns":17}\n')
    (receipt / "rows.jsonl").write_text('{"frame_index":0,"read_ns":{"state":17}}\n')
    entry = register_native_timing(store, scope, sha, receipt)
    assert register_native_timing(store, scope, sha, receipt) == entry
    assert load("old-job", "unused") is None
    assert load("new-job", "other-project", ("org", "elsewhere", "region")) is None
    for name in ("recovered", "retry"):
        target = load("new-job", name)
        assert {p.name: p.read_bytes() for p in target.iterdir()} == {
            p.name: p.read_bytes() for p in receipt.iterdir()
        }

    (receipt / "deliveries.jsonl").write_text('{"mapped_ns":20}\n')
    with pytest.raises(ValueError, match="different canonical reference"):
        register_native_timing(store, scope, sha, receipt)
    (receipt / "rows.jsonl").write_text('{"frame_index":0,"read_ns":{},"action":[9]}\n')
    with pytest.raises(ValueError, match="only frame_index"):
        register_native_timing(store, scope, sha, receipt)

    blob = next(key for key in store.objects if key.endswith("/rows.jsonl"))
    store.objects[blob] = b"modified"
    with pytest.raises(ValueError, match="content differs"):
        load("new-job", "corrupt")
