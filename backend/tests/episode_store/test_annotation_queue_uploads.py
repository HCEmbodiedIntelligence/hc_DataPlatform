"""The annotation queue reports every actual submission of the pinned version."""

from uuid import uuid4

import pytest

from hc_data_platform.annotation.model_episodes import model_episodes
from hc_data_platform.ingest.upload_batches import register
from tests.episode_store.test_annotation_bindings_services import actor, publish_schema
from tests.episode_store.test_commit_services import scoped


@pytest.mark.integration
@pytest.mark.parametrize(
    "prepared_bundle", [{"identity": {"rollout_id": "native-" + uuid4().hex}}], indirect=True
)
def test_queue_returns_all_matching_batches_including_missing_lineage(target):
    packages, source, annotation, automatic, request = target
    ref = request.data_ref
    scope = ref.identity.scope
    upload = "upload-" + uuid4().hex

    def queue_row():
        rows = annotation.list_tasks(project_id=scope[1], actor=actor(ref.identity))
        return next(row for row in rows if row.task_id == task.task_id)

    with scoped(source):
        publish_schema(source, annotation)
        task = automatic.ensure_task(request)
        assert queue_row().upload_batches == ()
        assert queue_row().uploaded_at is None
        with packages.repository.connections() as db:
            db.execute(
                """INSERT INTO ingest.collection_jobs
                (organization_id,project_id,region_code,task_id,collection_job_id,robot_id,status,created_at,updated_at)
                VALUES (%s,%s,%s,'task',%s,'robot','COMPLETED',now(),now())""",
                (*scope, upload),
            )
            db.execute(
                """INSERT INTO ingest.rollouts
                (organization_id,project_id,region_code,collection_job_id,rollout_id,sequence_no,robot_id,
                 source_sha256,status,created_at,updated_at,collection_session_id,recording_request_id,data_package_id)
                VALUES (%s,%s,%s,%s,%s,1,'robot',%s,'RAW_VERIFIED',now(),now(),%s,%s,%s)""",
                (
                    *scope,
                    upload,
                    ref.identity.rollout_id,
                    source.source_sha256,
                    upload,
                    upload,
                    upload,
                ),
            )
            db.execute(
                """INSERT INTO ingest.raw_sources
                (organization_id,project_id,region_code,raw_source_id,upload_id,dataset_id,source_format,
                 source_format_version,manifest_key,storage_prefix,content_hash,file_count,total_bytes,
                 raw_status,processing_status,created_at,committed_at,updated_at)
                VALUES (%s,%s,%s,%s,%s,%s,'LEROBOT_V3','v3',%s,%s,%s,1,10,
                        'COMMITTED','READY',now(),now(),now())""",
                (
                    *scope,
                    upload,
                    upload,
                    ref.identity.dataset_id,
                    upload + "/manifest",
                    upload,
                    source.source_sha256,
                ),
            )
            db.execute(
                """INSERT INTO ingest.raw_source_episodes
                (organization_id,project_id,region_code,raw_source_id,episode_id,source_episode_index,
                 status,frame_count,dataset_version,data_ref,created_at,updated_at)
                VALUES (%s,%s,%s,%s,%s,0,'READY',%s,%s,%s::jsonb,now(),now())""",
                (
                    *scope,
                    upload,
                    ref.identity.rollout_id,
                    ref.frame_count,
                    request.dataset_version,
                    ref.model_dump_json(),
                ),
            )
            register(db, scope, "web", "web:unrelated", upload + "-other")
        assert queue_row().upload_batches == ()
        assert queue_row().uploaded_at is None
        expected = []
        for channel in ("web", "oss"):
            with packages.repository.connections() as db:
                number = register(db, scope, channel, channel + ":matching", upload)
                submitted = db.execute(
                    """SELECT created_at FROM ingest.upload_batches
                    WHERE (organization_id,project_id,region_code,batch_number)=(%s,%s,%s,%s)""",
                    (*scope, number),
                ).fetchone()[0]
            expected.insert(0, (number, submitted))
            row = queue_row()
            assert row.uploaded_at == submitted
            assert [
                (batch.batch_number, batch.uploaded_at) for batch in row.upload_batches
            ] == expected
            model_row = next(
                row
                for row in model_episodes(packages.repository, *scope)
                if row.task_id == task.task_id
            )
            assert model_row.uploads == row.upload_batches
