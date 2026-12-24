"""Selected annotation identity defines exported episodes, not label text."""

import copy
import hashlib
import json
import shutil
import zipfile
from types import SimpleNamespace

import duckdb
import pytest
from mcap.reader import make_reader

from hc_data_platform.annotation.models import AnnotationRevision
from hc_data_platform.annotation.validation import revision_content_hash
from hc_data_platform.episode_store.collection_delivery import CollectionDelivery
from hc_data_platform.episode_store.export_formats import get_format
from hc_data_platform.episode_store.holobrain_export import RGB
from hc_data_platform.episode_store.models import canonical, digest
from hc_data_platform.episode_store.normalized_export import frame_selection
from tests.annotation.test_subtasks import snapshot  # noqa: F401
from tests.episode_store.test_holobrain_compaction import committed_selection
from tests.episode_store.test_holobrain_export import rows, source


def labels(tmp_path, snapshot, *, invalid=(), excluded=()):  # noqa: F811
    document, data, track = copy.deepcopy(snapshot)
    tags = [
        dict(
            document["revision"]["tags"][-1],
            annotation_id=f"label-{i}",
            label="dagger",
            start_step=start,
            end_step=end,
        )
        for i, (start, end) in enumerate(((1, 2), (2, 3), (4, 5)))
    ]
    document["revision"]["tags"] = tags
    revision = AnnotationRevision.model_validate(document["revision"])
    document["revision"]["content_hash"] = revision_content_hash(
        base_lance_version=None,
        data_ref=data,
        tag_schema_id=revision.tag_schema_id,
        tag_schema_version=revision.tag_schema_version,
        tags=revision.tags,
        operations=(),
    )
    document["effective_exclusions"] = [dict(start_step=i, end_step=i + 1) for i in excluded]
    selected = committed_selection(tmp_path, [i not in invalid for i in range(18)])
    selected.package.receipt.data = data
    selected.annotation_file = SimpleNamespace(
        content=canonical(document),
        file=SimpleNamespace(
            content_sha256=digest(document),
            revision=0,
            task_id=revision.task_id,
            revision_content_hash=document["revision"]["content_hash"],
            status="READY",
        ),
    )
    selected.track = track.model_copy(update={"annotation_ids": ("label-2", "label-1", "label-0")})
    return selected


def test_adjacent_same_name_labels_are_independent_and_only_selected_frames_remain(
    tmp_path,
    snapshot,  # noqa: F811
):
    selected = labels(tmp_path / "parent", snapshot)
    frames = list(frame_selection(selected, compact_invalid=True).values())
    assert [r["parent_frame_index"] for r in frames] == [1, 2, 4]
    assert [r["segment"] for r in frames] == [0, 1, 2]
    assert [r["annotation_id"] for r in frames] == ["label-0", "label-1", "label-2"]
    legacy = list(frame_selection(selected, split_annotations=False).values())
    assert len(legacy) == 18
    assert legacy[1]["segment"] == legacy[2]["segment"]
    selected.track = selected.track.model_copy(update={"annotation_ids": ()})
    assert len(frame_selection(selected)) == 18


@pytest.mark.parametrize("invalid,excluded,parents", [((1,), (4,), [2]), ((1, 2, 4), (), [])])
def test_invalid_and_excluded_selection_never_falls_back_to_full_episode(
    tmp_path,
    snapshot,  # noqa: F811
    invalid,
    excluded,
    parents,  # noqa: F811
):
    selected = labels(tmp_path / "parent", snapshot, invalid=invalid, excluded=excluded)
    assert [
        r["parent_frame_index"] for r in frame_selection(selected, compact_invalid=True).values()
    ] == parents


