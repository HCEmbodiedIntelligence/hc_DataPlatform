from __future__ import annotations

import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

import pytest

psycopg = pytest.importorskip("psycopg")

from hc_data_platform.aligned_media.models import (  # noqa: E402
    AlignedMediaArtifactStatus,
    AlignedMediaArtifactV1,
    AlignedMediaScopeV1,
)
from hc_data_platform.alignment.models import (  # noqa: E402
    AlignmentInputV1,
    ModalityKind,
    ModalityStreamV1,
    TimedSampleV1,
)
from hc_data_platform.core.context import (  # noqa: E402
    RequestContext,
    bind_request_context,
    reset_request_context,
)
from hc_data_platform.core.dbapi import (  # noqa: E402
    normalize_postgres_dsn,
    psycopg_connection_factory,
)
from hc_data_platform.dataset_registry.ingest_projection import (  # noqa: E402
    DatasetIngestProjectionConflict,
    PostgresDatasetIngestProjector,
    _stream_kind,
    _value_kind,
)
from hc_data_platform.ingest.manifest import preflight_manifest  # noqa: E402
from hc_data_platform.ingest.models import (  # noqa: E402
    ManifestCameraV1,
    ManifestFileV1,
    ManifestTopicV1,
    RolloutManifestV1,
)
from hc_data_platform.data_formats.catalog_models import (  # noqa: E402
    DatasetVersionRef,
    DerivedReadyV1,
)
from hc_data_platform.workflow.models import IngestProjectionSourceV1  # noqa: E402

pytestmark = pytest.mark.integration

NOW = datetime(2026, 8, 21, 6, tzinfo=timezone.utc)
REGION = "cn-ingest-viewer"


def test_unitree_object_payloads_project_as_numeric_viewer_streams() -> None:
    assert _value_kind(({"names": ["a"], "positions": [1.0]},)) == "VECTOR"
    assert _value_kind(({"names": ["a"], "values": [2.0]},)) == "VECTOR"
    assert _value_kind(({"position_xyz": [1, 2, 3], "orientation_wxyz": [1, 0, 0, 0]},)) == "VECTOR"
    assert (
        _stream_kind("/humanoid/observation/state", ModalityKind.CONTINUOUS, "VECTOR")
        == "JOINT_STATE"
    )
    assert _stream_kind("/robot/end_effector/state", ModalityKind.CONTINUOUS, "VECTOR") == "POSE"
    assert _value_kind(({"source_format": "lerobot"},)) == "EVENT"


def _database_dsn() -> str:
    value = os.getenv("HC_TEST_POSTGRES_DSN")
    if not value:
        pytest.skip("HC_TEST_POSTGRES_DSN is not set")
    return normalize_postgres_dsn(value)


@contextmanager
def _scope(organization_id: str, project_id: str) -> Iterator[None]:
    token = bind_request_context(
        RequestContext(
            organization_id=organization_id,
            project_id=project_id,
            region_code=REGION,
            subject_id="dataset-ingest-projector-test",
            request_id=str(uuid4()),
            service_identity=True,
        )
    )
    try:
        yield
    finally:
        reset_request_context(token)


def _manifest(
    *,
    project_id: str,
    rollout_id: str,
    data_package_id: str,
    sequence_no: int,
    source_sha256: str,
) -> RolloutManifestV1:
    return RolloutManifestV1(
        project_id=project_id,
        task_id="pick-and-place",
        collection_job_id="job-ingest-viewer",
        rollout_id=rollout_id,
        collection_session_id="collection-session-ingest-viewer",
        recording_request_id=f"request-{rollout_id}",
        data_package_id=data_package_id,
        sequence_no=sequence_no,
        robot_id="robot-ingest-viewer",
        start_time=NOW + timedelta(minutes=sequence_no),
        end_time=NOW + timedelta(minutes=sequence_no, seconds=1),
        cameras=[
            ManifestCameraV1(
                camera_id="camera-front",
                topic="/camera/front/image",
                encoding="jpeg",
            )
        ],
        topics=[
            ManifestTopicV1(name="/camera/front/image", required=True),
            ManifestTopicV1(name="/joint_states", required=True),
        ],
        expected_topics=["/camera/front/image", "/joint_states"],
        actual_topics=["/camera/front/image", "/joint_states"],
        files=[
            ManifestFileV1(
                path="captures/recording.mcap",
                size=128,
                sha256=source_sha256,
                crc64=0,
                media_type="application/x-mcap",
                role="RAW_MCAP",
            ),
            ManifestFileV1(
                path="captures/metadata.json",
                size=64,
                sha256="9" * 64,
                crc64=0,
                media_type="application/json",
                role="AUXILIARY",
            ),
        ],
        file_size=128,
        sha256=source_sha256,
        crc64=0,
        compression="none",
        recorder_version="dataset-ingest-projector-test/1",
    )


