"""Remote-only OSS fast verification tests for CollectionReleases._verify_release_packages."""

from __future__ import annotations

import hashlib
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from hc_data_platform.core.context import (
    RequestContext,
    bind_request_context,
    reset_request_context,
)
from hc_data_platform.episode_store.errors import PackageConflict
from hc_data_platform.episode_store.governance.releases import CollectionReleases
from hc_data_platform.episode_store.models import (
    CommitReceipt,
    DataVersionRef,
    EpisodeIdentity,
    FileEntry,
    PackageInput,
    PackageManifest,
    canonical,
)


def _fixture_package():
    identity = EpisodeIdentity(
        organization_id="01",
        project_id="01",
        region_code="global",
        dataset_id="dataset-1",
        episode_id="episode-1",
        rollout_id="rollout-1",
    )
    pkg_input = PackageInput(
        identity=identity,
        source_sha256="a" * 64,
        processor_version="hc-proc/1",
        configuration_sha256="b" * 64,
        schema_snapshot_id="schema-1",
        required_features=("observation.images.head",),
    )
    media_bytes = b"video-payload-bytes"
    media_entry = FileEntry(
        path="videos/head.mp4",
        size=len(media_bytes),
        sha256=hashlib.sha256(media_bytes).hexdigest(),
        media_type="video/mp4",
    )
    manifest = PackageManifest(input=pkg_input, frame_count=10, files=(media_entry,))
    manifest_bytes = canonical(manifest.model_dump(mode="json"))
    manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
    data = DataVersionRef(
        identity=identity,
        data_version_id=pkg_input.data_version_id,
        version=1,
        content_hash=manifest.content_hash,
        schema_snapshot_id=pkg_input.schema_snapshot_id,
        package_prefix=pkg_input.package_prefix,
        frame_count=10,
    )
    receipt = CommitReceipt(
        data=data,
        idempotency_key=pkg_input.idempotency_key,
        manifest_sha256=manifest_sha,
    )
    return data, receipt, manifest_bytes, media_bytes


class _FakeStorage:
    def __init__(self, objects: dict[str, bytes], *, remote_only: bool):
        self._objects = dict(objects)
        self._bucket = SimpleNamespace(remote_only=remote_only)
        self.head_calls: list[str] = []
        self.read_calls: list[str] = []

    def head(self, key: str):
        self.head_calls.append(key)
        payload = self._objects.get(key)
        if payload is None:
            return None
        return SimpleNamespace(size=len(payload))

    def read_chunks(self, key: str):
        self.read_calls.append(key)
        payload = self._objects[key]
        yield payload


class _FakeRepo:
    def __init__(self, receipt: CommitReceipt):
        self._receipt = receipt

    def get(self, identity: EpisodeIdentity, data_version_id: str) -> CommitReceipt:
        assert identity == self._receipt.data.identity
        assert data_version_id == self._receipt.data.data_version_id
        return self._receipt


class _FakeFiles:
    def __init__(self, storage, repository, *, on_open=None):
        self.storage = storage
        self.repository = repository
        self._on_open = on_open

    def open(self, identity, data_version_id):
        if self._on_open is None:
            raise AssertionError("files.open should not be called on remote_only fast path")
        return self._on_open(identity, data_version_id)


def _bind_ctx():
    ctx = RequestContext(
        request_id="req-test",
        subject_id="actor-1",
        organization_id="01",
        project_id="01",
        region_code="global",
        platform_admin=False,
    )
    return bind_request_context(ctx)


def test_remote_only_verifies_manifest_and_heads_without_downloading_media():
    data, receipt, manifest_bytes, media_bytes = _fixture_package()
    manifest_key = f"{data.package_prefix}/hc/manifest.json"
    media_key = f"{data.package_prefix}/videos/head.mp4"
    storage = _FakeStorage({manifest_key: manifest_bytes, media_key: media_bytes}, remote_only=True)
    packages = SimpleNamespace(
        repository=_FakeRepo(receipt),
        files=_FakeFiles(storage, _FakeRepo(receipt)),
    )
    token = _bind_ctx()
    try:
        CollectionReleases(packages)._verify_release_packages([data])
    finally:
        reset_request_context(token)

    assert manifest_key in storage.read_calls
    assert media_key not in storage.read_calls
    assert manifest_key in storage.head_calls
    assert media_key in storage.head_calls


@pytest.mark.parametrize("tamper", ["missing", "wrong_size"])
def test_remote_only_rejects_missing_or_wrong_size_entry(tamper: str):
    data, receipt, manifest_bytes, media_bytes = _fixture_package()
    manifest_key = f"{data.package_prefix}/hc/manifest.json"
    media_key = f"{data.package_prefix}/videos/head.mp4"
    objects = {manifest_key: manifest_bytes}
    if tamper == "wrong_size":
        objects[media_key] = media_bytes + b"extra"
    storage = _FakeStorage(objects, remote_only=True)
    packages = SimpleNamespace(
        repository=_FakeRepo(receipt),
        files=_FakeFiles(storage, _FakeRepo(receipt)),
    )
    token = _bind_ctx()
    try:
        with pytest.raises(PackageConflict, match="missing or has a different size"):
            CollectionReleases(packages)._verify_release_packages([data])
    finally:
        reset_request_context(token)


