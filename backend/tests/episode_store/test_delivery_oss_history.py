from __future__ import annotations

from datetime import datetime, timezone

from hc_data_platform.core.context import RequestContext, bind_request_context, reset_request_context
from hc_data_platform.episode_store.delivery_models import (
    EpisodeDeliveryMember,
    EpisodeDeliveryPlan,
)
from hc_data_platform.episode_store.delivery_repository import (
    PostgresEpisodeDeliveries,
    public_job,
)
from hc_data_platform.episode_store.models import DataVersionRef, EpisodeIdentity


def _make_ready_row():
    data = DataVersionRef(
        identity=EpisodeIdentity(
            organization_id="01",
            project_id="01",
            region_code="global",
            dataset_id="ds_1",
            episode_id="ep_1",
            rollout_id="ro_1",
        ),
        data_version_id="dv_" + "1" * 64,
        version=1,
        frame_count=10,
        storage_format="lerobot_v3",
        content_hash="c" * 64,
        schema_snapshot_id="ss_1",
        package_prefix="episodes/01/01/global/ds_1/ep_1/v1",
    )
    plan = EpisodeDeliveryPlan(
        members=(
            EpisodeDeliveryMember(
                data=data,
                manifest_sha256="a" * 64,
                root="episode",
                file_count=3,
                byte_count=100,
            ),
        ),
        archive_format="independent_episode_zip/1",
    )
    now = datetime(2026, 12, 24, 3, 0, tzinfo=timezone.utc)
    return {
        "job_id": plan.job_id,
        "plan": plan.model_dump(mode="json"),
        "status": "READY",
        "phase": "completed",
        "generation": 1,
        "attempts": 1,
        "processed_files": 3,
        "processed_bytes": 100,
        "total_files": 3,
        "total_bytes": 100,
        "uploaded_bytes": 100,
        "artifact_key": f"episode-deliveries/{plan.job_id}.zip",
        "artifact_sha256": "b" * 64,
        "size_bytes": 100,
        "error_code": None,
        "created_at": now,
        "updated_at": now,
        "oss_exports": [
            {
                "oss_uri": "oss://bucket/prefix/exports/01/01/global/u1/test.zip",
                "filename": "test.zip",
                "size_bytes": 100,
                "exported_at": now.isoformat(),
            }
        ],
    }


def test_public_job_populates_artifact_oss_uri_and_oss_exports():
    class FakeStorage:
        def persistent_oss_uri(self, key: str) -> str:
            return f"oss://bucket/prefix/{key}"

    row = _make_ready_row()
    job_plain = public_job(row)
    assert job_plain.artifact_oss_uri is None
    assert len(job_plain.oss_exports) == 1
    assert job_plain.oss_exports[0].filename == "test.zip"

    job_with_storage = public_job(row, storage=FakeStorage())
    assert job_with_storage.artifact_oss_uri == f"oss://bucket/prefix/{row['artifact_key']}"


def test_record_oss_export_prepends_deduplicates_and_audits():
    row = _make_ready_row()
    executed: list[tuple[str, tuple]] = []
    audits: list[tuple[str, dict]] = []

    class FakeCursor:
        def execute(self, sql, params=()):
            executed.append((sql, params))

    class FakeTx:
        def __enter__(self):
            return FakeCursor()

        def __exit__(self, *args):
            return False

    repo = object.__new__(PostgresEpisodeDeliveries)
    repo.transaction = lambda: FakeTx()
    repo._get = lambda cursor, job_id, lock=False: dict(row)
    repo.audit = lambda cursor, r, actor_id, action, details: audits.append((action, details))

    ctx = RequestContext(organization_id="01", project_id="01", region_code="global")
    token = bind_request_context(ctx)
    try:
        repo.record_oss_export(
            row,
            oss_uri="oss://bucket/prefix/exports/01/01/global/u1/test.zip",
            filename="test.zip",
            size_bytes=100,
            actor_id="actor-1",
        )
    finally:
        reset_request_context(token)

    assert len(executed) == 1
    assert "SET oss_exports=" in executed[0][0]
    import json

    merged = json.loads(executed[0][1][0])
    assert len(merged) == 1  # deduplicated by oss_uri
    assert merged[0]["oss_uri"] == "oss://bucket/prefix/exports/01/01/global/u1/test.zip"
    assert audits[0][0] == "episode.delivery.exported_to_oss"