def _alignment(rollout_id: str, source_sha256: str, attempt: int) -> AlignmentInputV1:
    return AlignmentInputV1(
        rollout_id=rollout_id,
        source_sha256=source_sha256,
        attempt_id=f"attempt-{attempt}",
        start_ns=1_000_000_000,
        end_ns=2_000_000_000,
        streams={
            "/camera/front/image": ModalityStreamV1(
                kind=ModalityKind.IMAGE,
                samples=(
                    TimedSampleV1(timestamp_ns=1_000_000_000, value=b"jpeg-a"),
                    TimedSampleV1(timestamp_ns=1_500_000_000, value=b"jpeg-b"),
                ),
            ),
            "/joint_states": ModalityStreamV1(
                kind=ModalityKind.CONTINUOUS,
                samples=(
                    TimedSampleV1(timestamp_ns=1_000_000_000, value=[0.1, 0.2, 0.3]),
                    TimedSampleV1(timestamp_ns=1_500_000_000, value=[0.4, 0.5, 0.6]),
                ),
            ),
        },
    )


def _source(
    *,
    organization_id: str,
    project_id: str,
    session_id: str,
    manifest: RolloutManifestV1,
    manifest_fingerprint: str,
) -> IngestProjectionSourceV1:
    return IngestProjectionSourceV1(
        organization_id=organization_id,
        project_id=project_id,
        region_code=REGION,
        session_id=session_id,
        rollout_id=manifest.rollout_id,
        data_package_id=manifest.data_package_id,
        object_key=f"private/raw/{project_id}/{manifest.rollout_id}.mcap",
        manifest_key=f"private/raw/{project_id}/{manifest.rollout_id}/manifest.json",
        manifest_fingerprint=manifest_fingerprint,
        source_sha256=manifest.sha256,
    )


def _version(
    *,
    project_id: str,
    dataset_id: str,
    number: int,
    content_hash: str,
    storage_commit_id: str,
    rollouts: tuple[str, ...],
) -> DatasetVersionRef:
    return DatasetVersionRef(
        project_id=project_id,
        dataset_id=dataset_id,
        version=number,
        schema_snapshot_id="schema_ingest_viewer_v1",
        schema_fingerprint="c" * 64,
        frequency_hz=30,
        content_hash=content_hash,
        dataset_uri=f"lance://private/{project_id}/{dataset_id}",
        lance_version=number,
        storage_commit_id=storage_commit_id,
        committed_rollouts=rollouts,
        created_at=NOW + timedelta(minutes=number),
    )


def _ready(
    *,
    project_id: str,
    dataset_id: str,
    number: int,
    rollout_id: str,
    source_sha256: str,
    content_hash: str,
) -> DerivedReadyV1:
    return DerivedReadyV1(
        project_id=project_id,
        dataset_id=dataset_id,
        rollout_id=rollout_id,
        source_sha256=source_sha256,
        converter_version="mcap-source-reference/1",
        dataset_version=number,
        lance_version=number,
        step_count=2,
        content_hash=content_hash,
    )


def _media_artifacts(
    *,
    organization_id: str,
    manifest: RolloutManifestV1,
    ready: DerivedReadyV1,
) -> tuple[AlignedMediaArtifactV1, ...]:
    return tuple(
        AlignedMediaArtifactV1(
            artifact_id=f"media-{ready.dataset_version}-{camera.camera_id}",
            artifact_key=(f"{ready.dataset_version:x}" * 64)[:64],
            scope=AlignedMediaScopeV1(
                organization_id=organization_id,
                project_id=manifest.project_id,
                region_code=REGION,
            ),
            dataset_id=ready.dataset_id,
            rollout_id=ready.rollout_id,
            dataset_version=ready.dataset_version,
            camera_id=camera.topic,
            profile_id="canonical-h264-crf20-v1",
            profile_version="1",
            alignment_version="causal-30hz-v1",
            source_sha256=manifest.sha256,
            status=AlignedMediaArtifactStatus.READY,
            frame_count=ready.step_count,
            duration_seconds=ready.step_count / 30,
            width=1280,
            height=720,
            content_sha256="8" * 64,
            created_at=NOW,
            ready_at=NOW,
        )
        for camera in manifest.cameras
    )


