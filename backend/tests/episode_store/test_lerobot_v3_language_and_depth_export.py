"""Official HuggingFace LeRobot v0.7.1 (v3.0) language & RGB/RGB-D export tests."""

from __future__ import annotations

import json
from contextlib import nullcontext
from types import SimpleNamespace

import av
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from hc_data_platform.annotation.models import (
    AnnotationOperation,
    AnnotationRevision,
    AnnotationTag,
    EpisodeOutcome,
    OperationKind,
    TagSchemaDocument,
)
from hc_data_platform.annotation.revision_models import AnnotationRevisionFile, RevisionFileDownload
from hc_data_platform.annotation.subtasks import SubtaskTrack
from hc_data_platform.annotation.validation import revision_content_hash, schema_content_hash
from hc_data_platform.data_formats.lerobot_layout import DATA_PATH, EPISODES_PATH, VIDEO_PATH
from hc_data_platform.episode_store.collection_export import CollectionSource
from hc_data_platform.episode_store.exports.committed_lerobot import write_committed_collection
from hc_data_platform.episode_store.exports.lerobot_language import (
    LANGUAGE_EVENTS,
    LANGUAGE_PERSISTENT,
)
from hc_data_platform.episode_store.models import CommitReceipt, DataVersionRef, canonical, digest
from tests.episode_store.test_commit_services import scoped
from tests.episode_store.test_writer import build_rgbd_package


def _package_reader(root, source, manifest):
    data = DataVersionRef(
        identity=source.identity,
        data_version_id=source.data_version_id,
        version=1,
        content_hash=manifest.content_hash,
        schema_snapshot_id=source.schema_snapshot_id,
        package_prefix=source.package_prefix,
        frame_count=manifest.frame_count,
    )
    return SimpleNamespace(
        root=root,
        manifest=manifest,
        file=lambda name: nullcontext(root / name),
        document=lambda name: json.loads((root / name).read_bytes()),
        receipt=CommitReceipt(
            data=data, idempotency_key=source.idempotency_key, manifest_sha256=manifest.content_hash
        ),
    )


def _make_annotation(
    data: DataVersionRef,
    tags: tuple[AnnotationTag, ...],
    *,
    exclusions: list[dict] = (),
    outcome: EpisodeOutcome = EpisodeOutcome.SUCCESS,
    track_ids: tuple[str, ...] = (),
    task_id: str = "ann-task-1",
):
    ops = tuple(
        AnnotationOperation(
            operation_id=f"op-{i}",
            kind=OperationKind.EXCLUDE,
            start_step=span["start_step"],
            end_step=span["end_step"],
        )
        for i, span in enumerate(exclusions)
    )
    schema = TagSchemaDocument(nodes=())
    rev = AnnotationRevision(
        task_id=task_id,
        revision=0,
        parent_revision=None,
        author_id="annotator",
        client_mutation_id="save-1",
        base_lance_version=None,
        data_ref=data,
        tag_schema_id="labels",
        tag_schema_version=1,
        tags=tags,
        episode_outcome=outcome,
        operations=ops,
        content_hash=revision_content_hash(
            base_lance_version=None,
            data_ref=data,
            tag_schema_id="labels",
            tag_schema_version=1,
            tags=tags,
            episode_outcome=outcome,
            operations=ops,
        ),
    )
    doc = {
        "format_version": "hc-annotation/1",
        "data_binding": {
            "organization_id": data.identity.organization_id,
            "project_id": data.identity.project_id,
            "region_code": data.identity.region_code,
            "dataset_id": data.identity.dataset_id,
            "rollout_id": data.identity.rollout_id,
            "data_ref": data.model_dump(mode="json"),
            "base_step_count": data.frame_count,
        },
        "revision": rev.model_dump(mode="json"),
        "tag_schema": {
            "schema_id": "labels",
            "version": 1,
            "content_hash": schema_content_hash(schema),
            "document": schema.model_dump(mode="json"),
        },
        "interval_convention": {
            "unit": "step",
            "origin": 0,
            "bounds": "[start_step,end_step)",
            "timeline": "bound_data_version",
            "exclusion_scope": "ALL_MODALITIES",
        },
        "source": {"task_id": task_id},
        "cumulative_operations": [op.model_dump(mode="json") for op in ops],
        "effective_exclusions": list(exclusions),
    }
    body = canonical(doc)
    ann_file = RevisionFileDownload(
        body,
        AnnotationRevisionFile(
            task_id=task_id,
            revision=0,
            revision_content_hash=rev.content_hash,
            status="READY",
            generation=1,
            attempts=1,
            content_sha256=digest(doc),
            size_bytes=len(body),
        ),
        True,
        "rev-1",
        "sub-1",
    )
    track = SubtaskTrack(track_id="task-segments", label="任务分段", annotation_ids=track_ids)
    return ann_file, track


