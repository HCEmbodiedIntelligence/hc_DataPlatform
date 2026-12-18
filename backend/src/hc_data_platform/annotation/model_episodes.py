"""Selectable annotation work with exact upload lineage and current draft tags."""

from typing import Literal

from pydantic import BaseModel

from hc_data_platform.continuous_recordings.presentation import (
    decoded_source_name,
    duration_seconds_from_ns,
    readable_source_display_name,
)
from hc_data_platform.dataset_registry.display_labels import annotation_task_label
from hc_data_platform.episode_store.upload_candidates import admitted_upload_batches

from .internal.queue_sql import QUEUE_TASKS
from .models import ModelEpisodeUpload
from .task_labels import SCHEME_TAG_NAMES_SQL


class ModelEpisode(BaseModel):
    task_id: str
    label: str
    episode_id: str
    collection_task_id: str | None
    collection_task_code: str | None
    collection_task_name: str | None = None
    source_file_name: str | None = None
    source_display_name: str | None = None
    duration_sec: float | None = None
    status: Literal["DRAFT", "NEEDS_REVISION"]
    assignee_id: str | None
    tag_count: int
    allowed_tags: tuple[str, ...]
    uploads: tuple[ModelEpisodeUpload, ...]


_QUEUE = QUEUE_TASKS.format(
    columns="a.task_id,a.project_id,a.region_code,a.dataset_id,a.data_ref,a.status,"
    "a.assignee_id,a.current_revision,a.updated_at",
    predicate="a.project_id=%(project)s AND a.region_code=%(region)s AND a.data_ref IS NOT NULL "
    "AND a.status IN ('DRAFT','NEEDS_REVISION')",
)
_LABELS = SCHEME_TAG_NAMES_SQL.format(
    project="q.project_id",
    region="q.region_code",
    dataset="q.dataset_id",
    version="q.data_ref->>'data_version_id'",
)
_EPISODES = (
    admitted_upload_batches()
    + f"""
, queue AS ({_QUEUE})
SELECT q.task_id,q.data_ref #>> '{{identity,episode_id}}',q.queue_ordinal,q.queue_task_code,
       q.queue_task_name,q.collection_task_id,q.status,q.assignee_id,coalesce(jsonb_array_length(r.tags),0),
       labels.names,u.upload_batches,q.queue_source_path,q.queue_storage_prefix,
       q.queue_duration_ns,q.queue_capture_started_at,q.queue_capture_ended_at
FROM queue q
LEFT JOIN uploads u ON u.data_ref=q.data_ref
LEFT JOIN annotation.annotation_revisions r ON r.task_id=q.task_id AND r.revision=q.current_revision
LEFT JOIN LATERAL ({_LABELS}) labels ON true
ORDER BY q.updated_at DESC,q.task_id
"""
)


def model_episodes(repository, organization, project, region):
    with repository.transaction() as cursor:
        cursor.execute(_EPISODES, dict(org=organization, project=project, region=region))
        items = []
        for (
            task, episode, ordinal, code, task_name, collection, status, assignee,
            count, names, uploads, source_path, storage_prefix, duration_ns, started_at, ended_at
        ) in cursor.fetchall():
            source_file_name = decoded_source_name(source_path)
            source_display_name = readable_source_display_name(
                source_path, storage_prefix=storage_prefix, capture_started_at=started_at
            )
            label_source = source_display_name or source_file_name
            items.append(
                ModelEpisode(
                    task_id=task,
                    episode_id=episode,
                    label=(
                        annotation_task_label(ordinal, code, label_source)
                        if ordinal is not None or label_source is not None
                        else episode
                    ),
                    collection_task_id=collection,
                    collection_task_code=code,
                    collection_task_name=task_name,
                    source_file_name=source_file_name,
                    source_display_name=source_display_name,
                    duration_sec=duration_seconds_from_ns(
                        duration_ns, started_at=started_at, ended_at=ended_at
                    ),
                    status=status,
                    assignee_id=assignee,
                    tag_count=count,
                    allowed_tags=names or (),
                    uploads=uploads or (),
                )
            )
        return items
