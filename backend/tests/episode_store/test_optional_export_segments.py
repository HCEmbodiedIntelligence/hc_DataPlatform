"""Real local writers preserve saved tags even when no segments are selected."""

import json
from contextlib import contextmanager
from types import SimpleNamespace

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from hc_data_platform.annotation.models import AnnotationRevision, EpisodeOutcome
from hc_data_platform.annotation.revision_models import AnnotationRevisionFile, RevisionFileDownload
from hc_data_platform.annotation.subtasks import SubtaskTrack
from hc_data_platform.annotation.validation import revision_content_hash
from hc_data_platform.core.context import RequestContext, bind_request_context
from hc_data_platform.episode_store.collection_export import CollectionSource, write_collection
from hc_data_platform.episode_store.models import CommitReceipt, PackageInput, canonical, digest
from hc_data_platform.episode_store.prepared_assets import PreparedAssets
from hc_data_platform.episode_store.validation import validate_package
from hc_data_platform.episode_store.writer import write_episode
from hc_data_platform.data_formats.catalog_models import StepRecord
from tests.annotation.test_subtasks import snapshot  # noqa: F401


@pytest.mark.parametrize("outcome", [EpisodeOutcome.SUCCESS, EpisodeOutcome.FAILURE])
@pytest.mark.parametrize("segment_ids", [None, (), ("segment-0",), ("segment-0", "segment-1", "segment-2")])
@pytest.mark.parametrize("processor", [None, "hc-lerobot-collection/4", "committed"])
@pytest.mark.parametrize("invalid_index", [None, 1])
def test_collection_writer_preserves_all_tags_with_optional_segments(
    snapshot,  # noqa: F811
    tmp_path,
    segment_ids,
    invalid_index,
    processor,
    outcome,
):
    document, data, _ = snapshot
    document["revision"]["episode_outcome"] = outcome.value
    if segment_ids is None:
        document["revision"]["tags"] = []
        segment_ids = ()
    identity = data.identity
    bind_request_context(
        RequestContext(
            organization_id=identity.organization_id,
            project_id=identity.project_id,
            region_code=identity.region_code,
        )
    )
    source = PackageInput(
        identity=identity,
        source_sha256="1" * 64,
        processor_version="optional-segments-test/1",
        configuration_sha256="2" * 64,
        schema_snapshot_id=data.schema_snapshot_id,
        required_features=("observation.state",),
    )
    root = tmp_path / "parent"
    write_episode(
        root,
        source,
        (
            StepRecord(
                rollout_id=identity.rollout_id,
                step_index=i,
                timestamp_ns=i * 33_333_333,
                modalities={"/observation/state": [float(i)]},
                valid={"/observation/state": True},
            )
            for i in range(data.frame_count)
        ),
        PreparedAssets(identity, "optional-segments", {}),
        fps=30,
        metadata={"task": "optional export segments"},
    )
    manifest = validate_package(root, source)
    selected_data = root / "data/chunk-000/file-000.parquet"
    if invalid_index is not None:
        table = pq.read_table(selected_data)
        table = table.set_column(
            table.schema.get_field_index("hc.sample_valid"),
            "hc.sample_valid",
            pa.array([i != invalid_index for i in range(data.frame_count)]),
        )
        selected_data = tmp_path / "historical-invalid-row.parquet"
        pq.write_table(table, selected_data)
    data = data.model_copy(update={"content_hash": manifest.content_hash})
    reference = data.model_dump(mode="json")
    document["data_binding"]["data_ref"] = reference
    document["revision"]["data_ref"] = reference
    revision = AnnotationRevision.model_validate(document["revision"])
    document["revision"]["content_hash"] = revision_content_hash(
        base_lance_version=None,
        data_ref=data,
        tag_schema_id=revision.tag_schema_id,
        tag_schema_version=revision.tag_schema_version,
        tags=revision.tags,
        episode_outcome=outcome,
        operations=revision.operations,
    )
    body = canonical(document)
    annotation = RevisionFileDownload(
        body,
        AnnotationRevisionFile(
            task_id=revision.task_id,
            revision=revision.revision,
            revision_content_hash=document["revision"]["content_hash"],
            status="READY",
            generation=1,
            attempts=1,
            content_sha256=digest(document),
            size_bytes=len(body),
        ),
        False,
        None,
        None,
    )

    @contextmanager
    def file(relative):
        yield selected_data if relative == "data/chunk-000/file-000.parquet" else root / relative

    package = SimpleNamespace(
        manifest=manifest,
        receipt=CommitReceipt(
            data=data, idempotency_key="3" * 64, manifest_sha256=manifest.content_hash
        ),
        file=file,
        document=lambda relative: json.loads((root / relative).read_bytes()),
    )
    track = SubtaskTrack(track_id="task-segments", label="任务分段", annotation_ids=segment_ids)
    output = tmp_path / "collection"
    selections = [CollectionSource(package, annotation, track)]
    if processor == "committed":
        from hc_data_platform.episode_store.exports.committed_lerobot import (
            write_committed_collection,
        )

        result, _ = write_committed_collection(output, selections, checkpoint=lambda: None)
    else:
        result, _ = write_collection(output, selections, modalities="rgbd", processor_version=processor)
    selected_tags = sorted(
        (t for t in document["revision"]["tags"] if t["annotation_id"] in segment_ids),
        key=lambda t: t["start_step"],
    )
    split = bool(segment_ids) and processor in (None, "committed")
    parent_groups = [
        [i for i in range(t["start_step"], t["end_step"]) if i != invalid_index]
        for t in selected_tags
    ] if split else [[i for i in range(data.frame_count) if i != invalid_index]]
    assert len(result["members"]) == len(parent_groups)
    episode_rows = pq.read_table(output / "meta/episodes/chunk-000/file-000.parquet").to_pylist()
    assert [row["episode_outcome"] for row in episode_rows] == [outcome.value] * len(parent_groups)
    assert all("success" not in row for row in episode_rows)
    for member, parents in zip(result["members"], parent_groups, strict=True):
        assert member["episode_outcome"] == outcome.value
        assert "success" not in member
        assert (output / member["attachments_root"] / "hc/annotation.json").read_bytes() == body
        table = pq.read_table(output / member["data_path"])
        assert len(table) == len(parents)
        assert table["frame_index"].to_pylist() == list(range(len(parents)))
        expected_tags = [next((j for j, t in enumerate(selected_tags)
                              if t["start_step"] <= i < t["end_step"]), -1) for i in parents]
        assert table["subtask_index"].to_pylist() == expected_tags
        assert table["observation.state"].to_pylist() == [float(i) for i in parents]
    mapping = pq.read_table(output / "hc/collection_frames.parquet")
    assert mapping["parent_frame_index"].to_pylist() == [i for group in parent_groups for i in group]
    assert (output / "hc/subtasks.jsonl").exists() == bool(segment_ids)
    assert all(entry["size"] > 0 for entry in result["files"])