def _make_tag(annotation_id: str, label: str, start: int, end: int, *, parent: str | None = None):
    return AnnotationTag(
        annotation_id=annotation_id,
        tag_id=annotation_id,
        path=(annotation_id,),
        label=label,
        parent_annotation_id=parent,
        start_step=start,
        end_step=end,
    )


def _export_clean(tmp_path, source, selections, mode: str, name: str):
    modalities = "rgb" if mode == "lerobot" else "rgbd"
    out = tmp_path / name
    with scoped(source):
        manifest, _ = write_committed_collection(
            out,
            selections,
            modalities=modalities,
            checkpoint=lambda: None,
            strip_hc_columns=True,
            clean_dataset=True,
            cast_float64_to_float32=True,
        )
    return out, manifest


@pytest.mark.parametrize("mode", ["lerobot", "lerobot_rgbd"])
@pytest.mark.parametrize("select_explicit", [False, True])
@pytest.mark.parametrize("exclude_frame0", [False, True])
def test_annotated_clean_lerobot_v3_rgb_and_rgbd(tmp_path, mode, select_explicit, exclude_frame0):
    root, source, manifest, _ = build_rgbd_package(tmp_path, task="料框物品抓取")
    pkg = _package_reader(root, source, manifest)
    data = pkg.receipt.data

    # Inject a robot_id so robot_type backfills when parent is "unknown".
    source = source.model_copy(update={"robot_id": "x1l"})
    pkg.manifest = manifest.model_copy(update={"input": source})

    tags = (
        _make_tag("tag-0", "移动到料框上方", 0, 2),
        _make_tag("tag-1", "抓取物品", 2, 4),
    )
    exclusions = [{"start_step": 0, "end_step": 1}] if exclude_frame0 else []
    track_ids = ("tag-0", "tag-1") if select_explicit else ()
    ann_file, track = _make_annotation(data, tags, exclusions=exclusions, track_ids=track_ids)

    out, export_manifest = _export_clean(
        tmp_path, source, [CollectionSource(pkg, ann_file, track)], mode, f"out_{mode}_{select_explicit}_{exclude_frame0}"
    )

    assert export_manifest["reader_version"] == "lerobot/0.7.1"
    expected_frames = 3 if exclude_frame0 else 4

    # Must NOT split into multiple episodes.
    info = json.loads((out / "meta/info.json").read_bytes())
    assert info["codebase_version"] == "v3.0"
    assert info["total_episodes"] == 1
    assert info["total_frames"] == expected_frames
    assert info["robot_type"] == "x1l"

    # Strict official feature declarations; zero hc.* or subtask_index leakage.
    assert not any(k.startswith("hc.") for k in info)
    assert not any(k.startswith("hc.") for k in info["features"])
    assert "subtask_index" not in info["features"]
    assert info["features"][LANGUAGE_PERSISTENT] == {"dtype": "language", "shape": [1], "names": None}
    assert info["features"][LANGUAGE_EVENTS] == {"dtype": "language", "shape": [1], "names": None}

    # Top-level task remains intact in meta/tasks.parquet (never overwritten by split tag labels).
    tasks_tbl = pq.read_table(out / "meta/tasks.parquet").to_pylist()
    assert tasks_tbl == [{"task_index": 0, "task": "料框物品抓取"}]

    # Exact 1:1 schema match between parquet columns and info["features"] non-video keys.
    table = pq.read_table(out / DATA_PATH)
    assert table.num_rows == expected_frames
    non_video_features = {k for k, v in info["features"].items() if v["dtype"] != "video"}
    assert set(table.column_names) == non_video_features
    assert "hc.annotation.excluded" not in table.column_names
    assert "subtask_index" not in table.column_names

    # Verify official language_persistent & language_events Arrow struct schemas and exact float32 timestamp alignment.
    p_row_type = table.schema.field(LANGUAGE_PERSISTENT).type.value_type
    assert p_row_type.names == ["role", "content", "style", "timestamp", "camera", "tool_calls"]
    assert p_row_type.field("timestamp").type == pa.float32()
    e_row_type = table.schema.field(LANGUAGE_EVENTS).type.value_type
    assert e_row_type.names == ["role", "content", "style", "camera", "tool_calls"]

    ts_values = table["timestamp"].to_pylist()
    expected_second_ts = float(np.float32(ts_values[1 if exclude_frame0 else 2]))
    expected_persistent = [
        {
            "role": "assistant",
            "content": "移动到料框上方",
            "style": "subtask",
            "timestamp": 0.0,
            "camera": None,
            "tool_calls": None,
        },
        {
            "role": "assistant",
            "content": "抓取物品",
            "style": "subtask",
            "timestamp": expected_second_ts,
            "camera": None,
            "tool_calls": None,
        },
    ]
    assert table[LANGUAGE_PERSISTENT].to_pylist() == [expected_persistent] * expected_frames
    assert table[LANGUAGE_EVENTS].to_pylist() == [[]] * expected_frames

    # Verify video metadata and actual decoded frame count for RGB (and HEVC gray12le depth for RGB-D).
    rgb_feat = info["features"]["observation.images.head_rgb"]
    rgb_info = rgb_feat["info"]
    assert rgb_info["is_depth_map"] is False
    assert rgb_info["has_audio"] is False
    assert rgb_info["video.height"] == 16
    assert rgb_info["video.width"] == 16
    assert rgb_info["video.channels"] == 3
    assert rgb_info["video.fps"] == 30
    assert not any(k.startswith("hc.") for k in rgb_info)

    rgb_vid = out / VIDEO_PATH.format(video_key="observation.images.head_rgb", chunk_index=0, file_index=0)
    with av.open(str(rgb_vid)) as container:
        assert sum(1 for _ in container.decode(video=0)) == expected_frames

    if mode == "lerobot_rgbd":
        depth_feat = info["features"]["observation.images.head_depth"]
        depth_info = depth_feat["info"]
        assert depth_info["is_depth_map"] is True
        assert depth_info["depth_unit"] == "mm"
        assert depth_info["video.codec"] == "hevc"
        assert depth_info["video.pix_fmt"] == "gray12le"
        assert depth_info["video.channels"] == 1
        assert depth_info["video.height"] == 16
        assert depth_info["video.width"] == 16
        assert depth_info["video.video_backend"] == "pyav"
        for qkey in ("video.depth_min", "video.depth_max", "video.shift", "video.use_log"):
            assert qkey in depth_info
        assert not any(k.startswith("hc.") for k in depth_info)

        depth_vid = out / VIDEO_PATH.format(video_key="observation.images.head_depth", chunk_index=0, file_index=0)
        with av.open(str(depth_vid)) as container:
            stream = container.streams.video[0]
            assert stream.codec_context.name == "hevc"
            assert stream.codec_context.pix_fmt == "gray12le"
            assert sum(1 for _ in container.decode(video=0)) == expected_frames
    else:
        assert "observation.images.head_depth" not in info["features"]

    # No language or subtask or hc.* entries in stats.json or episodes metadata.
    stats = json.loads((out / "meta/stats.json").read_bytes())
    for forbidden in (LANGUAGE_PERSISTENT, LANGUAGE_EVENTS, "subtask_index", "hc.annotation.excluded"):
        assert forbidden not in stats
    assert not any(k.startswith("hc.") for k in stats)
    if mode == "lerobot_rgbd":
        assert np.asarray(stats["observation.images.head_depth"]["mean"]).shape == (1, 1, 1)

    ep_row = pq.read_table(out / EPISODES_PATH).to_pylist()[0]
    assert ep_row["episode_outcome"] == "success"
    assert ep_row["tasks"] == ["料框物品抓取"]
    assert ep_row["length"] == expected_frames
    assert not any(
        k.startswith(f"stats/{LANGUAGE_PERSISTENT}/")
        or k.startswith(f"stats/{LANGUAGE_EVENTS}/")
        or k.startswith("stats/subtask_index/")
        or k.startswith("stats/hc.")
        for k in ep_row
    )
    assert not (out / "hc").exists()


