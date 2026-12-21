from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from hc_data_platform.continuous_recordings.presentation import (
    decoded_filename,
    decoded_source_name,
    recording_filename,
)


@pytest.mark.parametrize(
    "source",
    [
        "source/original/raw.mcap",
        "recording-ebb4d87bf9e95de78177e505e748156e.mcap",
        "8b0f915d-12a4-4537-8230-6945eae735a4_recording.mcap",
    ],
)
def test_machine_names_use_task_number_and_capture_time(source):
    recording = SimpleNamespace(
        capture_started_at=datetime(2026, 10, 16, 5, 21, 44, 463582, timezone.utc)
    )
    assert recording_filename(recording, "00000012", source) == "T12_20261016_132144_463.mcap"


def test_readable_original_filename_is_decoded_and_preserved():
    recording = SimpleNamespace(capture_started_at=datetime.now(timezone.utc))
    source = "folder/%E6%8A%93%E5%8F%96%E6%B5%8B%E8%AF%95%20A.mcap"
    assert recording_filename(recording, "00000012", source) == "抓取测试 A.mcap"
    assert decoded_filename(r"C:\recordings\抓取测试.mcap") == "抓取测试.mcap"
    assert decoded_filename("folder/%2E%2E%2Fsafe%0A.mcap") == "safe.mcap"


def test_unknown_task_does_not_fabricate_a_task_number_or_file_format():
    recording = SimpleNamespace(capture_started_at=datetime(2026, 10, 16, tzinfo=timezone.utc))
    assert recording_filename(recording, None, None) == "recording_20261016_080000_000"


def test_decoded_source_name_preserves_bundle_directory_for_generic_raw_mcap():
    assert (
        decoded_source_name("capture_bundle/teleop_20261203_161715/raw.mcap")
        == "teleop_20261203_161715/raw.mcap"
    )
    assert decoded_source_name("mcap/teleop_20261118_091410.mcap") == "teleop_20261118_091410.mcap"
    assert decoded_source_name("source/original/raw.mcap") == "raw.mcap"
    assert decoded_source_name("folder/%2E%2E%2Fsafe%0A.mcap") == "safe.mcap"


def test_postgres_list_presented_reuses_one_connection_and_presents_only_page_items() -> None:
    from datetime import datetime, timezone

    from hc_data_platform.continuous_recordings.models import (
        ContinuousRecording,
        RecordingScope,
    )
    from hc_data_platform.continuous_recordings.repository import (
        PostgresContinuousRecordingRepository,
    )

    scope = RecordingScope(organization_id="org-a", project_id="project-a", region_code="cn-hz")
    rec_1 = ContinuousRecording(
        recording_id="rec-01",
        upload_session_id="11111111-1111-4111-8111-111111111111",
        scope=scope,
        rollout_id="rollout-01",
        data_package_id="pkg-01",
        collection_task_id="task-1",
        collection_job_id="job-1",
        robot_id="robot-1",
        device_id="device-1",
        capture_started_at=datetime(2026, 10, 16, 1, 0, tzinfo=timezone.utc),
        capture_ended_at=datetime(2026, 10, 16, 1, 5, tzinfo=timezone.utc),
        duration_ns=300_000_000_000,
        source_sha256="a" * 64,
        manifest_fingerprint="b" * 64,
        etag='"v1"',
        created_at=datetime(2026, 10, 16, 1, 5, tzinfo=timezone.utc),
    )
    rec_json = rec_1.model_dump(mode="json")

    connect_calls = 0
    executed: list[tuple[str, tuple[object, ...]]] = []

    class _Cursor:
        def __enter__(self) -> object:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def execute(self, query: str, params: tuple[object, ...] = ()) -> None:
            executed.append((query, params))

        def fetchall(self) -> list[tuple[object, ...]]:
            if len(executed) == 1:
                return [(rec_json, 12)]
            return [("rec-01", "00000012", "Arm-01", "folder/demo.mcap", "抓杯", "Task", None)]

    class _Conn:
        def cursor(self) -> _Cursor:
            return _Cursor()

        def close(self) -> None:
            return None

    def factory() -> _Conn:
        nonlocal connect_calls
        connect_calls += 1
        return _Conn()

    repo = PostgresContinuousRecordingRepository(factory)
    items, total = repo.list_presented(
        scope,
        allowed_tasks=frozenset({"task-1"}),
        collection_task_id="task-1",
        q="demo_01",
        limit=1,
        offset=2,
    )

    assert connect_calls == 1
    assert total == 12
    assert len(items) == 1
    assert items[0].recording_id == "rec-01"
    assert items[0].task_code == "00000012"
    assert items[0].robot_name == "Arm-01"
    assert items[0].file_name == "demo.mcap"
    assert len(executed) == 2
    list_sql, list_params = executed[0]
    pres_sql, pres_params = executed[1]
    assert "COUNT(*) OVER() AS total_count" in list_sql
    assert "ESCAPE '!'" in list_sql
    assert "ESCAPE ''" not in list_sql
    assert list_params.count("%demo!_01%") == 10
    assert "LIMIT %s" in list_sql and "OFFSET %s" in list_sql
    assert list_params[-2:] == (1, 2)
    assert "LEFT JOIN LATERAL" in pres_sql
    assert "r.ingest_mode='WHOLE_RECORDING'" in pres_sql
    assert "recording_document" not in pres_sql
    assert "right(lower(a.asset_path), 5) = '.mcap'" in pres_sql
    assert "(left(a.asset_path, 16) = 'source/original/') DESC" in pres_sql
    assert pres_params[-1] == ["rec-01"]


def test_service_list_filters_paginates_and_preserves_default_contract() -> None:
    from hc_data_platform.continuous_recordings.models import RecordingStatus
    from tests.continuous_recordings.test_continuous_recordings import (
        _auth,
        _committed_services,
        _register,
    )

    service, _, _, session_id_1 = _committed_services()
    first = _register(service, session_id_1).data
    service_2, _, _, session_id_2 = _committed_services()
    # Register second recording in the same repository
    second = service._repository.create(
        first.model_copy(
            update={
                "recording_id": "rec-second",
                "recording_upload_id": "22222222-2222-4222-8222-222222222222",
                "rollout_id": "rollout-second",
                "data_package_id": "pkg-second",
                "collection_task_id": "task-2",
                "status": RecordingStatus.READY_FOR_SLICING,
            }
        ),
        actor_id="operator-a",
        request_id="req-second",
    )
    del service_2, session_id_2

    default_page = service.list(
        auth=_auth(),
        organization_id="org-a",
        project_id="project-a",
        region_code="cn-hz",
    )
    assert default_page.total == 2
    assert {item.recording_id for item in default_page.items} == {
        first.recording_id,
        second.recording_id,
    }

    filtered = service.list(
        auth=_auth(),
        organization_id="org-a",
        project_id="project-a",
        region_code="cn-hz",
        status=RecordingStatus.READY_FOR_SLICING,
        collection_task_id="task-2",
        q="pkg-second",
        limit=1,
        offset=0,
    )
    assert filtered.total == 1
    assert [item.recording_id for item in filtered.items] == ["rec-second"]



def test_current_episode_qc_uses_stored_rechecked_report_id_without_report_document() -> None:
    from hc_data_platform.continuous_recordings.current_qc import CURRENT_EPISODE_QC

    assert "report.rechecked_report_id=p.qc_report_id" in CURRENT_EPISODE_QC
    assert "report_document" not in CURRENT_EPISODE_QC