def add_committed_mcap_rows(selected, monkeypatch):
    import pyarrow as pa
    import pyarrow.parquet as pq

    from hc_data_platform.continuous_recordings.joint_normalization import JOINTS
    from hc_data_platform.data_formats.lerobot_layout import DATA_PATH
    from hc_data_platform.episode_store import committed_mcap

    names = {
        "observation.state": list(JOINTS),
        "action": list(JOINTS),
        "action.hand.left": ["left_gripper"],
        "action.hand.right": ["right_gripper"],
    }
    with selected.package.file(DATA_PATH) as path:
        rows = pq.read_table(path).to_pylist()
        for i, row in enumerate(rows):
            row["frame_index"] = i
            for feature, axes in names.items():
                row[feature] = [float(i)] * len(axes) if len(axes) > 1 else i % 2
                row["hc.valid." + feature] = True
                row["hc.axis_validity." + feature] = json.dumps([True] * len(axes))
        pq.write_table(pa.Table.from_pylist(rows), path)
    previous = selected.package.document
    selected.package.document = lambda path: (
        {"features": {k: {"names": v} for k, v in names.items()}}
        if path == "meta/info.json"
        else previous(path)
    )
    monkeypatch.setattr(
        committed_mcap,
        "media_frames",
        lambda package, indices, info, *, fast_png: ((b"rgb", b"depth") for _ in indices),
    )


