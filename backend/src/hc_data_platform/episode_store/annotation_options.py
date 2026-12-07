"""Read current approved segment choices for a batch of immutable Episodes."""

import json

from pydantic import BaseModel, Field, field_validator

from .delivery_repository import scope_key
from .errors import PackageConflict
from .models import DataVersionRef, FrozenModel
from .scope import assert_scope


class RequestAnnotationOptions(FrozenModel):
    data: tuple[DataVersionRef, ...] = Field(min_length=1, max_length=100)

    @field_validator("data")
    @classmethod
    def unique_versions(cls, refs):
        if len({ref.data_version_id for ref in refs}) != len(refs):
            raise ValueError("Duplicate data version in annotation selection")
        return refs


class ExportTagOption(BaseModel):
    annotation_id: str
    tag_id: str
    label: str | None = None
    start_step: int
    end_step: int


class ExportAnnotationTask(FrozenModel):
    task_id: str
    revision: int
    tags: tuple[ExportTagOption, ...]


class EpisodeAnnotationOptions(FrozenModel):
    data_version_id: str
    tasks: tuple[ExportAnnotationTask, ...]


def annotation_options(service, body, auth):
    service.authorize(auth)
    organization, project, region = scope_key()
    auth.require_capability("annotation_task.read", project, organization)
    for ref in body.data:
        assert_scope(ref.identity)

    with service.repository.transaction() as cursor:
        cursor.execute(
            """
            SELECT v.data_version_id, t.task_id, r.revision, r.tags
            FROM jsonb_array_elements(%s::jsonb) AS wanted(data)
            JOIN episode_store.versions v
              ON (v.organization_id,v.project_id,v.region_code)=(%s,%s,%s)
             AND v.data_version_id=wanted.data->>'data_version_id'
             AND v.status='COMMITTED' AND v.receipt_document->'data'=wanted.data
            LEFT JOIN annotation.annotation_tasks t
              ON (t.organization_id,t.project_id,t.region_code,t.dataset_id)=
                 (v.organization_id,v.project_id,v.region_code,v.dataset_id)
             AND t.rollout_id=wanted.data->'identity'->>'rollout_id'
             AND t.data_ref=wanted.data AND t.status='APPROVED'
             AND t.approved_revision=t.current_revision AND t.approved_review_id IS NOT NULL
            LEFT JOIN annotation.annotation_revisions r
              ON r.task_id=t.task_id AND r.revision=t.approved_revision AND r.data_ref=t.data_ref
            ORDER BY v.data_version_id, t.task_id
            """,
            (
                json.dumps([ref.model_dump(mode="json") for ref in body.data]),
                organization,
                project,
                region,
            ),
        )
        tasks_by_version = {}
        for version, task_id, revision, tags in cursor.fetchall():
            tasks = tasks_by_version.setdefault(version, [])
            if task_id is not None:
                if revision is None:
                    raise PackageConflict("approved annotation revision is missing")
                tasks.append(ExportAnnotationTask(task_id=task_id, revision=revision, tags=tags))

    if len(tasks_by_version) != len(body.data):
        raise PackageConflict("selected data differs from its committed reference")
    return [
        EpisodeAnnotationOptions(
            data_version_id=ref.data_version_id, tasks=tasks_by_version[ref.data_version_id]
        )
        for ref in body.data
    ]
