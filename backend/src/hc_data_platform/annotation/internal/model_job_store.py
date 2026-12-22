"""PostgreSQL persistence helpers for background model pre-annotation batch jobs."""

from __future__ import annotations

import copy
import logging
import threading
from typing import Any

from psycopg.types.json import Jsonb

from hc_data_platform.security.auth import AuthContext

logger = logging.getLogger(__name__)


def serialize_auth_context(auth: Any) -> dict[str, Any]:
    """Convert an AuthContext (or lightweight test double) into JSON-safe fields."""
    return {
        "subject_id": str(getattr(auth, "subject_id", "unknown")),
        "project_ids": sorted(getattr(auth, "project_ids", ())),
        "region_codes": sorted(getattr(auth, "region_codes", ())),
        "capabilities": sorted(getattr(auth, "capabilities", ())),
        "service_identity": bool(getattr(auth, "service_identity", False)),
        "capability_revision": int(getattr(auth, "capability_revision", 0)),
        "scope_pairs": [
            [p, r]
            for p, r in sorted(
                getattr(auth, "scope_pairs", ()),
                key=lambda x: (x[0], "" if x[1] is None else x[1]),
            )
        ],
        "scoped_capabilities": [
            [p, c] for p, c in sorted(getattr(auth, "scoped_capabilities", ()))
        ],
        "organization_ids": sorted(getattr(auth, "organization_ids", ())),
        "organization_scope_triples": [
            [o, p, r]
            for o, p, r in sorted(
                getattr(auth, "organization_scope_triples", ()),
                key=lambda x: (x[0], x[1], "" if x[2] is None else x[2]),
            )
        ],
        "organization_scoped_capabilities": [
            [o, p, c] for o, p, c in sorted(getattr(auth, "organization_scoped_capabilities", ()))
        ],
        "managed_organization_ids": sorted(getattr(auth, "managed_organization_ids", ())),
    }


def deserialize_auth_context(data: dict[str, Any]) -> AuthContext:
    """Rebuild an AuthContext from its persisted JSON snapshot."""
    return AuthContext(
        subject_id=str(data["subject_id"]),
        project_ids=frozenset(data.get("project_ids") or ()),
        region_codes=frozenset(data.get("region_codes") or ()),
        capabilities=frozenset(data.get("capabilities") or ()),
        service_identity=bool(data.get("service_identity", False)),
        capability_revision=int(data.get("capability_revision", 0)),
        scope_pairs=frozenset((pair[0], pair[1]) for pair in (data.get("scope_pairs") or ())),
        scoped_capabilities=frozenset(
            (pair[0], pair[1]) for pair in (data.get("scoped_capabilities") or ())
        ),
        organization_ids=frozenset(data.get("organization_ids") or ()),
        organization_scope_triples=frozenset(
            (t[0], t[1], t[2]) for t in (data.get("organization_scope_triples") or ())
        ),
        organization_scoped_capabilities=frozenset(
            (t[0], t[1], t[2]) for t in (data.get("organization_scoped_capabilities") or ())
        ),
        managed_organization_ids=frozenset(data.get("managed_organization_ids") or ()),
    )


def snapshot_job_for_db(job: dict[str, Any]) -> dict[str, Any]:
    """Create an immutable JSON-ready snapshot of an in-memory job dict."""
    guide = job.get("guide")
    guide_payload = (
        guide.model_dump() if guide is not None and hasattr(guide, "model_dump") else None
    )
    scheme_tags = job.get("scheme_tags")
    organization_id, project_id, region_code = job["scope"]
    return {
        "job_id": job["job_id"],
        "organization_id": organization_id,
        "project_id": project_id,
        "region_code": region_code,
        "created_at": float(job["created_at"]),
        "updated_at": float(job.get("updated_at", job["created_at"])),
        "method": job["method"],
        "guide_name": job.get("guide_name"),
        "guide_revision": job.get("guide_revision"),
        "guide_payload": guide_payload,
        "tag_scheme": job.get("tag_scheme"),
        "scheme_tags": list(scheme_tags) if scheme_tags is not None else None,
        "cancelled": bool(job.get("cancelled", False)),
        "auth_snapshot": copy.deepcopy(job.get("auth_snapshot") or {}),
        "items": copy.deepcopy(job["items"]),
    }


