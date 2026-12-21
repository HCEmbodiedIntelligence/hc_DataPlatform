"""Alignment staging publication and immutable aligned bundle commit helpers."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlparse

from temporalio.exceptions import ApplicationError

from hc_data_platform.aligned_media.models import (
    AlignedMediaScopeV1,
    AlignmentCameraStagingArtifactV1,
    AlignmentStagingArtifactV1,
)
from hc_data_platform.alignment.models import (
    AlignedFragmentManifestV1,
)
from hc_data_platform.core.observability import (
    LANCE_COMMITS,
)
from hc_data_platform.quality.models import (
    QcReportV1,
)

from .activity_runtime import _require, current_activity_dependencies
from .models import (
    AlignedBundleCommitActivityInput,
    AlignedBundleCommitActivityOutput,
    AlignmentActivityInput,
)


def _ingest_dataset_version(
    catalog: Any, dataset_id: str, project_id: str, rollout_id: str
) -> int:
    current = catalog.current_version(dataset_id, project_id=project_id)
    if current is None:
        return 1
    if rollout_id not in current.committed_rollouts:
        return current.version + 1
    # A worker may have died between the immutable storage commit and product
    # publication. Reuse that rollout's original media version during recovery.
    for version in catalog.list_versions(dataset_id, project_id=project_id):
        if rollout_id in version.committed_rollouts:
            return version.version
    raise RuntimeError("committed rollout has no catalog version")


def _publish_alignment_staging(
    request: AlignmentActivityInput,
    manifest: AlignedFragmentManifestV1,
    *,
    camera_ids: Sequence[str] = (),
) -> AlignmentStagingArtifactV1:
    store = _require(
        current_activity_dependencies().alignment_staging,
        "object_storage.StagedArtifactStore",
    )
    parsed = urlparse(manifest.staging_uri)
    if parsed.scheme != "file" or parsed.netloc not in {"", "localhost"}:
        raise ValueError("alignment writer must commit a local Arrow file")
    path = Path(unquote(parsed.path)).resolve()
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(8 * 1024 * 1024):
            digest.update(chunk)
    file_sha256 = digest.hexdigest()
    object_key = "/".join(
        (
            "staging/alignment",
            quote(request.organization_id, safe="-._~"),
            quote(request.project_id, safe="-._~"),
            quote(request.dataset_id, safe="-._~"),
            quote(manifest.rollout_id, safe="-._~"),
            quote(manifest.attempt_id, safe="-._~"),
            f"{file_sha256}.arrow",
        )
    )
    published_keys: list[str] = []
    camera_shards: dict[str, AlignmentCameraStagingArtifactV1] = {}
    try:
        size = store.publish_file(object_key, path, sha256=file_sha256)
        published_keys.append(object_key)
        shard_paths: dict[str, Path] = {}
        try:
            for camera_id in tuple(dict.fromkeys(camera_ids)):
                descriptor, shard_name = tempfile.mkstemp(
                    prefix="aligned-camera-",
                    suffix=".arrow.part",
                    dir=path.parent,
                )
                os.close(descriptor)
                shard_paths[camera_id] = Path(shard_name)
            _write_alignment_camera_shards(
                source_path=path,
                destinations=shard_paths,
                rollout_id=manifest.rollout_id,
                expected_rows=manifest.row_count,
            )
            for camera_id, shard_path in shard_paths.items():
                shard_sha256 = _file_sha256(shard_path)
                camera_component = hashlib.sha256(camera_id.encode()).hexdigest()[:24]
                shard_key = f"{object_key.removesuffix('.arrow')}/cameras/{camera_component}.arrow"
                shard_size = store.publish_file(
                    shard_key,
                    shard_path,
                    sha256=shard_sha256,
                )
                published_keys.append(shard_key)
                camera_shards[camera_id] = AlignmentCameraStagingArtifactV1(
                    object_key=shard_key,
                    content_sha256=shard_sha256,
                    size_bytes=shard_size,
                    row_count=manifest.row_count,
                )
        finally:
            for shard_path in shard_paths.values():
                with suppress(OSError):
                    shard_path.unlink()
    except Exception:
        for published_key in reversed(published_keys):
            with suppress(Exception):
                store.delete(published_key)
        raise
    finally:
        with suppress(OSError):
            path.unlink()
        with suppress(OSError):
            path.parent.rmdir()
    now = datetime.now(timezone.utc)
    return AlignmentStagingArtifactV1(
        object_key=object_key,
        content_sha256=file_sha256,
        size_bytes=size,
        row_count=manifest.row_count,
        alignment_version=f"{manifest.converter_version}:{manifest.profile_id}",
        camera_shards=camera_shards,
        created_at=now,
        expires_at=now + current_activity_dependencies().alignment_staging_ttl,
    )


def _write_alignment_camera_shards(
    *,
    source_path: Path,
    destinations: Mapping[str, Path],
    rollout_id: str,
    expected_rows: int,
) -> None:
    """Scan alignment Arrow once and fan out bounded camera-only shards."""

    try:
        import pyarrow as pa
        import pyarrow.ipc as ipc
    except ImportError as exc:
        raise RuntimeError("alignment camera sharding requires PyArrow") from exc
    from hc_data_platform.alignment.canonical import denormalize_from_json
    from hc_data_platform.alignment.models import AlignedValueV1

    if not destinations:
        return
    states: dict[str, dict[str, Any]] = {}
    for camera_id, destination_path in destinations.items():
        if not camera_id:
            raise ValueError("camera shard identity must be non-empty")
        schema = pa.schema(
            [
                pa.field("rollout_id", pa.string(), nullable=False),
                pa.field("step_index", pa.int64(), nullable=False),
                pa.field("timestamp_ns", pa.int64(), nullable=False),
                pa.field("image", pa.binary()),
                pa.field("valid", pa.bool_(), nullable=False),
                pa.field("repeated", pa.bool_(), nullable=False),
            ],
            metadata={
                b"hc.schema": b"aligned-camera/v1",
                b"hc.camera_id": camera_id.encode(),
            },
        )
        sink = pa.OSFile(str(destination_path), "wb")
        states[camera_id] = {
            "schema": schema,
            "sink": sink,
            "writer": ipc.new_file(sink, schema),
            "buffers": {field.name: [] for field in schema},
        }

    buffered_bytes = 0
    buffered_rows = 0
    observed = 0

    def flush() -> None:
        nonlocal buffered_bytes, buffered_rows
        if buffered_rows == 0:
            return
        for state in states.values():
            schema = state["schema"]
            buffers = state["buffers"]
            batch = pa.record_batch(
                [buffers[field.name] for field in schema],
                schema=schema,
            )
            state["writer"].write_batch(batch)
            del batch
            state["buffers"] = {field.name: [] for field in schema}
        buffered_bytes = 0
        buffered_rows = 0
        pa.default_memory_pool().release_unused()

    try:
        with pa.memory_map(str(source_path), "r") as source:
            reader = ipc.open_file(source)
            for batch_index in range(reader.num_record_batches):
                batch = reader.get_batch(batch_index)
                rollouts = batch.column("rollout_id")
                indexes = batch.column("step_index")
                timestamps = batch.column("timestamp_ns")
                modalities = batch.column("modalities_json")
                for row_index in range(batch.num_rows):
                    row_rollout = str(rollouts[row_index].as_py())
                    step_index = int(indexes[row_index].as_py())
                    if row_rollout != rollout_id or step_index != observed:
                        raise ValueError("aligned staging rows are not contiguous for camera shard")
                    encoded = modalities[row_index].as_py()
                    payload = denormalize_from_json(json.loads(bytes(encoded).decode("utf-8")))
                    if not isinstance(payload, dict):
                        raise ValueError("aligned staging modalities must be an object")
                    projected: dict[str, tuple[AlignedValueV1, bytes | None]] = {}
                    row_bytes = 0
                    for camera_id in states:
                        if camera_id not in payload:
                            raise ValueError(f"camera {camera_id!r} is absent from aligned staging")
                        aligned = AlignedValueV1.model_validate(payload[camera_id])
                        image = aligned.value if isinstance(aligned.value, bytes) else None
                        projected[camera_id] = aligned, image
                        row_bytes += 0 if image is None else len(image)
                    if buffered_rows and buffered_bytes + row_bytes > 16 * 1024 * 1024:
                        flush()
                    timestamp_ns = int(timestamps[row_index].as_py())
                    for camera_id, (aligned, image) in projected.items():
                        buffers = states[camera_id]["buffers"]
                        buffers["rollout_id"].append(row_rollout)
                        buffers["step_index"].append(step_index)
                        buffers["timestamp_ns"].append(timestamp_ns)
                        buffers["image"].append(image)
                        buffers["valid"].append(aligned.valid and image is not None)
                        buffers["repeated"].append(aligned.repeated)
                    buffered_bytes += row_bytes
                    buffered_rows += 1
                    observed += 1
                    if buffered_rows >= 2_048 or buffered_bytes >= 16 * 1024 * 1024:
                        flush()
                del batch
        if observed != expected_rows:
            raise ValueError("camera shard row count does not match alignment manifest")
        flush()
        for state in states.values():
            state["writer"].close()
            state["sink"].close()
    except Exception:
        for state in states.values():
            with suppress(Exception):
                state["writer"].close()
            with suppress(Exception):
                state["sink"].close()
        raise


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(8 * 1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _commit_aligned_bundle(
    request: AlignedBundleCommitActivityInput,
) -> AlignedBundleCommitActivityOutput:
    alignment_request = request.alignment
    source = _require(alignment_request.source, "workflow.IngestProjectionSourceV1")
    if any(
        artifact.status.value != "READY"
        or artifact.dataset_id != alignment_request.dataset_id
        or artifact.rollout_id != source.rollout_id
        or (
            request.expected_dataset_version is not None
            and artifact.dataset_version != request.expected_dataset_version
        )
        or artifact.frame_count != request.staged_manifest.row_count
        or artifact.alignment_version != request.alignment_staging.alignment_version
        for artifact in request.media_artifacts
    ):
        raise ValueError("aligned media bundle is incomplete or has mismatched lineage")
    camera_ids = [artifact.camera_id for artifact in request.media_artifacts]
    if len(camera_ids) != len(set(camera_ids)):
        raise ValueError("aligned media bundle contains duplicate cameras")
    from hc_data_platform.episode_store.mcap_plan import McapEpisodePlan
    from hc_data_platform.episode_store.native_plan import NativeEpisodePlan

    native = isinstance(request.package_plan, NativeEpisodePlan)
    mcap = isinstance(request.package_plan, McapEpisodePlan)
    if (native or mcap) and set(request.expected_camera_ids) != set(
        request.package_plan.feature_mapping
    ):
        raise ValueError("native package does not cover the declared manifest cameras")
    if (
        request.expected_camera_ids
        and not (native or mcap)
        and (
            len(request.expected_camera_ids) != len(set(request.expected_camera_ids))
            or set(camera_ids) != set(request.expected_camera_ids)
        )
    ):
        raise ValueError("aligned media bundle does not cover the manifest cameras")
    plan = request.package_plan
    catalog = None
    if plan is not None:
        plan.validate_bundle(
            alignment_request,
            request.staged_manifest,
            request.alignment_staging,
            request.media_artifacts,
        )
    else:
        catalog = current_activity_dependencies().catalog
        if catalog is None:
            raise ApplicationError(
                "Gen-1 lance_catalog (lance_catalog.LanceCatalogPort) has been retired; use episode_store lerobot_v3 packages.",
                type="GEN1_LANCE_CATALOG_RETIRED",
                non_retryable=True,
            )
        current = catalog.current_version(
            alignment_request.dataset_id,
            project_id=alignment_request.project_id,
        )
        actual_next = 1 if current is None else current.version + 1
        recovering_same_rollout = (
            current is not None
            and current.version >= request.expected_dataset_version
            and source.rollout_id in current.committed_rollouts
        )
        if actual_next != request.expected_dataset_version and not recovering_same_rollout:
            raise ApplicationError(
                "reserved Dataset version changed before aligned media commit",
                type="ALIGNED_MEDIA_VERSION_CONFLICT",
                non_retryable=True,
            )
    packages = _require(current_activity_dependencies().episode_packages, "episode_store.service") if plan else None
    recovered = packages.recover_bundle(plan) if plan else None
    if recovered is not None:
        version, ready = recovered
    else:
        scope = AlignedMediaScopeV1(
            organization_id=_require(
                source.organization_id,
                "workflow.IngestProjectionSourceV1.organization_id",
            ),
            project_id=alignment_request.project_id,
            region_code=_require(alignment_request.region_code, "alignment.region_code"),
        )
        artifact_ids = tuple(artifact.artifact_id for artifact in request.media_artifacts)
        repository = _require(
            current_activity_dependencies().aligned_media_repository,
            "aligned_media.AlignedMediaRepositoryPort",
        )
        now = datetime.now(timezone.utc)
        if artifact_ids:
            repository.begin_dataset_commit(
                scope=scope,
                artifact_ids=artifact_ids,
                lease_expires_at=now + timedelta(hours=6),
                now=now,
            )
        store = _require(
            current_activity_dependencies().alignment_staging,
            "object_storage.StagedArtifactStore",
        )
        adapter = _require(
            current_activity_dependencies().catalog_fragments,
            "workflow.CatalogFragmentAdapterPort",
        )
        with store.local_file(
            request.alignment_staging.object_key,
            expected_sha256=request.alignment_staging.content_sha256,
            expected_size=request.alignment_staging.size_bytes,
        ) as path:
            local_manifest = request.staged_manifest.model_copy(
                update={"staging_uri": path.resolve().as_uri()}
            )
            if plan is not None:
                steps = adapter.read_steps(local_manifest, request.media_artifacts)
                if native:
                    pipeline = _require(current_activity_dependencies().lerobot_pipeline, "lerobot_pipeline")
                    with pipeline.package_assets(source, plan, local_manifest.attempt_id) as assets:
                        version, ready = packages.write_and_publish(
                            plan.input,
                            steps,
                            assets,
                            schema=plan.schema_snapshot,
                            metadata=plan.metadata,
                        )
                elif mcap:
                    from hc_data_platform.episode_store.mcap_package import (
                        mcap_steps,
                        prepared_mcap_assets,
                    )

                    projection = _require(
                        current_activity_dependencies().ingest_projection, "workflow.IngestProjectionPort"
                    )
                    projection.validate_package_source(source, plan)
                    with prepared_mcap_assets(plan, steps, local_manifest.attempt_id) as assets:
                        version, ready = packages.write_and_publish(
                            plan.input,
                            mcap_steps(plan, steps),
                            assets,
                            schema=plan.schema_snapshot,
                            metadata=plan.metadata,
                        )
                else:
                    version, ready = packages.write_from_aligned_bundle(
                        plan.input,
                        steps,
                        schema=plan.schema_snapshot,
                        metadata=plan.metadata,
                        **plan.asset_arguments(local_manifest.attempt_id, request.media_artifacts),
                    )
            else:
                assert catalog is not None
                catalog_manifest, steps = adapter.prepare_streaming(
                    alignment_request,
                    local_manifest,
                    request.media_artifacts,
                )
                version, ready = catalog.commit_fragment(
                    catalog_manifest, steps, expected_version=request.expected_dataset_version
                )
        if plan is None and version.version != request.expected_dataset_version:
            raise RuntimeError("Lance committed a Dataset version different from its media key")
        # Package media authorization uses the committed package reference.
        # A staging receipt's numeric selector is NOT a published collection
        # membership and must never authorize the historical media endpoint.
        if plan is None and artifact_ids:
            repository.mark_dataset_committed(
                scope=scope,
                artifact_ids=artifact_ids,
                now=datetime.now(timezone.utc),
            )
    projection = _require(
        current_activity_dependencies().ingest_projection,
        "workflow.IngestProjectionPort",
    )
    native_quality = QcReportV1.model_validate(plan.metadata["quality"]) if native else None
    alignment = (
        _require(current_activity_dependencies().lerobot_pipeline, "lerobot_pipeline").alignment_metadata(
            source,
            dataset_id=ready.dataset_id,
            dataset_version=ready.dataset_version,
            **(
                {
                    "storage_format": "lerobot_v3",
                    "source_time_range": (native_quality.start_ns, native_quality.end_ns),
                }
                if native_quality is not None
                else {}
            ),
        )
        if source.lerobot is not None
        else projection.project_alignment_metadata(source)
    )
    viewer_target = _require(
        current_activity_dependencies().dataset_ingest_projection,
        "workflow.DatasetIngestProjectionPort",
    ).project(
        source=source,
        alignment=alignment,
        schema_snapshot_id=alignment_request.schema_snapshot_id,
        frequency_hz=alignment_request.profile.frequency_hz,
        version=version,
        ready=ready,
        media_artifacts=request.media_artifacts,
    )
    if plan is None:
        LANCE_COMMITS.labels(outcome="success").inc()
    return AlignedBundleCommitActivityOutput(
        version=version,
        derived_ready=ready,
        viewer_target=viewer_target,
    )


