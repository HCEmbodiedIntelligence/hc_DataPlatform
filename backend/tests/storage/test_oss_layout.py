import pytest

from hc_data_platform.storage.oss_layout import PostgresOssPrefixAliases, compact_alias
from hc_data_platform.storage.oss_prefix import PrefixedOssBucket

from .test_oss_prefix import Bucket


class Aliases(PostgresOssPrefixAliases):
    def __init__(self):
        self.rows = {}
        self._known = {}

    def all(self):
        self._known = dict(self.rows)
        return self._known

    def register(self, logical, physical):
        if any(p == physical and l != logical for l, p in self.rows.items()):
            raise ValueError("physical prefix already belongs to another logical owner")
        self.rows[logical] = physical


def episode(scope="id-org"):
    return (
        f"episodes/{scope}/id-project/id-global/id-date/id-robot/id-task/id-episode/id-dv_"
        + "a" * 64
    )


def test_compact_writes_keep_logical_manifests_and_signed_reads_compatible():
    native, aliases = Bucket(), Aliases()
    scoped = PrefixedOssBucket(native, "hc_dataplatform", key_layout=aliases)
    key = episode() + "/meta/info.json"
    scoped.put_object(key, b"unchanged manifest")
    short = "episodes/dv_" + "a" * 64 + "/meta/info.json"
    assert native.objects["hc_dataplatform/" + short] == b"unchanged manifest"
    assert scoped.get_object(key) == b"unchanged manifest"
    assert scoped.get_object("oss://test-bucket/hc_dataplatform/" + key) == b"unchanged manifest"
    assert "/hc_dataplatform/" + short + "?" in scoped.sign_url("GET", key, 60)
    assert [o.key for o in scoped.list_objects_v2(prefix=episode() + "/meta/").object_list] == [key]
    assert [o.key for o in scoped.list_objects_v2(prefix="episodes/id-org/").object_list] == [key]
    assert scoped.list_objects_v2(prefix="episodes/another-org/").object_list == []
    scoped.copy_object("test-bucket", key, episode() + "/copy.json")
    assert scoped.get_object(episode() + "/copy.json") == b"unchanged manifest"
    scoped.delete_object(key)
    assert "hc_dataplatform/" + short not in native.objects
    assert native.objects["elsewhere/file"] == b"private"


def test_legacy_reads_do_not_register_or_relocate_objects():
    native, aliases = Bucket(), Aliases()
    key = episode() + "/old.json"
    native.objects["hc_dataplatform/" + key] = b"legacy"
    scoped = PrefixedOssBucket(native, "hc_dataplatform", key_layout=aliases)
    assert scoped.get_object(key) == b"legacy"
    assert not aliases.rows
    assert scoped.get_object("raw/a") == b"sample"
    with pytest.raises(ValueError):
        scoped.put_object("../escape", b"bad")


def test_prefix_collision_fails_before_overwriting_a_different_owner():
    native, aliases = Bucket(), Aliases()
    scoped = PrefixedOssBucket(native, "hc_dataplatform", key_layout=aliases)
    scoped.put_object(episode() + "/data", b"first")
    with pytest.raises(ValueError):
        scoped.put_object(episode("id-another-org") + "/data", b"other")
    assert scoped.get_object(episode() + "/data") == b"first"


def test_short_layout_retains_full_version_identity_and_package_relative_paths():
    long = episode()
    assert compact_alias(long + "/data/chunk-000/file-000.parquet") == (
        long,
        "episodes/dv_" + "a" * 64,
    )
    key = "episode-deliveries/" + "a" * 64 + "/ed_" + "b" * 64 + "/" + "c" * 64 + ".zip"
    assert compact_alias(key) == (key, "episode-deliveries/ed_" + "b" * 64 + ".zip")
    assert compact_alias("oss-smoke/test/source.mcap") is None
    assert compact_alias("raw/a") is None


def test_derived_lerobot_import_compact_alias_and_readable_category():
    import hashlib

    from hc_data_platform.storage.oss.readable import CATEGORIES, group_key

    logical = "derived/lerobot-imports/id-org/ds-x1/batch-001/meta/info.json"
    group = "derived/lerobot-imports/id-org/ds-x1/batch-001"
    expected_short = "derived/" + hashlib.sha256(group.encode()).hexdigest()[:32]
    assert compact_alias(logical) == (group, expected_short)
    assert "derived" in CATEGORIES
    assert group_key(logical) == group


def test_oss_readable_episode_uses_bindings_before_commit_and_background_scope(monkeypatch):
    from hc_data_platform.storage.oss.readable import describe_group, scoped_group

    class FakeResult:
        def __init__(self, row):
            self._row = row

        def fetchone(self):
            return self._row

    class FakeDb:
        def __init__(self):
            self.queries = []

        def execute(self, sql, params=()):
            self.queries.append((sql, params))
            if "FROM episode_store.bindings" in sql:
                return FakeResult(("ds-x1", "rec-01:seg-02", 2))
            if "FROM episode_store.versions" in sql:
                return FakeResult(None)
            if "FROM ingest.mcap_processing_files" in sql or "FROM ingest.continuous_recordings" in sql:
                return FakeResult(("teleop_x1.mcap", "2026-08-28", 0))
            if "FROM collection_tasks.collection_tasks" in sql:
                return FakeResult(("007", "抓取任务"))
            return FakeResult(None)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    fake_db = FakeDb()
    group = (
        "episodes/id-org/id-proj/cn-beijing/20260828/robot-x1/task-1/ep-01/id-dv_"
        + "b" * 64
    )
    rendered = describe_group(fake_db, group)
    assert "片段版本-" not in rendered
    assert "版本2-" in rendered
    assert rendered.startswith("episodes/任务-7-抓取任务/")

    monkeypatch.setattr(
        "hc_data_platform.storage.oss.readable.psycopg_connection_factory",
        lambda _dsn: (lambda: fake_db),
    )
    # Background worker context has no project_id, yet scoped episode group resolves without RuntimeError.
    assert scoped_group("postgresql://unused", group) == rendered
    with pytest.raises(RuntimeError):
        scoped_group("postgresql://unused", "episodes/only-two")