def persist_job(repo: Any, snapshot: dict[str, Any]) -> None:
    """Upsert a job snapshot into annotation.model_annotation_jobs."""
    if repo is None:
        return
    with repo.transaction() as cursor:
        cursor.execute(
            """INSERT INTO annotation.model_annotation_jobs (
                job_id, organization_id, project_id, region_code,
                created_at, updated_at, method,
                guide_name, guide_revision, guide_payload,
                tag_scheme, scheme_tags, cancelled,
                auth_snapshot, items
            ) VALUES (
                %s, %s, %s, %s,
                %s, %s, %s,
                %s, %s, %s,
                %s, %s, %s,
                %s, %s
            )
            ON CONFLICT (job_id) DO UPDATE SET
                updated_at = EXCLUDED.updated_at,
                method = EXCLUDED.method,
                guide_name = EXCLUDED.guide_name,
                guide_revision = EXCLUDED.guide_revision,
                guide_payload = EXCLUDED.guide_payload,
                tag_scheme = EXCLUDED.tag_scheme,
                scheme_tags = EXCLUDED.scheme_tags,
                cancelled = EXCLUDED.cancelled,
                auth_snapshot = EXCLUDED.auth_snapshot,
                items = EXCLUDED.items""",
            (
                snapshot["job_id"],
                snapshot["organization_id"],
                snapshot["project_id"],
                snapshot["region_code"],
                snapshot["created_at"],
                snapshot["updated_at"],
                snapshot["method"],
                snapshot["guide_name"],
                snapshot["guide_revision"],
                Jsonb(snapshot["guide_payload"]) if snapshot["guide_payload"] is not None else None,
                snapshot["tag_scheme"],
                Jsonb(snapshot["scheme_tags"]) if snapshot["scheme_tags"] is not None else None,
                snapshot["cancelled"],
                Jsonb(snapshot["auth_snapshot"]),
                Jsonb(snapshot["items"]),
            ),
        )


def persist_job_locked(repo: Any, job_lock: threading.Lock, job: dict[str, Any]) -> None:
    """Persist a job safely without holding the global job_lock during DB I/O."""
    if repo is None:
        return
    p_lock = job.get("persist_lock")
    if p_lock is None:
        p_lock = threading.Lock()
        job["persist_lock"] = p_lock
    try:
        with p_lock:
            with job_lock:
                snapshot = snapshot_job_for_db(job)
            persist_job(repo, snapshot)
    except Exception:
        logger.warning(
            "Failed to persist model annotation job %s",
            job.get("job_id"),
            exc_info=True,
        )


_SELECT_COLUMNS = """
    job_id, organization_id, project_id, region_code,
    created_at, updated_at, method,
    guide_name, guide_revision, guide_payload,
    tag_scheme, scheme_tags, cancelled,
    auth_snapshot, items
"""


def _row_to_job(row: tuple[Any, ...], guide_model: type[Any]) -> dict[str, Any]:
    (
        job_id,
        organization_id,
        project_id,
        region_code,
        created_at,
        updated_at,
        method,
        guide_name,
        guide_revision,
        guide_payload,
        tag_scheme,
        scheme_tags,
        cancelled,
        auth_snapshot,
        items,
    ) = row
    guide = guide_model.model_validate(guide_payload) if guide_payload is not None else None
    cancel_event = threading.Event()
    if cancelled:
        cancel_event.set()
    return {
        "job_id": job_id,
        "scope": (organization_id, project_id, region_code),
        "created_at": float(created_at),
        "updated_at": float(updated_at),
        "method": method,
        "guide_name": guide_name,
        "guide_revision": guide_revision,
        "guide": guide,
        "scheme_tags": tuple(scheme_tags) if scheme_tags is not None else None,
        "tag_scheme": tag_scheme,
        "cancelled": bool(cancelled),
        "cancel_event": cancel_event,
        "persist_lock": threading.Lock(),
        "auth_snapshot": copy.deepcopy(auth_snapshot or {}),
        "items": copy.deepcopy(items or {}),
    }


def load_scope_jobs(
    repo: Any,
    scope: tuple[str, str, str],
    guide_model: type[Any],
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Load recent persisted jobs for a single (organization, project, region) scope."""
    if repo is None:
        return []
    organization_id, project_id, region_code = scope
    with repo.transaction() as cursor:
        cursor.execute(
            f"""SELECT {_SELECT_COLUMNS}
            FROM annotation.model_annotation_jobs
            WHERE organization_id = %s AND project_id = %s AND region_code = %s
            ORDER BY updated_at DESC
            LIMIT %s""",
            (organization_id, project_id, region_code, limit),
        )
        rows = cursor.fetchall()
    return [_row_to_job(row, guide_model) for row in rows]


def load_job_by_id(
    repo: Any,
    scope: tuple[str, str, str],
    job_id: str,
    guide_model: type[Any],
) -> dict[str, Any] | None:
    """Load a single persisted job by id within its tenant scope."""
    if repo is None:
        return None
    organization_id, project_id, region_code = scope
    with repo.transaction() as cursor:
        cursor.execute(
            f"""SELECT {_SELECT_COLUMNS}
            FROM annotation.model_annotation_jobs
            WHERE job_id = %s AND organization_id = %s AND project_id = %s AND region_code = %s""",
            (job_id, organization_id, project_id, region_code),
        )
        row = cursor.fetchone()
    return _row_to_job(row, guide_model) if row else None


def load_unfinished_jobs_all_scopes(
    repo: Any,
    guide_model: type[Any],
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Load unfinished (queued/running, non-cancelled) jobs for startup recovery."""
    if repo is None:
        return []
    with repo.transaction() as cursor:
        cursor.execute(
            f"""SELECT {_SELECT_COLUMNS}
            FROM annotation.model_annotation_jobs
            WHERE NOT cancelled
              AND EXISTS (
                  SELECT 1 FROM jsonb_each(items) AS kv
                  WHERE kv.value->>'status' IN ('queued', 'running')
              )
            ORDER BY created_at ASC
            LIMIT %s""",
            (limit,),
        )
        rows = cursor.fetchall()
    return [_row_to_job(row, guide_model) for row in rows]
