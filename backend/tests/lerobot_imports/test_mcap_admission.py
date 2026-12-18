import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import psycopg
import pytest

from hc_data_platform.continuous_recordings.models import RecordingScope
from hc_data_platform.lerobot_imports.mcap_admission import existing_recording, verified_original
from tests.continuous_recordings.test_content_duplicates import register


def test_unknown_oss_digest_is_read_without_a_copy_or_receipt():
    body = b"the same recording at a different path"
    calls = []

    def chunks(key):
        calls.append(key)
        yield body[:8]
        yield body[8:]

    entry = dict(
        path="renamed.mcap",
        object_key="moved/object",
        size=len(body),
        source_etag="v1",
        sha256=None,
        verification_key="unused/receipt",
    )
    store = SimpleNamespace(
        head=lambda key: None
        if key == entry["verification_key"]
        else SimpleNamespace(size=len(body), etag="v1"),
        read_chunks=chunks,
    )
    result = verified_original(store, entry, lambda: None)
    assert result["sha256"] == hashlib.sha256(body).hexdigest()
    assert calls == [entry["object_key"]]


@pytest.mark.integration
def test_concurrent_duplicate_sees_registration_before_conversion():
    dsn = os.environ.get("HC_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("HC_TEST_POSTGRES_DSN is not set")
    scope = RecordingScope(
        organization_id="org-" + uuid4().hex, project_id="project", region_code="global"
    )
    tenant = (scope.organization_id, scope.project_id, scope.region_code)
    body = b"identical bytes"
    original = dict(path="recording.mcap", sha256=hashlib.sha256(body).hexdigest())
    waiting = Event()
    with psycopg.connect(dsn) as setup:
        setup.execute(
            "INSERT INTO registry.organization_projects (organization_id,project_id,display_name) "
            "VALUES (%s,%s,'test')",
            tenant[:2],
        )

    def second():
        with psycopg.connect(dsn) as lock:
            return existing_recording(
                lock, tenant, "different-raw", dict(original, path="renamed.mcap"), waiting.set
            )

    with ThreadPoolExecutor(max_workers=1) as pool, psycopg.connect(dsn) as first:
        assert existing_recording(first, tenant, "raw", original, lambda: None) is None
        future = pool.submit(second)
        try:
            assert waiting.wait(5)
            with psycopg.connect(dsn) as writer, writer.cursor() as cursor:
                winner = register(cursor, scope, body)
        finally:
            first.commit()
        assert future.result(timeout=5) == winner["recording_id"]


def test_admission_and_recording_quality_share_unified_lock_key_and_active_lookup(monkeypatch):
    from hc_data_platform.continuous_recordings import content_duplicates as cd

    monkeypatch.setattr(cd, "sleep", lambda _: None)
    scope_tuple = ("org-1", "proj-1", "cn-north")
    sha256 = "e" * 64
    expected_key = cd.original_mcap_lock_key(scope_tuple, sha256)
    assert expected_key.startswith("original-mcap-content:")

    class FakeResult:
        def __init__(self, row):
            self._row = row

        def fetchone(self):
            return self._row

    class FakeLockDb:
        def __init__(self):
            self.queries = []
            self.try_calls = 0

        def execute(self, sql, params=()):
            self.queries.append((sql, params))
            if "pg_try_advisory_xact_lock" in sql:
                self.try_calls += 1
                return FakeResult((self.try_calls >= 2,))
            if "pg_advisory_xact_lock" in sql:
                return FakeResult((None,))
            if "SELECT expected_sha256 FROM ingest.recording_upload_assets" in sql:
                return FakeResult((sha256,))
            if "JOIN ingest.continuous_recordings" in sql:
                return FakeResult(("rec-winner",))
            return FakeResult(None)

    checkpoints = []
    admission_db = FakeLockDb()
    owner = existing_recording(
        admission_db,
        scope_tuple,
        "raw-2",
        {"path": "b.mcap", "sha256": sha256},
        lambda: checkpoints.append("tick"),
    )
    assert owner == "rec-winner"
    assert checkpoints == ["tick"]
    admission_lock_calls = [
        p for sql, p in admission_db.queries if "pg_try_advisory_xact_lock" in sql
    ]
    assert admission_lock_calls == [(expected_key,), (expected_key,)]

    recording_db = FakeLockDb()
    recording = SimpleNamespace(
        recording_upload_id="upload-2",
        recording_id="rec-2",
        scope=RecordingScope(
            organization_id="org-1", project_id="proj-1", region_code="cn-north"
        ),
    )
    document = {"status": "PASS", "finding_codes": [], "scan_fingerprint": "fp"}
    cd.check_original_mcap(recording_db, recording, document)
    recording_lock_calls = [p for sql, p in recording_db.queries if "pg_advisory_xact_lock" in sql]
    assert recording_lock_calls == [(expected_key,)]
    assert document["status"] == "REJECT"
    assert document["finding_codes"] == ["MCAP_DUPLICATE_RECORDING"]
    assert document["duplicate_of_recording_id"] == "rec-winner"
    assert document["original_mcap_sha256"] == sha256
    assert "scan_fingerprint" not in document

    active_sqls = [
        sql
        for sql, _ in admission_db.queries + recording_db.queries
        if "JOIN ingest.continuous_recordings" in sql
    ]
    assert len(active_sqls) == 2
    assert all("r.superseded_by_processing_id IS NULL" in sql for sql in active_sqls)
    assert all("d.duplicate_of IS NOT NULL" in sql for sql in active_sqls)