def _seed_manifest(
    dsn: str,
    *,
    organization_id: str,
    project_id: str,
    dataset_id: str,
    session_id: str,
    manifest: RolloutManifestV1,
) -> str:
    preflight = preflight_manifest(manifest)
    with psycopg.connect(dsn) as connection:
        connection.execute(
            """
            INSERT INTO registry.organization_projects (organization_id, project_id, display_name)
            VALUES (%s, %s, 'Ingest projection integration test') ON CONFLICT DO NOTHING
            """,
            (organization_id, project_id),
        )
        connection.execute(
            """
            SELECT set_config('app.organization_id', %s, false),
                   set_config('app.project_id', %s, false),
                   set_config('app.region_code', %s, false),
                   set_config('app.subject_id', 'dataset-ingest-projection-fixture', false),
                   set_config('app.request_id', %s, false)
            """,
            (organization_id, project_id, REGION, str(uuid4())),
        )
        connection.execute(
            """
            INSERT INTO collection_tasks.collection_tasks (
                collection_task_id, organization_id, project_id, dataset_id, task_code,
                name, task_type, scenario, description, target_json, quality_threshold,
                status, version, create_fingerprint, created_at, updated_at
            ) VALUES (
                %s, %s, %s, %s,
                lpad(nextval('collection_tasks.task_code_sequence')::text, 8, '0'),
                'Ingest projection task', 'DATA_CAPTURE', 'integration', '', NULL, NULL,
                'ACTIVE', 1, %s, %s, %s
            ) ON CONFLICT (organization_id, project_id, collection_task_id) DO NOTHING
            """,
            (
                manifest.task_id,
                organization_id,
                project_id,
                dataset_id,
                "7" * 64,
                NOW,
                NOW,
            ),
        )
        connection.execute(
            """
            INSERT INTO ingest.collection_jobs (
                project_id, region_code, task_id, collection_job_id, robot_id,
                status, created_at, updated_at
            ) VALUES (%s, %s, %s, %s, %s, 'COLLECTING', %s, %s)
            ON CONFLICT DO NOTHING
            """,
            (
                project_id,
                REGION,
                manifest.task_id,
                manifest.collection_job_id,
                manifest.robot_id,
                NOW,
                NOW,
            ),
        )
        connection.execute(
            """
            INSERT INTO ingest.rollouts (
                project_id, region_code, collection_job_id, rollout_id, sequence_no,
                robot_id, source_sha256, status, created_at, updated_at,
                collection_session_id, recording_request_id, data_package_id
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, 'RAW_COMMITTED', %s, %s, %s, %s, %s)
            """,
            (
                project_id,
                REGION,
                manifest.collection_job_id,
                manifest.rollout_id,
                manifest.sequence_no,
                manifest.robot_id,
                manifest.sha256,
                NOW,
                NOW,
                manifest.collection_session_id,
                manifest.recording_request_id,
                manifest.data_package_id,
            ),
        )
        connection.execute(
            """
            INSERT INTO ingest.upload_sessions (
                session_id, project_id, region_code, rollout_id, object_key,
                multipart_upload_id, expected_sha256, expected_size, expected_crc64,
                manifest_fingerprint, status, created_at, updated_at, completed_at,
                data_package_id, source_type
            ) VALUES (%s, %s, %s, %s, %s, NULL, %s, %s, %s, %s,
                      'RAW_COMMITTED', %s, %s, %s, %s, 'BROWSER_MULTIPART')
            """,
            (
                session_id,
                project_id,
                REGION,
                manifest.rollout_id,
                f"raw/{project_id}/{manifest.rollout_id}",
                manifest.sha256,
                manifest.file_size,
                manifest.crc64,
                preflight.manifest_fingerprint,
                NOW,
                NOW,
                NOW,
                manifest.data_package_id,
            ),
        )
        connection.execute(
            """
            INSERT INTO ingest.manifest_discoveries (
                session_id, project_id, region_code, data_package_id,
                manifest_fingerprint, preflight_json, created_at
            ) VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s)
            """,
            (
                session_id,
                project_id,
                REGION,
                manifest.data_package_id,
                preflight.manifest_fingerprint,
                preflight.model_dump_json(),
                NOW,
            ),
        )
    return preflight.manifest_fingerprint