def test_remote_only_rejects_tampered_manifest_sha256():
    data, receipt, manifest_bytes, media_bytes = _fixture_package()
    manifest_key = f"{data.package_prefix}/hc/manifest.json"
    media_key = f"{data.package_prefix}/videos/head.mp4"
    tampered = manifest_bytes.replace(b"10", b"11", 1)
    assert len(tampered) == len(manifest_bytes)
    storage = _FakeStorage({manifest_key: tampered, media_key: media_bytes}, remote_only=True)
    packages = SimpleNamespace(
        repository=_FakeRepo(receipt),
        files=_FakeFiles(storage, _FakeRepo(receipt)),
    )
    token = _bind_ctx()
    try:
        with pytest.raises(PackageConflict, match="hash differs from committed manifest"):
            CollectionReleases(packages)._verify_release_packages([data])
    finally:
        reset_request_context(token)


@pytest.mark.parametrize("mode", ["local_bucket", "monkeypatched_read_chunks"])
def test_falls_back_to_full_open_and_file_readback(mode: str):
    data, receipt, manifest_bytes, media_bytes = _fixture_package()
    manifest_key = f"{data.package_prefix}/hc/manifest.json"
    media_key = f"{data.package_prefix}/videos/head.mp4"
    storage = _FakeStorage(
        {manifest_key: manifest_bytes, media_key: media_bytes},
        remote_only=(mode != "local_bucket"),
    )
    if mode == "monkeypatched_read_chunks":
        storage.read_chunks = lambda key: iter([storage._objects[key]])  # type: ignore[method-assign]

    events: list[str] = []

    class _FakePackage:
        def __init__(self):
            self.receipt = receipt
            self.manifest = PackageManifest.model_validate_json(manifest_bytes)

        @contextmanager
        def file(self, path: str):
            events.append(f"file:{path}")
            yield path

    def _on_open(identity, data_version_id):
        events.append(f"open:{data_version_id}")
        return _FakePackage()

    packages = SimpleNamespace(
        repository=_FakeRepo(receipt),
        files=_FakeFiles(storage, _FakeRepo(receipt), on_open=_on_open),
    )
    token = _bind_ctx()
    try:
        CollectionReleases(packages)._verify_release_packages([data])
    finally:
        reset_request_context(token)

    assert events == [f"open:{data.data_version_id}", "file:videos/head.mp4"]


class _ListV2Bucket:
    def __init__(
        self, objects: dict[str, bytes], *, remote_only: bool = True, page_size: int = 100
    ):
        self._objects = objects
        self.remote_only = remote_only
        self.page_size = page_size
        self.list_calls: list[tuple[str, str]] = []

    def list_objects_v2(self, prefix: str = "", continuation_token: str = "", max_keys: int = 200):
        self.list_calls.append((prefix, continuation_token))
        keys = sorted(k for k in self._objects if k.startswith(prefix))
        start = int(continuation_token) if continuation_token else 0
        chunk = keys[start : start + self.page_size]
        truncated = (start + self.page_size) < len(keys)
        return SimpleNamespace(
            object_list=[SimpleNamespace(key=k, size=len(self._objects[k])) for k in chunk],
            is_truncated=truncated,
            next_continuation_token=str(start + self.page_size) if truncated else "",
        )


def test_remote_only_list_objects_v2_paginates_without_per_file_head():
    data, receipt, manifest_bytes, media_bytes = _fixture_package()
    manifest_key = f"{data.package_prefix}/hc/manifest.json"
    media_key = f"{data.package_prefix}/videos/head.mp4"
    objects = {manifest_key: manifest_bytes, media_key: media_bytes}
    storage = _FakeStorage(objects, remote_only=True)
    bucket = _ListV2Bucket(objects, remote_only=True, page_size=1)
    storage._bucket = bucket
    packages = SimpleNamespace(
        repository=_FakeRepo(receipt),
        files=_FakeFiles(storage, _FakeRepo(receipt)),
    )
    token = _bind_ctx()
    try:
        CollectionReleases(packages)._verify_release_packages([data])
    finally:
        reset_request_context(token)

    assert len(bucket.list_calls) == 2
    assert storage.head_calls == []
    assert storage.read_calls == [manifest_key]


@pytest.mark.parametrize("tamper", ["missing", "wrong_size"])
def test_remote_only_list_objects_v2_rejects_missing_or_wrong_size(tamper: str):
    data, receipt, manifest_bytes, media_bytes = _fixture_package()
    manifest_key = f"{data.package_prefix}/hc/manifest.json"
    media_key = f"{data.package_prefix}/videos/head.mp4"
    objects = {manifest_key: manifest_bytes}
    if tamper == "wrong_size":
        objects[media_key] = media_bytes + b"!"
    storage = _FakeStorage(objects, remote_only=True)
    storage._bucket = _ListV2Bucket(objects, remote_only=True)
    packages = SimpleNamespace(
        repository=_FakeRepo(receipt),
        files=_FakeFiles(storage, _FakeRepo(receipt)),
    )
    token = _bind_ctx()
    try:
        with pytest.raises(PackageConflict, match="missing or has a different size"):
            CollectionReleases(packages)._verify_release_packages([data])
    finally:
        reset_request_context(token)