def test_hierarchical_tags_emit_only_leaves_when_annotation_ids_empty(tmp_path):
    root, source, manifest, _ = build_rgbd_package(tmp_path, task="料框物品抓取")
    pkg = _package_reader(root, source, manifest)
    tags = (
        _make_tag("parent-wrap", "完整操作", 0, 4),
        _make_tag("leaf-move", "移动到料框上方", 0, 2, parent="parent-wrap"),
        _make_tag("leaf-grasp", "抓取物品", 2, 4, parent="parent-wrap"),
    )
    ann_file, track = _make_annotation(pkg.receipt.data, tags, track_ids=())
    out, _ = _export_clean(tmp_path, source, [CollectionSource(pkg, ann_file, track)], "lerobot", "hier")
    table = pq.read_table(out / DATA_PATH)
    persistent = table[LANGUAGE_PERSISTENT].to_pylist()[0]
    assert [row["content"] for row in persistent] == ["移动到料框上方", "抓取物品"]
    assert len({row["timestamp"] for row in persistent}) == 2


def test_mixed_annotated_and_unannotated_collection_keeps_uniform_schema(tmp_path):
    ep1, ep2 = tmp_path / "ep1", tmp_path / "ep2"
    ep1.mkdir()
    ep2.mkdir()
    r1, s1, m1, _ = build_rgbd_package(ep1, task="料框物品抓取")
    ident2 = s1.identity.model_copy(update={"episode_id": "ep-2", "rollout_id": "ro-2"})
    r2, s2, m2, _ = build_rgbd_package(ep2, ident=ident2, task="料框物品抓取")
    p1 = _package_reader(r1, s1, m1)
    p2 = _package_reader(r2, s2, m2)
    ann_file, track = _make_annotation(
        p1.receipt.data,
        (_make_tag("t0", "接近", 0, 2), _make_tag("t1", "抓取", 2, 4)),
        track_ids=(),
    )
    out, _ = _export_clean(
        tmp_path,
        s1,
        [CollectionSource(p1, ann_file, track), CollectionSource(p2)],
        "lerobot_rgbd",
        "mixed_ann",
    )
    info = json.loads((out / "meta/info.json").read_bytes())
    assert info["total_episodes"] == 2
    t0 = pq.read_table(out / "data/chunk-000/file-000.parquet")
    t1 = pq.read_table(out / "data/chunk-000/file-001.parquet")
    assert t0.schema.equals(t1.schema)
    # One episode has subtasks, the other has []/[]
    lens = sorted(len(t[LANGUAGE_PERSISTENT].to_pylist()[0]) for t in (t0, t1))
    assert lens == [0, 2]
    assert t0[LANGUAGE_EVENTS].to_pylist() == [[]] * 4
    assert t1[LANGUAGE_EVENTS].to_pylist() == [[]] * 4


