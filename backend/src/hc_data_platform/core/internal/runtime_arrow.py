"""Arrow fragment adapters and publication reconciler wiring."""

from __future__ import annotations

import json
from collections.abc import Iterator, Sequence
from itertools import islice
from pathlib import Path
from typing import Any, overload
from urllib.parse import unquote, urlparse

from hc_data_platform.aligned_media.models import (
    AlignedMediaArtifactV1,
    AlignedMediaFrameReferenceV1,
)
from hc_data_platform.alignment.arrow_writer import ArrowFragmentWriter
from hc_data_platform.alignment.canonical import denormalize_from_json
from hc_data_platform.alignment.models import AlignedFragmentManifestV1, AlignedValueV1
from hc_data_platform.lance_catalog.adapters import PostgresCatalogAdapter
from hc_data_platform.lance_catalog.models import (
    AlignedFragmentManifestV1 as CatalogFragmentManifestV1,
)
from hc_data_platform.lance_catalog.models import StepRecord
from hc_data_platform.lance_catalog.service import compute_fragment_hash
from hc_data_platform.publishing.service import DatasetPublisher
from hc_data_platform.workflow.models import (
    AlignmentActivityInput,
    CatalogFragmentPayloadV1,
)


class ArrowFragmentWriterFactory:
    def __init__(self, root: Path) -> None:
        self._root = root

    def create(self, request: AlignmentActivityInput) -> ArrowFragmentWriter:
        del request
        return ArrowFragmentWriter(self._root)


class ArrowCatalogFragmentAdapter:
    """Reload a committed Arrow attempt and preserve every alignment provenance value."""

    def __init__(self, catalog_repository: PostgresCatalogAdapter) -> None:
        self._catalog_repository = catalog_repository

    def prepare(
        self, request: AlignmentActivityInput, manifest: AlignedFragmentManifestV1
    ) -> CatalogFragmentPayloadV1:
        catalog_manifest, sequence = self.prepare_streaming(request, manifest)
        return CatalogFragmentPayloadV1(manifest=catalog_manifest, steps=tuple(sequence))

    def prepare_streaming(
        self,
        request: AlignmentActivityInput,
        manifest: AlignedFragmentManifestV1,
        media_artifacts: Sequence[AlignedMediaArtifactV1] = (),
    ) -> tuple[CatalogFragmentManifestV1, Sequence[StepRecord]]:
        snapshot = self._catalog_repository.schema_for(request.project_id, request.dataset_id)
        if snapshot is None or snapshot.schema_snapshot_id != request.schema_snapshot_id:
            raise KeyError((request.project_id, request.dataset_id, request.schema_snapshot_id))
        steps = self.read_steps(manifest, media_artifacts)
        catalog_manifest = CatalogFragmentManifestV1(
            project_id=request.project_id,
            dataset_id=request.dataset_id,
            schema_snapshot_id=request.schema_snapshot_id,
            schema_fingerprint=snapshot.fingerprint,
            frequency_hz=manifest.frequency_hz,
            rollout_id=manifest.rollout_id,
            source_sha256=manifest.source_sha256,
            converter_version=manifest.converter_version,
            attempt_id=manifest.attempt_id,
            fragment_uri=manifest.staging_uri,
            step_count=manifest.row_count,
            content_hash=compute_fragment_hash(steps),
        )
        return catalog_manifest, steps

    @staticmethod
    def read_steps(
        manifest: AlignedFragmentManifestV1,
        media_artifacts: Sequence[AlignedMediaArtifactV1] = (),
    ) -> Sequence[StepRecord]:
        """Decode logical alignment rows without reading or preparing Lance state."""
        return _ArrowStepSequence(
            manifest.staging_uri, manifest.row_count, media_artifacts=media_artifacts
        )