def _cleanup(dsn: str, *, organization_id: str, project_id: str) -> None:
    with psycopg.connect(dsn) as connection:
        connection.execute("SET LOCAL session_replication_role = replica")
        for table in (
            "dataset_registry.dataset_version_review_findings",
            "dataset_registry.dataset_version_successor_drafts",
            "dataset_registry.dataset_version_review_decisions",
            "dataset_registry.dataset_version_async_jobs",
            "dataset_registry.dataset_version_operational_inventory",
            "dataset_registry.dataset_version_required_storage",
            "dataset_registry.dataset_version_manifest_entries",
            "dataset_registry.dataset_version_schema_details",
            "dataset_registry.dataset_version_episode_revisions",
            "dataset_registry.dataset_version_content_projections",
            "dataset_registry.dataset_version_episodes",
            "dataset_registry.dataset_version_capacity_facts",
            "dataset_registry.dataset_version_source_provenance",
            "dataset_registry.dataset_version_schema_summaries",
            "dataset_registry.dataset_detail_facts",
            "dataset_registry.dataset_versions",
            "dataset_registry.datasets",
        ):
            connection.execute(f"DELETE FROM {table} WHERE project_id = %s", (project_id,))
        connection.execute(
            "DELETE FROM collection_tasks.collection_tasks "
            "WHERE organization_id = %s AND project_id = %s",
            (organization_id, project_id),
        )
        for table in (
            "ingest.workflow_triggers",
            "ingest.manifest_discoveries",
            "ingest.upload_parts",
            "ingest.upload_objects",
            "ingest.rollout_objects",
            "ingest.upload_sessions",
            "ingest.rollouts",
            "ingest.collection_jobs",
        ):
            connection.execute(f"DELETE FROM {table} WHERE project_id = %s", (project_id,))
        connection.execute(
            "DELETE FROM core.audit_integrity_entries WHERE project_id = %s", (project_id,)
        )
        connection.execute("DELETE FROM core.audit_events WHERE project_id = %s", (project_id,))
        connection.execute(
            "DELETE FROM core.audit_integrity_heads WHERE project_id = %s", (project_id,)
        )
        connection.execute(
            "DELETE FROM registry.organization_projects "
            "WHERE organization_id = %s AND project_id = %s",
            (organization_id, project_id),
        )


def _count(cursor: Any, table: str, project_id: str, dataset_id: str) -> int:
    cursor.execute(
        f"SELECT count(*) FROM {table} WHERE project_id = %s AND dataset_id = %s",
        (project_id, dataset_id),
    )
    return int(cursor.fetchone()[0])