def test_postgres_aliases_uses_pk_lookup_and_caches_all():
    executed = []

    class FakeConn:
        def __init__(self, store):
            self._store = store
            self._rows = []

        def cursor(self):
            return self

        def execute(self, sql, params=()):
            executed.append((sql, params))
            if "logical_prefix = ANY" in sql:
                wanted = set(params[2])
                self._rows = [(k, v) for k, v in self._store.items() if k in wanted]
                return self
            self._rows = list(self._store.items())
            return self

        def fetchall(self):
            return self._rows

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class StubAliases(PostgresOssPrefixAliases):
        def __init__(self, store):
            super().__init__("postgresql://unused", "test-bucket", "hc_root")
            self.store = store

        def _connect(self):
            return FakeConn(self.store)

    group = (
        "episodes/id-org/id-proj/cn-hz/20260828/robot-1/task-1/ep-1/id-dv_" + "a" * 64
    )
    aliases = StubAliases({
        "_layout/readable-directories-v1": "_layout/readable-directories-v1",
        group: "episodes/readable-task/rec/seg",
    })
    assert (
        aliases.physical(group + "/meta/info.json")
        == "episodes/readable-task/rec/seg/meta/info.json"
    )
    assert len(executed) == 1
    assert "logical_prefix = ANY" in executed[0][0]
    # Second call hits in-memory cache with zero SQL queries
    assert (
        aliases.physical(group + "/data/part.parquet")
        == "episodes/readable-task/rec/seg/data/part.parquet"
    )
    assert len(executed) == 1

    # all() caches within TTL
    first = aliases.all()
    second = aliases.all()
    assert first is second
    assert len(executed) == 2


def test_postgres_aliases_share_process_cache_across_instances_and_isolate_scopes() -> None:
    from hc_data_platform.storage.oss_layout import clear_prefix_alias_cache

    clear_prefix_alias_cache()
    executed = []

    class FakeConn:
        def __init__(self, store, inserts):
            self._store = store
            self._inserts = inserts
            self._rows = []

        def cursor(self):
            return self

        def execute(self, sql, params=()):
            executed.append((sql, params))
            if "INSERT INTO platform.object_store_prefix_aliases" in sql:
                bucket, root, logical, physical = params
                self._inserts[(bucket, root, logical)] = physical
                return self
            if "SELECT physical_prefix FROM platform.object_store_prefix_aliases" in sql:
                bucket, root, logical = params
                self._rows = [(self._inserts[(bucket, root, logical)],)]
                return self
            if "logical_prefix = ANY" in sql:
                wanted = set(params[2])
                self._rows = [(k, v) for k, v in self._store.items() if k in wanted]
                return self
            self._rows = list(self._store.items())
            return self

        def fetchone(self):
            return self._rows[0]

        def fetchall(self):
            return self._rows

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    inserts = {}
    group = "episodes/id-org/id-proj/cn-hz/20260828/robot-1/task-1/ep-1/id-dv_" + "c" * 64
    store_a = {group: "episodes/readable-task/rec/seg-shared"}
    store_other = {group: "episodes/other-bucket/rec/seg-other"}

    class StubSharedAliases(PostgresOssPrefixAliases):
        def __init__(self, bucket, store):
            super().__init__("postgresql://unused", bucket, "hc_root")
            self._store = store

        def _connect(self):
            return FakeConn(self._store, inserts)

    try:
        first_inst = StubSharedAliases("shared-bucket", store_a)
        second_inst = StubSharedAliases("shared-bucket", store_a)
        other_bucket_inst = StubSharedAliases("other-bucket", store_other)

        assert (
            first_inst.physical(group + "/meta/info.json")
            == "episodes/readable-task/rec/seg-shared/meta/info.json"
        )
        assert len(executed) == 1

        # Second instance with same (dsn, bucket, root_prefix) reuses shared cache (0 SQL).
        assert (
            second_inst.physical(group + "/data/part.parquet")
            == "episodes/readable-task/rec/seg-shared/data/part.parquet"
        )
        assert len(executed) == 1

        # Distinct bucket must stay isolated and hit DB once.
        assert (
            other_bucket_inst.physical(group + "/meta/info.json")
            == "episodes/other-bucket/rec/seg-other/meta/info.json"
        )
        assert len(executed) == 2

        # Registering via first_inst updates shared cache for second_inst immediately.
        raw_group = "raw/org/proj/1234567890abcdef1234567890abcdef"
        first_inst.register(raw_group, "raw/1234567890abcdef1234567890abcdef")
        queries_after_register = len(executed)
        assert (
            second_inst.physical(raw_group + "/clip.mcap")
            == "raw/1234567890abcdef1234567890abcdef/clip.mcap"
        )
        assert len(executed) == queries_after_register

        # all() warms process cache for second_inst within TTL.
        all_first = first_inst.all()
        queries_after_all = len(executed)
        all_second = second_inst.all()
        assert all_first is all_second
        assert len(executed) == queries_after_all

        # clear_prefix_alias_cache invalidates cleanly.
        clear_prefix_alias_cache()
        third_inst = StubSharedAliases("shared-bucket", store_a)
        assert (
            third_inst.physical(group + "/meta/info.json")
            == "episodes/readable-task/rec/seg-shared/meta/info.json"
        )
        assert len(executed) == queries_after_all + 1
    finally:
        clear_prefix_alias_cache()