class _ArrowStepSequence(Sequence[StepRecord]):
    """Replayable, batch-bounded view over an aligned Arrow fragment."""

    def __init__(
        self,
        uri: str,
        row_count: int,
        *,
        media_artifacts: Sequence[AlignedMediaArtifactV1] = (),
    ) -> None:
        self._uri = uri
        self._row_count = row_count
        self._media = {artifact.camera_id: artifact for artifact in media_artifacts}

    def __len__(self) -> int:
        return self._row_count

    def __iter__(self) -> Iterator[StepRecord]:
        uri = self._uri
        parsed = urlparse(uri)
        if parsed.scheme != "file":
            raise ValueError("the Arrow fragment adapter requires a committed file URI")
        import pyarrow as pa
        import pyarrow.ipc as ipc

        path = unquote(parsed.path)
        with pa.memory_map(path, "r") as source:
            reader = ipc.open_file(source)
            for batch_index in range(reader.num_record_batches):
                batch = reader.get_batch(batch_index)
                rollout = batch.column("rollout_id")
                indexes = batch.column("step_index")
                timestamps = batch.column("timestamp_ns")
                modalities_json = batch.column("modalities_json")
                sample_valid = batch.column("sample_valid")
                for row_index in range(batch.num_rows):
                    encoded = modalities_json[row_index].as_py()
                    payload = denormalize_from_json(json.loads(bytes(encoded).decode("utf-8")))
                    if not isinstance(payload, dict):
                        raise ValueError("aligned fragment modalities must be a JSON object")
                    modalities = {
                        name: AlignedValueV1.model_validate(value)
                        for name, value in payload.items()
                    }
                    values: dict[str, object] = {}
                    for name, value in modalities.items():
                        artifact = self._media.get(name)
                        if artifact is None:
                            values[name] = value.value
                            continue
                        if artifact.media_object_key is None:
                            raise ValueError("READY media artifact has no object key")
                        frame_source = isinstance(value.value, bytes) or (
                            isinstance(value.value, dict)
                            and isinstance(value.value.get("source_frame_index"), int)
                            and isinstance(value.value.get("source_pts_ns"), int)
                        )
                        reference_valid = value.valid and frame_source
                        original = artifact.timeline.original_source if artifact.timeline else None
                        source_frame = value.value if isinstance(value.value, dict) else {}
                        values[name] = AlignedMediaFrameReferenceV1(
                            camera_id=name,
                            artifact_id=artifact.artifact_id,
                            object_key=artifact.media_object_key,
                            frame_index=(
                                int(source_frame.get("source_frame_index", 0))
                                if original
                                else int(indexes[row_index].as_py())
                            ),
                            pts=(
                                int(source_frame.get("source_pts_ns", 0))
                                if original
                                else int(indexes[row_index].as_py())
                            ),
                            pts_time_base_denominator=1_000_000_000 if original else 30,
                            timestamp_ns=int(timestamps[row_index].as_py()),
                            valid=reference_valid,
                            placeholder=not reference_valid,
                            repeated=value.repeated,
                            dropped=not value.source_timestamps_ns,
                            source_timestamps_ns=value.source_timestamps_ns,
                            alignment_version=artifact.alignment_version,
                        ).model_dump(mode="json")
                    yield StepRecord(
                        rollout_id=str(rollout[row_index].as_py()),
                        step_index=int(indexes[row_index].as_py()),
                        timestamp_ns=int(timestamps[row_index].as_py()),
                        modalities=values,
                        source_timestamps_ns={
                            name: value.source_timestamps_ns for name, value in modalities.items()
                        },
                        time_error_ns={
                            name: value.time_error_ns for name, value in modalities.items()
                        },
                        valid={name: value.valid for name, value in modalities.items()},
                        repeated={name: value.repeated for name, value in modalities.items()},
                        sample_valid=bool(sample_valid[row_index].as_py()),
                    )

    @overload
    def __getitem__(self, index: int) -> StepRecord: ...

    @overload
    def __getitem__(self, index: slice) -> Sequence[StepRecord]: ...

    def __getitem__(self, index: int | slice) -> StepRecord | Sequence[StepRecord]:
        if isinstance(index, slice):
            start, stop, stride = index.indices(self._row_count)
            return tuple(islice(self, start, stop, stride))
        normalized = index if index >= 0 else self._row_count + index
        if normalized < 0 or normalized >= self._row_count:
            raise IndexError(index)
        return next(islice(self, normalized, normalized + 1))


class PublicationReconciler:
    def __init__(self, publisher: DatasetPublisher) -> None:
        self._publisher = publisher

    def reconcile(self, request: Any) -> Any:
        return self._publisher.publish(request)