@pytest.mark.parametrize("output_format", ["holobrain", "mcap"])
def test_download_zip_has_three_same_name_episodes_and_exact_selected_media(
    tmp_path,
    snapshot,  # noqa: F811
    monkeypatch,
    output_format,  # noqa: F811
):
    from hc_data_platform.episode_store import (
        holobrain_export,
        native_sources,
        original_export,
        selected_cache,
    )

    raw = tmp_path / "raw"
    raw.mkdir()
    real = source(raw)
    real["provenance"]["format"] = "hc-mcap-processing/1"
    selected = labels(tmp_path / "parent", snapshot)
    if output_format == "mcap":
        add_committed_mcap_rows(selected, monkeypatch)
    upload = raw / "raw.mcap"
    upload_bytes = upload.read_bytes()
    real["provenance"]["source_object"] = {
        "path": upload.name,
        "object_key": "uploads/raw.mcap",
        "size": len(upload_bytes),
        "sha256": hashlib.sha256(upload_bytes).hexdigest(),
    }
    selected_cache.freeze_selection(real["provenance"], "selected")
    file = selected_cache.selected_reference(real["provenance"])
    objects = {"uploads/raw.mcap": [upload_bytes]}
    storage = SimpleNamespace(read_chunks=objects.__getitem__)
    monkeypatch.setattr(
        native_sources, "export_source", lambda *_: (file, real["provenance"], real["audit_path"])
    )
    monkeypatch.setattr(
        selected_cache,
        "materialize_selected",
        lambda storage, file, provenance, path, checkpoint: shutil.copyfile(real["path"], path),
    )
    monkeypatch.setattr(holobrain_export, "selected_source", lambda *_, **__: None)
    monkeypatch.setattr(
        holobrain_export,
        "copy_original",
        lambda storage, file, path, checkpoint: shutil.copyfile(file, path),
    )
    monkeypatch.setattr(
        original_export,
        "copy_original",
        lambda storage, file, path, checkpoint: shutil.copyfile(file, path),
    )
    repository = SimpleNamespace(
        phase=lambda *_: None, pin_totals=lambda *_: None, progress=lambda *_: None
    )
    delivery = CollectionDelivery(SimpleNamespace(repository=repository, storage=storage))
    monkeypatch.setattr(delivery, "sources", lambda _: [selected])
    archive_format = get_format(output_format).archive
    plan = SimpleNamespace(
        archive_format=archive_format,
        modalities="rgbd",
        members=(),
        job_id="test",
        model_dump=lambda **_: {"archive_format": archive_format},
    )
    archive_path = tmp_path / "download.zip"
    delivery.build(plan, tmp_path, archive_path, {}, lambda: None)
    with zipfile.ZipFile(archive_path) as archive:
        assert archive.testzip() is None
        archive.extractall(tmp_path / "download")
    if output_format == "holobrain":
        downloaded = tmp_path / "download"
        actual = rows(downloaded)
        assert [r["episode_index"] for r in actual] == [0, 1, 2]
        assert [r["frame_index"] for r in actual] == [0, 0, 0]
        with duckdb.connect(str(downloaded / "meta_db.duckdb"), read_only=True) as db:
            assert db.execute('SELECT frame_num FROM episode ORDER BY "index"').fetchall() == [
                (1,),
                (1,),
                (1,),
            ]
            assert db.execute("SELECT name FROM task").fetchall() == [("dagger",)]
        holobrain_export.write_dataset(tmp_path / "full", [real])
        full = rows(tmp_path / "full")
        for row, index in zip(actual, (1, 2, 4), strict=True):
            for key in (
                "head",
                "head_depth",
                "joints",
                "actions",
                "timestamp_min",
                "timestamp_max",
            ):
                assert row[key] == full[index][key]
        assert {p.name for p in downloaded.iterdir()} == {
            "data-00000-of-00001.arrow", "dataset_info.json", "state.json", "meta_db.duckdb",
        }
    else:
        downloaded = tmp_path / "download/collection"
        files = sorted(downloaded.rglob("*.mcap"))
        md5 = hashlib.md5(upload_bytes, usedforsecurity=False).hexdigest()
        assert files == [downloaded / f"raw_{md5}.mcap"]
        path = files[0]
        from mcap_ros2.decoder import DecoderFactory

        with path.open("rb") as stream:
            reader = make_reader(stream, decoder_factories=[DecoderFactory()])
            meta_by_name = {m.name: json.loads(m.metadata["document"]) for m in reader.iter_metadata()}
            stamps = [m.log_time for _, _, m in reader.iter_messages(topics=[RGB])]
            messages = list(reader.iter_decoded_messages(topics=["/action/joint_states"]))
        assert len(stamps) == 5
        assert stamps == [10**12 + i * 33_000_000 for i in range(5)]
        assert len(messages) == 5
        assert list(messages[1].decoded_message.position) == [float(j) + 1 / 10 for j in range(17)]
        assert not path.with_name(path.stem + "-frames.json").exists()
        assert "hc.annotations" in meta_by_name
        sel_doc = meta_by_name["hc.capture.selection"]
        ann_doc = meta_by_name["hc.annotations"]
        assert sel_doc["span"]["segment"] == 0
        assert "annotation_id" not in sel_doc["span"]
        assert ann_doc["format"] == "hc-mcap-annotations/2"
        assert ann_doc["outcome"] == sel_doc["episode_outcome"]
        assert ann_doc["frame_count"] == 5
        assert [(s["start_frame"], s["end_frame"], s["keyframe"], s["start_ns"], s["end_ns"]) for s in ann_doc["segments"]] == [
            (1, 2, 1, 10**12 + 1 * 33_000_000, 10**12 + 2 * 33_000_000),
            (2, 3, 2, 10**12 + 2 * 33_000_000, 10**12 + 3 * 33_000_000),
            (4, 5, 4, 10**12 + 4 * 33_000_000, 10**12 + 5 * 33_000_000),
        ]
        with path.open("rb") as stream:
            r2 = make_reader(stream, decoder_factories=[DecoderFactory()])
            info_msgs = list(r2.iter_decoded_messages(topics=["/annotation/info"]))
            stage_msgs = list(r2.iter_decoded_messages(topics=["/annotation/stage"]))
        assert len(info_msgs) == 1
        assert json.loads(info_msgs[0].decoded_message.data) == ann_doc["stage_map"]
        assert len(stage_msgs) == 5
        assert stage_msgs[0].channel.metadata == ann_doc["stage_map"]


