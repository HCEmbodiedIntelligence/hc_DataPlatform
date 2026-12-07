from __future__ import annotations

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from hc_data_platform.lerobot_imports.pipeline import LeRobotPipeline
from hc_data_platform.tools import hf_unitree_g1_to_mcap as reader


@pytest.mark.parametrize("parallel,retain", [(False, True), (True, True), (False, False)])
def test_episode_caches_are_independent_and_idle_entries_are_evicted(tmp_path, parallel, retain):
    info = {
        "robot_type": "unitree_g1",
        "data_path": "data/{file_index}.parquet",
        "video_path": "videos/{video_key}/{file_index}.mp4",
        "features": {camera.feature_key: {"dtype": "video"} for camera in reader.CAMERAS},
    }
    rows = []
    for index in range(2):
        row = {"episode_index": index, "data/chunk_index": 0, "data/file_index": index}
        for camera_index, camera in enumerate(reader.CAMERAS):
            row[f"videos/{camera.feature_key}/chunk_index"] = 0
            row[f"videos/{camera.feature_key}/file_index"] = 0 if camera_index == 0 else index
        rows.append(row)
    metadata = pa.BufferOutputStream()
    pq.write_table(pa.Table.from_pylist(rows), metadata)
    originals = {
        "meta/info.json": json.dumps(info).encode(),
        "meta/episodes/chunk-000/file-000.parquet": metadata.getvalue().to_pybytes(),
    }
    for index in range(2):
        originals[f"data/{index}.parquet"] = bytes([index]) * 1000
        for camera in reader.CAMERAS:
            originals[f"videos/{camera.feature_key}/{index}.mp4"] = bytes([index]) * 20_000
    manifest = {
        "files": [
            {"path": path, "size": len(body), "sha256": hashlib.sha256(body).hexdigest()}
            for path, body in originals.items()
        ]
    }
    storage = Mock()
    storage.read_chunks.side_effect = lambda key: (originals[key.removeprefix("raw/")],)
    one_episode_bytes = sum(
        len(body) + 64 for path, body in originals.items() if path.startswith("meta/")
    )
    one_episode_bytes += 1064 + len(reader.CAMERAS) * 20_064
    pipeline = LeRobotPipeline(
        storage,
        Mock(),
        Mock(),
        tmp_path,
        raw_sources=Mock(),
        state=Mock(),
        registrations=Mock(),
        planning=Mock(),
        quality_profiles=Mock(),
        native_schemas=Mock(),
        native_catalog=Mock(),
        retain_source_cache=retain,
        cache_max_bytes=one_episode_bytes * (2 if parallel else 1) + 100,
    )
    raw = SimpleNamespace(content_hash="a" * 64, storage_prefix="raw")
    if not retain:
        with pytest.raises(RuntimeError, match="retry"):
            with pipeline._source_directory(raw, 0) as directory:
                first = pipeline._localize(raw, manifest, 0, root=directory)
                assert (first / "data/0.parquet").read_bytes() == originals["data/0.parquet"]
                raise RuntimeError("retry")
        assert not first.exists()
        count = storage.read_chunks.call_count
        with pipeline._source_directory(raw, 0) as directory:
            again = pipeline._localize(raw, manifest, 0, root=directory)
            assert again != first and storage.read_chunks.call_count > count
        assert not again.exists() and not list(tmp_path.rglob("*.parquet"))
        storage.delete.assert_not_called()
        return
    if parallel:
        barrier = Barrier(2)

        def localize(index):
            with pipeline.cache.pin(pipeline._episode_cache_key(raw, index)):
                barrier.wait(timeout=5)
                path = pipeline._localize(raw, manifest, index)
                barrier.wait(timeout=5)
                assert (path / f"data/{index}.parquet").is_file()
                return path

        with ThreadPoolExecutor(max_workers=2) as executor:
            first, second = list(executor.map(localize, (0, 1)))
        assert first != second
        assert (first / "data/0.parquet").is_file()
        assert (second / "data/1.parquet").is_file()
        storage.delete.assert_not_called()
        return
    with pipeline.cache.pin(pipeline._episode_cache_key(raw, 0)):
        root = pipeline._localize(raw, manifest, 0)
    with pipeline.cache.pin(pipeline._episode_cache_key(raw, 1)):
        second = pipeline._localize(raw, manifest, 1)
        assert root != second
        assert not root.exists()
        root = second
        assert (root / "data/1.parquet").read_bytes() == originals["data/1.parquet"]
        assert (
            sum(path.stat().st_size for path in root.rglob("*") if path.is_file())
            <= pipeline.cache.max_bytes
        )
    shared = f"raw/videos/{reader.CAMERAS[0].feature_key}/0.mp4"
    assert sum(call.args[0] == shared for call in storage.read_chunks.call_args_list) == 2
    assert all(
        hashlib.sha256(originals[item["path"]]).hexdigest() == item["sha256"]
        for item in manifest["files"]
    )
    storage.delete.assert_not_called()



def test_shared_chunk_is_downloaded_once_and_linked_for_sibling_episodes(tmp_path):
    info = {
        "robot_type": "unitree_g1",
        "data_path": "data/{file_index}.parquet",
        "video_path": "videos/{video_key}/{file_index}.mp4",
        "features": {camera.feature_key: {"dtype": "video"} for camera in reader.CAMERAS},
    }
    rows = []
    for index in range(3):
        row = {"episode_index": index, "data/chunk_index": 0, "data/file_index": 0}
        for camera in reader.CAMERAS:
            row[f"videos/{camera.feature_key}/chunk_index"] = 0
            row[f"videos/{camera.feature_key}/file_index"] = 0
        rows.append(row)
    metadata = pa.BufferOutputStream()
    pq.write_table(pa.Table.from_pylist(rows), metadata)
    originals = {
        "meta/info.json": json.dumps(info).encode(),
        "meta/episodes/chunk-000/file-000.parquet": metadata.getvalue().to_pybytes(),
        "data/0.parquet": b"d" * 1000,
    }
    for camera in reader.CAMERAS:
        originals[f"videos/{camera.feature_key}/0.mp4"] = b"v" * 20_000
    manifest = {
        "files": [
            {"path": path, "size": len(body), "sha256": hashlib.sha256(body).hexdigest()}
            for path, body in originals.items()
        ]
    }
    storage = Mock()
    storage.read_chunks.side_effect = lambda key: (originals[key.removeprefix("raw/")],)
    pipeline = LeRobotPipeline(
        storage,
        Mock(),
        Mock(),
        tmp_path,
        raw_sources=Mock(),
        state=Mock(),
        registrations=Mock(),
        planning=Mock(),
        quality_profiles=Mock(),
        native_schemas=Mock(),
        native_catalog=Mock(),
        cache_max_bytes=10**7,
    )
    raw = SimpleNamespace(content_hash="c" * 64, storage_prefix="raw")
    roots = []
    for index in range(3):
        with pipeline.cache.pin(pipeline._episode_cache_key(raw, index)):
            roots.append(pipeline._localize(raw, manifest, index))
            # A repeated localization of the same episode must not download again.
            pipeline._localize(raw, manifest, index)
    for relative, body in originals.items():
        downloads = sum(
            call.args[0] == f"raw/{relative}" for call in storage.read_chunks.call_args_list
        )
        assert downloads == 1
        for root in roots:
            assert (root / relative).read_bytes() == body
    video = f"videos/{reader.CAMERAS[0].feature_key}/0.mp4"
    assert len({(root / video).stat().st_ino for root in roots}) == 1
    assert not list((tmp_path / ".reservations").glob("*.reservation"))
    storage.delete.assert_not_called()