def test_ingest_commit_projects_idempotent_cumulative_viewer_snapshots() -> None:
    dsn = _database_dsn()
    suffix = uuid4().hex[:12]
    organization_id = f"organization-ingest-{suffix}"
    project_id = f"project-ingest-{suffix}"
    dataset_id = f"dataset_ingest_{suffix}"
    projector = PostgresDatasetIngestProjector(psycopg_connection_factory(dsn))
    first_manifest = _manifest(
        project_id=project_id,
        rollout_id=f"rollout-{suffix}-1",
        data_package_id=f"package-{suffix}-1",
        sequence_no=1,
        source_sha256="a" * 64,
    )
    first_session = str(uuid4())
    first_fingerprint = _seed_manifest(
        dsn,
        organization_id=organization_id,
        project_id=project_id,
        dataset_id=dataset_id,
        session_id=first_session,
        manifest=first_manifest,
    )
    first_source = _source(
        organization_id=organization_id,
        project_id=project_id,
        session_id=first_session,
        manifest=first_manifest,
        manifest_fingerprint=first_fingerprint,
    )
    first_version = _version(
        project_id=project_id,
        dataset_id=dataset_id,
        number=1,
        content_hash="d" * 64,
        storage_commit_id="e" * 64,
        rollouts=(first_manifest.rollout_id,),
    )
    first_ready = _ready(
        project_id=project_id,
        dataset_id=dataset_id,
        number=1,
        rollout_id=first_manifest.rollout_id,
        source_sha256=first_manifest.sha256,
        content_hash=first_version.content_hash,
    )

    def project_first() -> object:
        with _scope(organization_id, project_id):
            return projector.project(
                source=first_source,
                alignment=_alignment(first_manifest.rollout_id, first_manifest.sha256, 1),
                schema_snapshot_id=first_version.schema_snapshot_id,
                frequency_hz=first_version.frequency_hz,
                version=first_version,
                ready=first_ready,
                media_artifacts=_media_artifacts(
                    organization_id=organization_id,
                    manifest=first_manifest,
                    ready=first_ready,
                ),
            )

    try:
        with ThreadPoolExecutor(max_workers=4) as executor:
            first_targets = tuple(executor.map(lambda _index: project_first(), range(4)))
        assert len(set(first_targets)) == 1
        first_target = first_targets[0]

        second_manifest = _manifest(
            project_id=project_id,
            # A rollout ID is an identity, not a commit-order key.  This second
            # commit intentionally sorts before the first rollout.
            rollout_id=f"rollout-{suffix}-0",
            data_package_id=f"package-{suffix}-2",
            sequence_no=2,
            source_sha256="b" * 64,
        )
        second_session = str(uuid4())
        second_fingerprint = _seed_manifest(
            dsn,
            organization_id=organization_id,
            project_id=project_id,
            dataset_id=dataset_id,
            session_id=second_session,
            manifest=second_manifest,
        )
        second_source = _source(
            organization_id=organization_id,
            project_id=project_id,
            session_id=second_session,
            manifest=second_manifest,
            manifest_fingerprint=second_fingerprint,
        )
        second_version = _version(
            project_id=project_id,
            dataset_id=dataset_id,
            number=2,
            content_hash="f" * 64,
            storage_commit_id="1" * 64,
            rollouts=(first_manifest.rollout_id, second_manifest.rollout_id),
        )
        second_ready = _ready(
            project_id=project_id,
            dataset_id=dataset_id,
            number=2,
            rollout_id=second_manifest.rollout_id,
            source_sha256=second_manifest.sha256,
            content_hash=second_version.content_hash,
        )
        with _scope(organization_id, project_id):
            second_target = projector.project(
                source=second_source,
                alignment=_alignment(second_manifest.rollout_id, second_manifest.sha256, 2),
                schema_snapshot_id=second_version.schema_snapshot_id,
                frequency_hz=second_version.frequency_hz,
                version=second_version,
                ready=second_ready,
                media_artifacts=_media_artifacts(
                    organization_id=organization_id,
                    manifest=second_manifest,
                    ready=second_ready,
                ),
            )

        assert first_target.dataset_id == dataset_id
        assert first_target.version_id == "version_lance_1"
        assert second_target.version_id == "version_lance_2"
        assert second_target.episode_id != first_target.episode_id

        with psycopg.connect(dsn) as connection, connection.cursor() as cursor:
            assert _count(cursor, "dataset_registry.dataset_versions", project_id, dataset_id) == 2
            cursor.execute(
                """
                SELECT version_id, count(*)
                  FROM dataset_registry.dataset_version_episodes
                 WHERE project_id = %s AND dataset_id = %s
                 GROUP BY version_id ORDER BY version_id
                """,
                (project_id, dataset_id),
            )
            assert cursor.fetchall() == [("version_lance_1", 1), ("version_lance_2", 2)]
            cursor.execute(
                """
                SELECT version_id, count(*)
                  FROM dataset_registry.dataset_version_source_provenance
                 WHERE project_id = %s AND dataset_id = %s
                 GROUP BY version_id ORDER BY version_id
                """,
                (project_id, dataset_id),
            )
            assert cursor.fetchall() == [("version_lance_1", 1), ("version_lance_2", 2)]
            cursor.execute(
                """
                SELECT capacity_document ->> 'source_bytes'
                  FROM dataset_registry.dataset_version_capacity_facts
                 WHERE project_id = %s AND dataset_id = %s AND version_id = 'version_lance_2'
                """,
                (project_id, dataset_id),
            )
            assert cursor.fetchone() == ("384",)
            cursor.execute(
                """
                SELECT revision_document
                  FROM dataset_registry.dataset_version_episode_revisions
                 WHERE project_id = %s AND dataset_id = %s AND version_id = 'version_lance_2'
                 ORDER BY ordinal
                """,
                (project_id, dataset_id),
            )
            revisions = [row[0] for row in cursor.fetchall()]
            assert len(revisions) == 2
            for revision in revisions:
                streams = {item["channel_path"]: item for item in revision["streams"]}
                assert streams["/camera/front/image"]["aligned_media_binding"]["fps"] == 30
                assert streams["/joint_states"]["data_binding"]["value_kind"] == "VECTOR"
                assert "object_key" not in str(revision)
                assert "mcap://" not in str(revision)
            cursor.execute(
                """
                SELECT count(*) FROM core.audit_events
                 WHERE project_id = %s AND action = 'dataset.ingest_version.projected'
                """,
                (project_id,),
            )
            assert cursor.fetchone() == (2,)

        conflicting_version = first_version.model_copy(update={"storage_commit_id": "2" * 64})
        with (
            _scope(organization_id, project_id),
            pytest.raises(
                DatasetIngestProjectionConflict,
                match="disagrees with the Lance commit",
            ),
        ):
            projector.project(
                source=first_source,
                alignment=_alignment(first_manifest.rollout_id, first_manifest.sha256, 1),
                schema_snapshot_id=conflicting_version.schema_snapshot_id,
                frequency_hz=conflicting_version.frequency_hz,
                version=conflicting_version,
                ready=first_ready,
                media_artifacts=_media_artifacts(
                    organization_id=organization_id,
                    manifest=first_manifest,
                    ready=first_ready,
                ),
            )
    finally:
        _cleanup(dsn, organization_id=organization_id, project_id=project_id)