def test_mcap_export_embeds_all_tags_without_splitting_when_track_ids_empty(
    tmp_path,
    snapshot,  # noqa: F811
    monkeypatch,
):
    from hc_data_platform.episode_store import (
        native_sources,
        original_export,
        selected_cache,
    )

    raw = tmp_path / "raw"
    raw.mkdir()
    real = source(raw)
    real["provenance"]["format"] = "hc-mcap-processing/1"
    selected = labels(tmp_path / "parent", snapshot)
    selected.track = selected.track.model_copy(update={"annotation_ids": ()})
    add_committed_mcap_rows(selected, monkeypatch)
    upload = raw / "raw.mcap"
    upload_bytes = upload.read_bytes()
    real["provenance"]["source_object"] = {
        "path": upload.name,
        "object_key": "uploads/raw.mcap",
        "size": len(upload_bytes),
        "sha256": hashlib.sha256(upload_bytes).hexdigest(),
    }
    selected_cache.freeze_selection(real["provenance"], "selected")
    file = selected_cache.selected_reference(real["provenance"])
    objects = {"uploads/raw.mcap": [upload_bytes]}
    storage = SimpleNamespace(read_chunks=objects.__getitem__)
    monkeypatch.setattr(
        native_sources, "export_source", lambda *_: (file, real["provenance"], real["audit_path"])
    )
    monkeypatch.setattr(
        selected_cache,
        "materialize_selected",
        lambda storage, file, provenance, path, checkpoint: shutil.copyfile(real["path"], path),
    )
    monkeypatch.setattr(
        original_export,
        "copy_original",
        lambda storage, file, path, checkpoint: shutil.copyfile(file, path),
    )
    repository = SimpleNamespace(
        phase=lambda *_: None, pin_totals=lambda *_: None, progress=lambda *_: None
    )
    delivery = CollectionDelivery(SimpleNamespace(repository=repository, storage=storage))
    monkeypatch.setattr(delivery, "sources", lambda _: [selected])
    archive_format = get_format("mcap").archive
    assert archive_format == "mcap_collection_zip/16"
    plan = SimpleNamespace(
        archive_format=archive_format,
        modalities="rgbd",
        members=(),
        job_id="test-empty-track",
        model_dump=lambda **_: {"archive_format": archive_format},
    )
    archive_path = tmp_path / "download.zip"
    delivery.build(plan, tmp_path, archive_path, {}, lambda: None)
    with zipfile.ZipFile(archive_path) as archive:
        assert archive.testzip() is None
        archive.extractall(tmp_path / "download")

    downloaded = tmp_path / "download/collection"
    files = sorted(downloaded.rglob("*.mcap"))
    md5 = hashlib.md5(upload_bytes, usedforsecurity=False).hexdigest()
    assert files == [downloaded / f"raw_{md5}.mcap"]
    with files[0].open("rb") as stream:
        reader = make_reader(stream)
        meta_by_name = {m.name: json.loads(m.metadata["document"]) for m in reader.iter_metadata()}
        stamps = [m.log_time for _, _, m in reader.iter_messages(topics=[RGB])]
    assert len(stamps) == 5
    sel_doc = meta_by_name["hc.capture.selection"]
    ann_doc = meta_by_name["hc.annotations"]
    assert ann_doc["format"] == "hc-mcap-annotations/2"
    assert ann_doc["outcome"] == sel_doc["episode_outcome"]
    assert ann_doc["frame_count"] == 5
    assert [
        (s["label"], s["start_frame"], s["end_frame"], s["keyframe"], s["start_ns"], s["end_ns"])
        for s in ann_doc["segments"]
    ] == [
        ("dagger", 1, 2, 1, 10**12 + 1 * 33_000_000, 10**12 + 2 * 33_000_000),
        ("dagger", 2, 3, 2, 10**12 + 2 * 33_000_000, 10**12 + 3 * 33_000_000),
        ("dagger", 4, 5, 4, 10**12 + 4 * 33_000_000, 10**12 + 5 * 33_000_000),
    ]