def test_unannotated_clean_export_omits_language_columns(tmp_path):
    root, source, manifest, _ = build_rgbd_package(tmp_path, task="料框物品抓取")
    pkg = _package_reader(root, source, manifest)
    out, _ = _export_clean(tmp_path, source, [CollectionSource(pkg)], "lerobot", "unann")
    info = json.loads((out / "meta/info.json").read_bytes())
    assert LANGUAGE_PERSISTENT not in info["features"]
    assert LANGUAGE_EVENTS not in info["features"]
    table = pq.read_table(out / DATA_PATH)
    assert LANGUAGE_PERSISTENT not in table.column_names
    assert LANGUAGE_EVENTS not in table.column_names
    assert "hc.annotation.excluded" not in table.column_names
    assert "subtask_index" not in table.column_names


def test_robot_type_prefers_resolved_model_code_and_blocks_opaque_robot_id(tmp_path):
    from contextlib import contextmanager
    from unittest.mock import Mock

    from hc_data_platform.episode_store.collection_delivery import _resolve_robot_types

    opaque_id = "robot_fa73724c028e571795e06eba838738fa"
    r1, s1, m1, _ = build_rgbd_package(tmp_path, task="料框物品抓取")
    s1 = s1.model_copy(update={"robot_id": opaque_id})
    p1 = _package_reader(r1, s1, m1)
    p1.manifest = m1.model_copy(update={"input": s1})

    # Without resolved robot_type, opaque robot_<32hex> must NOT leak into meta/info.json.
    out_opaque, _ = _export_clean(tmp_path, s1, [CollectionSource(p1)], "lerobot", "opaque")
    info_opaque = json.loads((out_opaque / "meta/info.json").read_bytes())
    assert info_opaque["robot_type"] == "unknown"

    # With resolved robot_type (e.g. from registry.robot_models.model_code), write "x1".
    out_model, _ = _export_clean(
        tmp_path, s1, [CollectionSource(p1, robot_type="x1")], "lerobot", "model_code"
    )
    info_model = json.loads((out_model / "meta/info.json").read_bytes())
    assert info_model["robot_type"] == "x1"

    # Helper reads from DB repository and safely returns {} for Mock() owner.
    assert _resolve_robot_types(Mock(), "org", {opaque_id}) == {}

    class _FakeCursor:
        def execute(self, sql, params):
            assert params == ("org", [opaque_id])
        def fetchall(self):
            return [(opaque_id, "x1")]

    class _FakeRepo:
        @contextmanager
        def transaction(self):
            yield _FakeCursor()

    assert _resolve_robot_types(_FakeRepo(), "org", {opaque_id}) == {opaque_id: "x1"}
