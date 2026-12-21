from __future__ import annotations

import hashlib
import io
import json
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, BinaryIO

from hc_data_platform.alignment import (
    AlignmentEngine,
    AlignmentInputV1,
    AlignmentProfileV1,
    ModalityKind,
    ModalityStreamV1,
    TimedSampleV1,
)
from hc_data_platform.annotation import (
    AnnotationOperation,
    InMemoryAnnotationService,
    OperationKind,
    ReviewDecision,
)
from hc_data_platform.ingest.models import CompletedPart, RolloutManifestV1
from hc_data_platform.ingest.persistence import InMemoryIngestPersistence
from hc_data_platform.ingest.ports import InMemoryObjectStorage, crc64_ecma
from hc_data_platform.ingest.service import UploadSessionService
from hc_data_platform.data_formats.catalog_models import (
    AlignedFragmentManifestV1 as CatalogFragmentManifest,
    DatasetSchemaSnapshot,
    StepRecord,
)
from hc_data_platform.data_formats.fragment_hash import compute_fragment_hash
from tests.fakes.catalog_memory import InMemoryLanceCatalog
from hc_data_platform.quality import QualityEngine, QualityInputV1, QualityProfileV1
from hc_data_platform.security.auth import AuthContext
from hc_data_platform.security.scope import ScopeGuard
from hc_data_platform.verification import FakeDecoderProbe, McapVerifier

FIXTURES = Path(__file__).parents[1] / "fixtures"
PROJECT_ID = "be12-project"
REGION_CODE = "cn-hz"
DATASET_ID = "be12-dataset"
ROLLOUT_ID = "be12-rollout-1"
TOPICS = {"/camera/front/image", "/joint_states", "/action", "/points"}


class _ReadableIngestStorage:
    def __init__(self, storage: InMemoryObjectStorage) -> None:
        self._storage = storage

    def open_reader(self, object_key: str) -> BinaryIO:
        return io.BytesIO(self._storage.objects[object_key])


def _manifest(body: bytes) -> RolloutManifestV1:
    started = datetime(2026, 8, 14, 8, tzinfo=timezone.utc)
    return RolloutManifestV1(
        project_id=PROJECT_ID,
        task_id="collection-task",
        collection_job_id="collection-job",
        rollout_id=ROLLOUT_ID,
        collection_session_id="collection-session",
        recording_request_id="recording-request",
        data_package_id="data-package",
        sequence_no=1,
        robot_id="robot-1",
        start_time=started,
        end_time=started + timedelta(seconds=1),
        expected_topics=sorted(TOPICS),
        actual_topics=sorted(TOPICS),
        cameras=[{"camera_id": "front", "topic": "/camera/front/image"}],
        topics=[{"name": topic, "required": True} for topic in sorted(TOPICS)],
        files=[
            {
                "path": "recording.mcap",
                "size": len(body),
                "sha256": hashlib.sha256(body).hexdigest(),
                "crc64": crc64_ecma(body),
            }
        ],
        file_size=len(body),
        sha256=hashlib.sha256(body).hexdigest(),
        crc64=crc64_ecma(body),
        compression="none",
        recorder_version="be12-e2e/1",
    )


def _quality_input(source_sha256: str) -> tuple[QualityInputV1, QualityProfileV1]:
    case = json.loads((FIXTURES / "structured" / "legal_30hz.json").read_text())
    data = QualityInputV1.model_validate(
        {
            **case["input"],
            "rollout_id": ROLLOUT_ID,
            "source_sha256": source_sha256,
        }
    )
    return data, QualityProfileV1.model_validate(case["profile"])


