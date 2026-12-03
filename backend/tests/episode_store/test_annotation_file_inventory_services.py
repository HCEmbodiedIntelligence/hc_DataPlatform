"""Verify storage catalog registration against the revision-file service and real object store."""

import pytest

from hc_data_platform.storage.inventory import PostgresStorageInventoryCatalog
from tests.episode_store.test_annotation_revision_files_services import drain, files  # noqa: F401
from tests.episode_store.test_commit_services import scoped


@pytest.mark.integration
def test_inventory_tracks_only_physical_annotation_objects(files):  # noqa: F811
    source, task, service, auth = files

    def physical():
        with service.repository.transaction() as cursor:
            entries = PostgresStorageInventoryCatalog._package_entries(cursor, source.identity.project_id)
        prefix = f"annotation-file:{task.task_id}:"
        return [(e.object_key, e.expected_bytes) for e in entries if e.identity.startswith(prefix)]

    with scoped(source):
        drain(source, service)
        current = service.download(task.task_id, auth, current=True, allow_unreviewed=True)
        assert physical() == [(current.object_key, None)]
        frozen = service.download(task.task_id, auth, revision=1, allow_unreviewed=True, freeze=True)
        assert frozen.object_key != current.object_key
        assert sorted(physical()) == sorted([(current.object_key, None), (frozen.object_key, len(frozen.content))])