def test_incremental_projection_writer_hashes_schema_order_updates_and_conflicts() -> None:
    from hc_data_platform.security.audit import canonical_hash

    dsn = _database_dsn()
    suffix = uuid4().hex[:12]
    organization_id = f"organization-inc-{suffix}"
    project_id = f"project-inc-{suffix}"
    dataset_id = f"dataset_inc_{suffix}"
    projector = PostgresDatasetIngestProjector(psycopg_connection_factory(dsn))

    def make_alignment(rollout_id: str, source_sha256: str, seq: int, extra_topic: str | None = None):
        start_ns = 1_787_292_000_000_000_000 + seq * 1_000_000_000
        streams: dict[str, Any] = {
            "/camera/front/image": ModalityStreamV1(
                kind=ModalityKind.IMAGE,
                samples=(TimedSampleV1(timestamp_ns=start_ns, value={"frame_index": 0}),),
            ),
            "/joint_states": ModalityStreamV1(
                kind=ModalityKind.CONTINUOUS,
                samples=(TimedSampleV1(timestamp_ns=start_ns, value=[0.1, 0.2]),),
            ),
        }
        if extra_topic is not None:
            streams[extra_topic] = ModalityStreamV1(
                kind=ModalityKind.CONTINUOUS,
                samples=(TimedSampleV1(timestamp_ns=start_ns, value=float(seq)),),
            )
        return AlignmentInputV1(
            rollout_id=rollout_id,
            source_sha256=source_sha256,
            attempt_id=f"attempt-{seq}",
            start_ns=start_ns,
            end_ns=start_ns + 1_000_000_000,
            streams=streams,
        )

    m1 = _manifest(
        project_id=project_id,
        rollout_id=f"rollout-{suffix}-1",
        data_package_id=f"package-{suffix}-1",
        sequence_no=1,
        source_sha256="1" * 64,
    )
    s1 = str(uuid4())
    fp1 = _seed_manifest(dsn, organization_id=organization_id, project_id=project_id, dataset_id=dataset_id, session_id=s1, manifest=m1)
    src1 = _source(organization_id=organization_id, project_id=project_id, session_id=s1, manifest=m1, manifest_fingerprint=fp1)
    v1 = _version(project_id=project_id, dataset_id=dataset_id, number=1, content_hash="a" * 64, storage_commit_id="b" * 64, rollouts=(m1.rollout_id,))
    r1 = _ready(project_id=project_id, dataset_id=dataset_id, number=1, rollout_id=m1.rollout_id, source_sha256=m1.sha256, content_hash=v1.content_hash)

    m2 = _manifest(
        project_id=project_id,
        rollout_id=f"rollout-{suffix}-2",
        data_package_id=f"package-{suffix}-2",
        sequence_no=2,
        source_sha256="2" * 64,
    )
    s2 = str(uuid4())
    fp2 = _seed_manifest(dsn, organization_id=organization_id, project_id=project_id, dataset_id=dataset_id, session_id=s2, manifest=m2)
    src2 = _source(organization_id=organization_id, project_id=project_id, session_id=s2, manifest=m2, manifest_fingerprint=fp2)
    v2 = _version(project_id=project_id, dataset_id=dataset_id, number=2, content_hash="c" * 64, storage_commit_id="d" * 64, rollouts=(m1.rollout_id, m2.rollout_id))
    r2 = _ready(project_id=project_id, dataset_id=dataset_id, number=2, rollout_id=m2.rollout_id, source_sha256=m2.sha256, content_hash=v2.content_hash)

    try:
        with _scope(organization_id, project_id):
            projector.project(
                source=src1,
                alignment=make_alignment(m1.rollout_id, m1.sha256, 1, extra_topic="/zeta_scalar"),
                schema_snapshot_id=v1.schema_snapshot_id,
                frequency_hz=v1.frequency_hz,
                version=v1,
                ready=r1,
                media_artifacts=_media_artifacts(organization_id=organization_id, manifest=m1, ready=r1),
            )
            projector.project(
                source=src2,
                alignment=make_alignment(m2.rollout_id, m2.sha256, 2, extra_topic="/alpha_scalar"),
                schema_snapshot_id=v2.schema_snapshot_id,
                frequency_hz=v2.frequency_hz,
                version=v2,
                ready=r2,
                media_artifacts=_media_artifacts(organization_id=organization_id, manifest=m2, ready=r2),
            )

        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            # Verify schema channel insertion order preserved: ep1 (/camera/front/image, /joint_states, /zeta_scalar) + new /alpha_scalar
            cur.execute(
                "SELECT schema_document FROM dataset_registry.dataset_version_schema_details "
                "WHERE project_id=%s AND dataset_id=%s AND version_id='version_lance_2'",
                (project_id, dataset_id),
            )
            schema_doc = cur.fetchone()[0]
            assert [c["name"] for c in schema_doc["channels"]] == [
                "/camera/front/image",
                "/joint_states",
                "/zeta_scalar",
                "/alpha_scalar",
            ]

            # Verify manifest_summary.sha256 matches canonical_hash of (v1 entries ordered by entry_id + v2 new entry) AND audit after_hash matches version_document
            cur.execute(
                "SELECT episode_id, entry_document FROM dataset_registry.dataset_version_manifest_entries "
                "WHERE project_id=%s AND dataset_id=%s AND version_id='version_lance_1' AND entry_role='REVISION' ORDER BY entry_id",
                (project_id, dataset_id),
            )
            v1_docs = cur.fetchall()
            cur.execute(
                "SELECT episode_id, entry_document FROM dataset_registry.dataset_version_manifest_entries "
                "WHERE project_id=%s AND dataset_id=%s AND version_id='version_lance_2' AND entry_role='REVISION'",
                (project_id, dataset_id),
            )
            v2_by_ep = {ep: doc for ep, doc in cur.fetchall()}
            v1_eps = {ep for ep, _ in v1_docs}
            entry_docs = [doc for _, doc in v1_docs] + [doc for ep, doc in v2_by_ep.items() if ep not in v1_eps]
            cur.execute(
                "SELECT version_document FROM dataset_registry.dataset_versions "
                "WHERE project_id=%s AND dataset_id=%s AND version_id='version_lance_2'",
                (project_id, dataset_id),
            )
            v2_doc = cur.fetchone()[0]
            assert v2_doc["manifest"]["sha256"] == canonical_hash(entry_docs)
            cur.execute(
                "SELECT after_hash FROM core.audit_events "
                "WHERE project_id=%s AND resource_id='version_lance_2' AND action='dataset.ingest_version.projected'",
                (project_id,),
            )
            assert cur.fetchone()[0] == canonical_hash(v2_doc)

            # Verify episode_document & revision_document carry-forward version_id updated cleanly
            cur.execute(
                "SELECT DISTINCT episode_document->>'version_id' FROM dataset_registry.dataset_version_episodes "
                "WHERE project_id=%s AND dataset_id=%s AND version_id='version_lance_2'",
                (project_id, dataset_id),
            )
            assert cur.fetchall() == [("version_lance_2",)]

            # Verify updating an existing episode_id (re-projecting rollout-1 on version_lance_3) falls back cleanly and preserves channel order
            v3 = _version(project_id=project_id, dataset_id=dataset_id, number=3, content_hash="e" * 64, storage_commit_id="f" * 64, rollouts=(m1.rollout_id, m2.rollout_id, "rollout-extra-for-len"))
            m1_upd = m1.model_copy(update={"sha256": "9" * 64})
            r3 = _ready(project_id=project_id, dataset_id=dataset_id, number=3, rollout_id=m1.rollout_id, source_sha256=m1_upd.sha256, content_hash=v3.content_hash)
            # Direct writer call for existing episode_id update path
            with _scope(organization_id, project_id):
                from hc_data_platform.dataset_registry.projection_models import (
                    ProjectionFacts,
                    projection_target,
                )
                src1_upd = src1.model_copy(update={"source_sha256": m1_upd.sha256})
                t3 = projection_target(src1_upd, v3, r3)
                with projector._connection_factory() as wconn:
                    with wconn.cursor() as wcur:
                        projector.projections.write(
                            wcur,
                            source=src1_upd,
                            alignment=make_alignment(m1.rollout_id, m1_upd.sha256, 3, extra_topic="/beta_scalar"),
                            schema_snapshot_id=v3.schema_snapshot_id,
                            frequency_hz=v3.frequency_hz,
                            version=v3,
                            ready=r3,
                            target=t3,
                            facts=ProjectionFacts(
                                collection_task_id=m1.task_id,
                                robot_id=m1.robot_id,
                                started_at=m1.start_time,
                                camera_topics=frozenset({"/camera/front/image"}),
                                source_size_bytes=0,
                                upload_id=src1.session_id,
                            ),
                            media_artifacts=_media_artifacts(organization_id=organization_id, manifest=m1_upd, ready=r3),
                        )
                    wconn.commit()
            cur.execute(
                "SELECT schema_document FROM dataset_registry.dataset_version_schema_details "
                "WHERE project_id=%s AND dataset_id=%s AND version_id='version_lance_3'",
                (project_id, dataset_id),
            )
            v3_schema = cur.fetchone()[0]
            assert [c["name"] for c in v3_schema["channels"]] == [
                "/beta_scalar",
                "/camera/front/image",
                "/joint_states",
                "/alpha_scalar",
            ]

            # Corrupt manifest entry in version_lance_2 and verify conflict detection
            cur.execute(
                "DELETE FROM dataset_registry.dataset_version_manifest_entries "
                "WHERE project_id=%s AND dataset_id=%s AND version_id='version_lance_2' AND episode_id=%s",
                (project_id, dataset_id, t3.episode_id),
            )
            conn.commit()
            v3_bad = _version(project_id=project_id, dataset_id=dataset_id, number=3, content_hash="e" * 64, storage_commit_id="f" * 64, rollouts=(m1.rollout_id, m2.rollout_id, "r3"))
            with _scope(organization_id, project_id), pytest.raises(DatasetIngestProjectionConflict, match="incomplete Manifest entries"):
                m4 = _manifest(project_id=project_id, rollout_id=f"rollout-{suffix}-4", data_package_id=f"package-{suffix}-4", sequence_no=4, source_sha256="4" * 64)
                s4 = str(uuid4())
                fp4 = _seed_manifest(dsn, organization_id=organization_id, project_id=project_id, dataset_id=dataset_id, session_id=s4, manifest=m4)
                src4 = _source(organization_id=organization_id, project_id=project_id, session_id=s4, manifest=m4, manifest_fingerprint=fp4)
                r4 = _ready(project_id=project_id, dataset_id=dataset_id, number=3, rollout_id=m4.rollout_id, source_sha256=m4.sha256, content_hash=v3_bad.content_hash)
                t4 = projection_target(src4, v3_bad, r4)
                # Use a fresh version_id v4_bad to avoid colliding with version_lance_3
                v3_check = v3_bad
                with projector._connection_factory() as wconn2, wconn2.cursor() as wcur:
                    projector.projections.write(
                        wcur,
                        source=src4,
                        alignment=make_alignment(m4.rollout_id, m4.sha256, 4),
                        schema_snapshot_id=v3_check.schema_snapshot_id,
                        frequency_hz=v3_check.frequency_hz,
                        version=v3_check,
                        ready=r4,
                        target=t4.model_copy(update={"version_id": "version_lance_3_bad"}),
                        facts=ProjectionFacts(
                            collection_task_id=m4.task_id,
                            robot_id=m4.robot_id,
                            started_at=m4.start_time,
                            camera_topics=frozenset({"/camera/front/image"}),
                            source_size_bytes=10,
                            upload_id=src4.session_id,
                        ),
                        media_artifacts=_media_artifacts(organization_id=organization_id, manifest=m4, ready=r4),
                    )
    finally:
        _cleanup(dsn, organization_id=organization_id, project_id=project_id)
