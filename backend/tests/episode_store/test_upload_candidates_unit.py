from contextlib import contextmanager

from hc_data_platform.episode_store.upload_candidates import (
    ADMISSIONS,
    ADMITTED_UPLOADS,
    UploadExportFilter,
    _parse_candidate_cursor,
    admitted_upload_batches,
    candidates,
)


def test_parse_candidate_cursor_handles_composite_and_legacy_values():
    assert _parse_candidate_cursor(None) == (None, None)
    assert _parse_candidate_cursor("891:dv_abc") == (891, "dv_abc")
    assert _parse_candidate_cursor("0:dv_xyz") == (0, "dv_xyz")
    assert _parse_candidate_cursor("891:dv:with:colons") == (891, "dv:with:colons")
    assert _parse_candidate_cursor("dv_legacy_sha256") == (None, "dv_legacy_sha256")
    assert _parse_candidate_cursor("not_an_int:dv_x") == (None, "not_an_int:dv_x")


def test_admissions_deduplicates_and_orders_latest_batch_desc():
    assert "r.superseded_by_processing_id IS NULL" in ADMISSIONS
    assert "DISTINCT ON (dedup_key)" in ADMISSIONS
    assert "concat_ws('|', 'mcap', m.raw_source_id, coalesce(m.source_path, '')," in ADMISSIONS
    assert "p.episode_id, p.data_ref->'identity'->>'dataset_id'" in ADMISSIONS
    assert "dedup_key" not in ADMITTED_UPLOADS
    assert "superseded_by_processing_id IS NULL" not in ADMITTED_UPLOADS
    assert "dedup_key" not in admitted_upload_batches()


class _FakeCursor:
    def __init__(self, rows):
        self.rows = rows
        self.queries = []
        self._result = []

    def execute(self, sql, params):
        self.queries.append((sql, params))
        if "FROM filtered" in sql:
            self._result = self.rows
        else:
            self._result = []

    def fetchall(self):
        return self._result


class _FakeRepo:
    def __init__(self, cursor):
        self.cursor = cursor

    @contextmanager
    def transaction(self):
        yield self.cursor


def _ref(dv: str, dataset_id: str = "ds1"):
    return {
        "data_version_id": dv,
        "version": 1,
        "content_hash": "a" * 64,
        "storage_format": "lerobot_v3",
        "schema_snapshot_id": "schema_1",
        "package_prefix": f"episodes/{dv}",
        "frame_count": 100,
        "identity": {
            "organization_id": "01",
            "project_id": "01",
            "region_code": "global",
            "dataset_id": dataset_id,
            "episode_id": "ep1",
            "rollout_id": "ro1",
        },
    }


def test_candidates_emits_descending_order_and_composite_next_after():
    rows = [
        (3, _ref("dv_newest"), [891], 891),
        (3, _ref("dv_mid"), [890], 890),
        (3, _ref("dv_oldest"), [311], 311),
    ]
    cursor = _FakeCursor(rows)
    repo = _FakeRepo(cursor)
    page = candidates(
        repo,
        ("01", "01", "global"),
        UploadExportFilter(stage="qc_passed"),
        after="900:dv_prev",
        limit=2,
    )
    assert page.total == 3
    assert [item.data.data_version_id for item in page.items] == ["dv_newest", "dv_mid"]
    assert page.next_after == "890:dv_mid"
    sql, params = cursor.queries[0]
    assert "ORDER BY latest_batch DESC, data_version_id DESC" in sql
    assert params["after_batch"] == 900
    assert params["after_id"] == "dv_prev"