def _alignment_input(source_sha256: str) -> tuple[AlignmentInputV1, AlignmentProfileV1]:
    timestamps = [(index * 1_000_000_000) // 30 for index in range(30)]

    def stream(kind: ModalityKind, values: Sequence[Any]) -> ModalityStreamV1:
        return ModalityStreamV1(
            kind=kind,
            samples=tuple(
                TimedSampleV1(timestamp_ns=timestamp, value=value)
                for timestamp, value in zip(timestamps, values, strict=True)
            ),
        )

    streams = {
        "/camera/front/image": stream(
            ModalityKind.IMAGE,
            [f"lance://camera/frame-{index:02d}" for index in range(30)],
        ),
        "/joint_states": stream(
            ModalityKind.CONTINUOUS,
            [[float(index) / 30.0] for index in range(30)],
        ),
        "/action": stream(ModalityKind.ACTION, [[float(index)] for index in range(30)]),
        "/points": stream(
            ModalityKind.POINT_CLOUD,
            [f"lance://points/cloud-{index:02d}" for index in range(30)],
        ),
    }
    return (
        AlignmentInputV1(
            rollout_id=ROLLOUT_ID,
            source_sha256=source_sha256,
            attempt_id="alignment-attempt-1",
            start_ns=0,
            end_ns=1_000_000_000,
            streams=streams,
        ),
        AlignmentProfileV1(
            profile_id="alignment-30hz-v1",
            converter_version="be12-system-adapter/1",
            frequency_hz=30,
            required_modalities=frozenset(streams),
            default_tolerance_ns=20_000_000,
        ),
    )


def _catalog_steps(rows: Sequence[Any]) -> tuple[StepRecord, ...]:
    result = []
    for row in rows:
        assert all(
            len(value.source_timestamps_ns) == 1 for value in row.modalities.values() if value.valid
        )
        result.append(
            StepRecord(
                rollout_id=row.rollout_id,
                step_index=row.step_index,
                timestamp_ns=row.timestamp_ns,
                modalities={name: value.value for name, value in row.modalities.items()},
                source_timestamps_ns={
                    name: value.source_timestamps_ns if value.valid else ()
                    for name, value in row.modalities.items()
                },
                time_error_ns={name: value.time_error_ns for name, value in row.modalities.items()},
                valid={name: value.valid for name, value in row.modalities.items()},
                repeated={name: value.repeated for name, value in row.modalities.items()},
                sample_valid=row.sample_valid,
            )
        )
    return tuple(result)



def test_complete_pipeline_and_duplicate_recovery_invariants(tmp_path: Path) -> None:
    operator = AuthContext(
        subject_id="collector-annotator",
        project_ids=frozenset({PROJECT_ID}),
        region_codes=frozenset({REGION_CODE}),
        scope_pairs=frozenset({(PROJECT_ID, None)}),
        scoped_capabilities=frozenset({(PROJECT_ID, "upload.manage"), (PROJECT_ID, "role.annotator")}),
    )
    from dataclasses import replace

    reviewer = replace(operator, subject_id="reviewer", scoped_capabilities=frozenset({(PROJECT_ID, "role.reviewer")}))
    ScopeGuard.require(operator, PROJECT_ID, REGION_CODE)
    operator.require_capability("upload.manage", PROJECT_ID)
    raw = (FIXTURES / "mcap" / "legal.mcap").read_bytes()
    manifest = _manifest(raw)

    storage = InMemoryObjectStorage()
    persistence = InMemoryIngestPersistence()
    upload = UploadSessionService(storage, persistence)
    session = upload.create_session(
        manifest=manifest,
        region_code=REGION_CODE,
        idempotency_key="e2e-upload",
    )
    replayed_session = upload.create_session(
        manifest=manifest,
        region_code=REGION_CODE,
        idempotency_key="e2e-upload-duplicate-message",
    )
    assert replayed_session == session
    assert persistence.get_rollout(PROJECT_ID, ROLLOUT_ID) is not None
    assert persistence.find_session(PROJECT_ID, ROLLOUT_ID) == session
    uploaded = storage.upload_part(
        session.multipart_upload_id,
        1,
        raw,
        key=session.object_key,
    )
    upload.complete_upload(
        session.session_id,
        [CompletedPart(part_number=1, etag=uploaded.etag)],
    )
    committed = upload.commit_manifest(
        organization_id="org-a", session_id=session.session_id, manifest=manifest
    )
    assert (
        upload.commit_manifest(
            organization_id="org-a", session_id=session.session_id, manifest=manifest
        )
        == committed
    )
    assert len(storage.objects) == 2  # immutable Raw plus the manifest commit marker

    verification = McapVerifier(
        _ReadableIngestStorage(storage),
        FakeDecoderProbe(),
    ).verify(
        rollout_id=ROLLOUT_ID,
        object_key=committed.object_key,
        source_sha256=committed.sha256,
        required_topics=TOPICS,
        known_optional_topics=set(),
    )
    assert verification.status.value == "RAW_VERIFIED"

    quality_data, quality_profile = _quality_input(committed.sha256)
    quality = QualityEngine().evaluate(quality_data, quality_profile)
    assert quality.status.value == "PASS"

    alignment_data, alignment_profile = _alignment_input(committed.sha256)
    staged, aligned_rows = AlignmentEngine().align_in_memory(alignment_data, alignment_profile)
    assert staged.row_count == 30
    assert all(row.sample_valid for row in aligned_rows)

    steps = _catalog_steps(aligned_rows)
    snapshot = DatasetSchemaSnapshot.create(
        project_id=PROJECT_ID,
        dataset_id=DATASET_ID,
        schema_snapshot_id="schema-v1",
        frequency_hz=30,
        fields={
            "/camera/front/image": "string",
            "/joint_states": "list<float64>",
            "/action": "list<float64>",
            "/points": "string",
        },
    )
    catalog_manifest = CatalogFragmentManifest(
        project_id=PROJECT_ID,
        dataset_id=DATASET_ID,
        schema_snapshot_id=snapshot.schema_snapshot_id,
        schema_fingerprint=snapshot.fingerprint,
        frequency_hz=30,
        rollout_id=ROLLOUT_ID,
        source_sha256=committed.sha256,
        converter_version=staged.converter_version,
        attempt_id=staged.attempt_id,
        fragment_uri=staged.staging_uri,
        step_count=len(steps),
        content_hash=compute_fragment_hash(steps),
    )
    catalog = InMemoryLanceCatalog()
    catalog.register_schema(snapshot)
    version, ready = catalog.commit_fragment(catalog_manifest, steps)
    replay_version, replay_ready = catalog.commit_fragment(
        catalog_manifest.model_copy(
            update={"attempt_id": "alignment-retry", "fragment_uri": "fake://retry/fragment"}
        ),
        steps,
    )
    assert (replay_version, replay_ready) == (version, ready)
    assert len(catalog.list_versions(DATASET_ID)) == 1
    assert len(catalog.read_steps(DATASET_ID, ROLLOUT_ID, 0, 100).steps) == 30

    annotations = InMemoryAnnotationService()
    task = annotations.create_task(
        task_id="annotation-task-1",
        project_id=PROJECT_ID,
        dataset_id=DATASET_ID,
        dataset_version=version.version,
        rollout_id=ROLLOUT_ID,
        base_step_count=30,
    )
    task = annotations.claim(task.task_id, operator)
    operation = AnnotationOperation(
        operation_id="exclude-2-4",
        kind=OperationKind.EXCLUDE,
        start_step=2,
        end_step=4,
        reason="golden operator exclusion",
    )
    revision = annotations.save_draft(
        task.task_id,
        operator,
        [operation],
        expected_revision=0,
        if_match=task.etag,
        client_mutation_id="annotation-mutation-1",
    )
    replay_revision = annotations.save_draft(
        task.task_id,
        operator,
        [operation],
        expected_revision=0,
        if_match=task.etag,
        client_mutation_id="annotation-mutation-1",
    )
    assert replay_revision == revision
    assert [item.revision for item in annotations.list_revisions(task.task_id, operator)] == [
        0,
        1,
    ]
    submitted = annotations.submit(
        task.task_id,
        operator,
        expected_revision=revision.revision,
        if_match=annotations.get_task(task.task_id).etag,
    )
    approved = annotations.review(
        task.task_id,
        reviewer,
        ReviewDecision.APPROVE,
        revision=revision.revision,
        if_match=submitted.etag,
    )
    assert approved is not None
    reviews = annotations.list_reviews(task.task_id, operator)
    assert len(reviews) == 1
    assert submitted.submitted_by == operator.subject_id
    assert reviews[0].reviewer_id == reviewer.subject_id != submitted.submitted_by

