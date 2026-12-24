"""Collection freezing/archiving on the existing scoped Episode delivery outbox."""

import hashlib
import inspect
import io
import json
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context

from hc_data_platform.annotation.delivery_models import RequestAnnotationDelivery
from hc_data_platform.security import AuthContext, ScopeGuard

from .collection_delivery_models import (
    ApprovedExclusionSpan,
    CollectionDeliveryMember,
    CollectionDeliveryPlan,
)
from .collection_export import (
    CollectionSource,
    contract,
    preflight,
    selected_info,
)
from .collection_records import episode_records, record_document
from .delivery_inventory import inventory_document
from .delivery_repository import failure, scope_key
from .errors import PackageConflict
from .files import AuthorizedPackage
from .models import CommitReceipt, PackageManifest, canonical, digest
from .scope import assert_scope


def _resolve_robot_types(repository, organization_id: str, robot_ids: set[str]) -> dict[str, str]:
    ids = sorted(rid for rid in robot_ids if isinstance(rid, str) and rid and rid != "unknown")
    if not ids or repository is None:
        return {}
    tx = getattr(repository, "transaction", None)
    if not callable(tx):
        return {}
    cm = tx()
    if not hasattr(cm, "__enter__") or not hasattr(cm, "__exit__"):
        return {}
    with cm as cursor:
        cursor.execute(
            """
            SELECT r.robot_id,
                   COALESCE(
                       NULLIF(CASE WHEN BTRIM(m.model_code) ~ '^[0-9]+$' THEN '' ELSE BTRIM(m.model_code) END, ''),
                       NULLIF(BTRIM(m.display_name), ''),
                       NULLIF(BTRIM(r.display_name), ''),
                       NULLIF(BTRIM(h.snapshot->>'display_name'), '')
                   ) AS robot_type
            FROM robotics.robot_assets r
            LEFT JOIN registry.robot_model_versions v
              ON v.organization_id = r.organization_id AND v.version_id = r.robot_model_version_id
            LEFT JOIN registry.robot_models m
              ON m.organization_id = v.organization_id AND m.model_id = v.robot_model_id
            LEFT JOIN robotics.robot_history_anchors h
              ON h.organization_id = r.organization_id AND h.robot_id = r.robot_id
            WHERE r.organization_id = %s AND r.robot_id = ANY(%s)
            """,
            (organization_id, ids),
        )
        rows = cursor.fetchall()
    if not isinstance(rows, (list, tuple)):
        return {}
    return {
        robot_id: robot_type.strip()
        for row in rows
        if isinstance(row, (list, tuple)) and len(row) == 2
        for robot_id, robot_type in (row,)
        if isinstance(robot_id, str) and isinstance(robot_type, str) and robot_type.strip()
    }


def _resolve_task_metadata_for_versions(
    repository,
    scope: tuple[str, str, str],
    data_refs,
    *,
    preferred_lang: str = "en",
) -> dict[str, dict]:
    """Resolve owning collection task instruction/fingerprint/SKU quotas per data_version_id."""
    refs_by_version = {ref.data_version_id: ref for ref in data_refs}
    if not refs_by_version or repository is None:
        return {}
    tx = getattr(repository, "transaction", None)
    if not callable(tx):
        return {}
    cm = tx()
    if not hasattr(cm, "__enter__") or not hasattr(cm, "__exit__"):
        return {}
    import json as _json

    with cm as cursor:
        cursor.execute(
            """
            SELECT v.data_version_id,
                   t.collection_task_id,
                   t.task_code,
                   t.name,
                   t.description,
                   t.model_instruction_zh,
                   t.model_instruction_en,
                   t.target_json
            FROM episode_store.versions v
            LEFT JOIN LATERAL (
                SELECT ct.collection_task_id, ct.task_code, ct.name, ct.description,
                       ct.model_instruction_zh, ct.model_instruction_en, ct.target_json
                FROM collection_tasks.collection_tasks ct
                WHERE ct.organization_id = v.organization_id
                  AND ct.project_id = v.project_id
                  AND (
                      ct.collection_task_id = NULLIF(v.input_document->>'task_id', '')
                      OR (
                          NULLIF(v.input_document->>'task_id', '') IS NULL
                          AND ct.dataset_id = v.dataset_id
                      )
                  )
                ORDER BY (ct.collection_task_id = NULLIF(v.input_document->>'task_id', '')) DESC,
                         (ct.status = 'ACTIVE') DESC,
                         ct.updated_at DESC
                LIMIT 1
            ) t ON true
            WHERE v.organization_id = %s AND v.project_id = %s AND v.region_code = %s
              AND v.data_version_id = ANY(%s)
            """,
            (*scope, list(refs_by_version)),
        )
        rows = cursor.fetchall()
    if not isinstance(rows, (list, tuple)):
        return {}
    from hc_data_platform.collection_tasks.models import resolve_tasks_parquet_instruction

    result: dict[str, dict] = {}
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 8:
            continue
        vid, task_id, task_code, name, desc, instr_zh, instr_en, target_raw = row
        if task_id is None:
            continue
        target = _json.loads(target_raw) if isinstance(target_raw, str) else (target_raw or {})
        if not isinstance(target, dict):
            target = {}
        fp_raw = target.get("scene_fingerprint")
        fp = fp_raw.strip() if isinstance(fp_raw, str) and fp_raw.strip() else None
        quotas_raw = target.get("sku_quotas")
        sku_names = [
            str(item["sku"]).strip()
            for item in (quotas_raw if isinstance(quotas_raw, list) else ())
            if isinstance(item, dict) and str(item.get("sku") or "").strip()
        ]
        # Only emit an explicit override instruction when structured ZH/EN is set.
        has_structured_instr = bool(str(instr_en or "").strip() or str(instr_zh or "").strip())
        resolved_instr = (
            resolve_tasks_parquet_instruction(
                model_instruction_en=str(instr_en or ""),
                model_instruction_zh=str(instr_zh or ""),
                description=str(desc or ""),
                name=str(name or ""),
                preferred_lang="zh" if preferred_lang == "zh" else "en",
            )
            if has_structured_instr
            else None
        )
        result[str(vid)] = {
            "collection_task_id": str(task_id),
            "task_code": str(task_code) if task_code else None,
            "task_name": str(name or ""),
            "model_instruction_zh": str(instr_zh or "").strip(),
            "model_instruction_en": str(instr_en or "").strip(),
            "task_instruction": resolved_instr,
            "scene_fingerprint": fp,
            "sku_quotas": tuple(sku_names),
        }
    return result


def _resolve_episode_skus(
    repository,
    scope: tuple[str, str, str],
    data_refs,
    task_meta_by_version: dict[str, dict] | None = None,
) -> dict[str, str]:
    """Resolve deterministic SKU grouping key per data_version_id for stratified val split."""
    task_meta = task_meta_by_version or {}
    refs_by_version = {ref.data_version_id: ref for ref in data_refs}
    if not refs_by_version:
        return {}

    tags_by_version: dict[str, list[tuple[str, str]]] = {}
    file_names_by_version: dict[str, str] = {}
    tx = getattr(repository, "transaction", None) if repository is not None else None
    if callable(tx):
        cm = tx()
        if hasattr(cm, "__enter__") and hasattr(cm, "__exit__"):
            with cm as cursor:
                try:
                    cursor.execute(
                        """
                        SELECT t.data_ref->>'data_version_id', tg.tag_id, COALESCE(tg.label, '')
                        FROM annotation.annotation_tasks t
                        JOIN annotation.annotation_tags tg
                          ON tg.task_id = t.task_id
                         AND tg.revision = COALESCE(t.approved_revision, t.current_revision)
                        WHERE t.organization_id = %s AND t.project_id = %s AND t.region_code = %s
                          AND t.data_ref->>'data_version_id' = ANY(%s)
                        ORDER BY (t.status = 'APPROVED') DESC, t.updated_at DESC, tg.start_step ASC
                        """,
                        (*scope, list(refs_by_version)),
                    )
                    for row in cursor.fetchall() or ():
                        if isinstance(row, (list, tuple)) and len(row) == 3:
                            tags_by_version.setdefault(str(row[0]), []).append(
                                (str(row[1] or ""), str(row[2] or ""))
                            )
                except Exception:
                    pass
                try:
                    cursor.execute(
                        """
                        SELECT data_version_id, filename
                        FROM episode_store.export_file_names
                        WHERE organization_id = %s AND project_id = %s AND region_code = %s
                          AND data_version_id = ANY(%s)
                        """,
                        (*scope, list(refs_by_version)),
                    )
                    for row in cursor.fetchall() or ():
                        if isinstance(row, (list, tuple)) and len(row) == 2 and row[1]:
                            file_names_by_version[str(row[0])] = str(row[1])
                except Exception:
                    pass

    resolved: dict[str, str] = {}
    for vid, ref in refs_by_version.items():
        meta = task_meta.get(vid) or {}
        quotas = tuple(meta.get("sku_quotas") or ())
        quota_lookup = {q.casefold(): q for q in quotas}
        chosen: str | None = None

        # Priority 1: annotation tag matching explicit sku/object/cluster prefix or task quota SKU.
        for tag_id, label in tags_by_version.get(vid, ()):
            tid_low = tag_id.strip().casefold()
            lbl_low = label.strip().casefold()
            for prefix in ("sku:", "sku_", "object:", "cluster:"):
                if tid_low.startswith(prefix) and len(tag_id.strip()) > len(prefix):
                    chosen = tag_id.strip()[len(prefix):].strip()
                    break
            if chosen:
                break
            if lbl_low in quota_lookup:
                chosen = quota_lookup[lbl_low]
                break
            if tid_low in quota_lookup:
                chosen = quota_lookup[tid_low]
                break

        # Priority 2: source filename / rollout_id contains configured quota SKU.
        if not chosen and quotas:
            haystack = f"{file_names_by_version.get(vid, '')} {ref.identity.rollout_id}".casefold()
            for q in quotas:
                if q.casefold() in haystack:
                    chosen = q
                    break

        # Priority 3: deterministic task or dataset fallback.
        if not chosen:
            if meta.get("task_code"):
                chosen = f"task:{meta['task_code']}"
            else:
                chosen = f"dataset:{ref.identity.dataset_id}"
        resolved[vid] = chosen
    return resolved


def _resolve_approved_exclusions(
    repository,
    scope: tuple[str, str, str],
    data_refs,
) -> dict[str, tuple[ApprovedExclusionSpan, ...]]:
    """Resolve effective exclusions from latest approved annotation tasks in one query."""
    refs_by_version = {ref.data_version_id: ref for ref in data_refs}
    if not refs_by_version or repository is None:
        return {}
    tx = getattr(repository, "transaction", None)
    if not callable(tx):
        return {}
    cm = tx()
    if not hasattr(cm, "__enter__") or not hasattr(cm, "__exit__"):
        return {}
    from hc_data_platform.annotation.internal.errors import _add_interval, _subtract_interval

    with cm as cursor:
        cursor.execute(
            """
            SELECT t.task_id, t.data_ref, o.kind, o.start_step, o.end_step
            FROM annotation.annotation_tasks t
            JOIN annotation.annotation_operations o
              ON o.task_id = t.task_id AND o.revision <= t.approved_revision
            WHERE t.organization_id = %s AND t.project_id = %s AND t.region_code = %s
              AND t.data_ref->>'data_version_id' = ANY(%s)
              AND t.status = 'APPROVED'
              AND t.approved_revision = t.current_revision
              AND t.approved_review_id IS NOT NULL
            ORDER BY t.updated_at DESC, t.task_id, o.revision ASC, o.operation_sequence ASC
            """,
            (*scope, list(refs_by_version)),
        )
        rows = cursor.fetchall()
    if not isinstance(rows, (list, tuple)) or not rows:
        return {}

    chosen_task: dict[str, str] = {}
    intervals_by_version: dict[str, list[tuple[int, int]]] = {}
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) != 5:
            continue
        task_id, data_ref_doc, kind, start_step, end_step = row
        if not isinstance(data_ref_doc, dict):
            continue
        version_id = data_ref_doc.get("data_version_id")
        if version_id not in refs_by_version:
            continue
        expected = refs_by_version[version_id].model_dump(mode="json")
        if data_ref_doc != expected:
            continue
        task_key = str(task_id)
        if version_id not in chosen_task:
            chosen_task[version_id] = task_key
        elif chosen_task[version_id] != task_key:
            continue
        current = intervals_by_version.get(version_id, [])
        start_i, end_i = int(start_step), int(end_step)
        if str(kind) == "EXCLUDE":
            current = _add_interval(current, start_i, end_i)
        else:
            current = _subtract_interval(current, start_i, end_i)
        intervals_by_version[version_id] = current

    return {
        version_id: tuple(
            ApprovedExclusionSpan(start_step=start, end_step=end)
            for start, end in intervals
            if start < end
        )
        for version_id, intervals in intervals_by_version.items()
        if intervals
    }




class _FastFrozenPackage(AuthorizedPackage):
    """AuthorizedPackage whose document() reads skip OSS HEAD and verify SHA-256 directly."""

    def document(self, relative: str):
        assert_scope(self.receipt.data.identity)
        if relative not in self.entries:
            raise KeyError("file is not part of the authorized committed package")
        entry = self.entries[relative]
        if entry.size > 16 * 1024**2:
            raise ValueError("package JSON exceeds reader limit")
        key = f"{self.receipt.data.package_prefix}/{relative}"
        data = self.cache.read_verified_bytes(
            self.storage,
            key,
            expected_sha256=entry.sha256,
            expected_size=entry.size,
            max_bytes=16 * 1024**2,
        )
        return json.loads(data)


def _batch_load_receipts(repository, scope: tuple[str, str, str], refs) -> dict[str, CommitReceipt]:
    if not refs or repository is None:
        return {}
    tx = getattr(repository, "transaction", None)
    if not callable(tx):
        return {}
    cm = tx()
    if not hasattr(cm, "__enter__") or not hasattr(cm, "__exit__"):
        return {}
    version_ids = sorted({ref.data_version_id for ref in refs})
    with cm as cursor:
        cursor.execute(
            """SELECT v.data_version_id, v.receipt_document
            FROM episode_store.versions v
            JOIN episode_store.bindings b ON b.organization_id=v.organization_id
              AND b.project_id=v.project_id AND b.region_code=v.region_code
              AND b.dataset_id=v.dataset_id AND b.episode_id=v.episode_id
            WHERE v.organization_id=%s AND v.project_id=%s AND v.region_code=%s
              AND v.data_version_id = ANY(%s) AND v.status='COMMITTED'
              AND NOT EXISTS (SELECT 1 FROM episode_store.qc_retired_versions retired
                  WHERE (retired.organization_id,retired.project_id,retired.region_code,retired.data_version_id)
                      = (v.organization_id,v.project_id,v.region_code,v.data_version_id))""",
            (*scope, version_ids),
        )
        rows = cursor.fetchall()
    if not isinstance(rows, (list, tuple)):
        return {}
    refs_by_vid = {ref.data_version_id: ref for ref in refs}
    receipts: dict[str, CommitReceipt] = {}
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) != 2:
            continue
        vid, doc = row
        ref = refs_by_vid.get(str(vid))
        if ref is None:
            continue
        receipt = CommitReceipt.model_validate(doc)
        if receipt.data.identity != ref.identity:
            raise PackageConflict("persisted Episode binding differs from commit receipt")
        receipts[str(vid)] = receipt
    return receipts


def _parse_json_value(value):
    return json.loads(value) if isinstance(value, str) else value


def _batch_load_frozen_annotations(repository, scope: tuple[str, str, str], annotated_members, auth):
    if not annotated_members or repository is None:
        return {}
    tx = getattr(repository, "transaction", None)
    if not callable(tx):
        return {}
    organization, project, region = scope
    ScopeGuard.require(auth, project, region, organization)
    auth.require_capability("annotation_task.read", project, organization)
    auth.require_capability("export.download", project, organization)
    cm = tx()
    if not hasattr(cm, "__enter__") or not hasattr(cm, "__exit__"):
        return {}

    from hc_data_platform.annotation.models import (
        AnnotationReview,
        AnnotationReviewCheck,
        AnnotationSubmission,
        ReviewCheckKind,
        ReviewDecision,
        SubmissionKind,
    )

    task_ids = sorted({m.annotation.task_id for m in annotated_members})
    with cm as cursor:
        cursor.execute(
            """SELECT task_id, current_revision, approved_revision, approved_review_id, data_ref
            FROM annotation.annotation_tasks
            WHERE organization_id=%s AND project_id=%s AND region_code=%s
              AND task_id = ANY(%s)""",
            (organization, project, region, task_ids),
        )
        task_rows = cursor.fetchall()
        from hc_data_platform.annotation.revision_files import FORMAT as ANNOTATION_FILE_FORMAT

        cursor.execute(
            """SELECT task_id, revision, revision_content_hash, object_key,
                      content_sha256, size_bytes, status
            FROM annotation.revision_files
            WHERE organization_id=%s AND project_id=%s AND region_code=%s
              AND format_version=%s AND status='READY'
              AND task_id = ANY(%s)""",
            (organization, project, region, ANNOTATION_FILE_FORMAT, task_ids),
        )
        file_rows = cursor.fetchall()
        cursor.execute(
            """SELECT task_id, revision, content_hash
            FROM annotation.annotation_revisions
            WHERE task_id = ANY(%s)""",
            (task_ids,),
        )
        revision_rows = cursor.fetchall()

        tasks_by_id = {str(r[0]): r for r in task_rows}
        approved_review_ids = sorted(
            {str(r[3]) for r in task_rows if r[3] is not None}
        )
        reviews_by_id: dict[str, AnnotationReview] = {}
        submission_ids: list[str] = []
        if approved_review_ids:
            cursor.execute(
                """SELECT review_id, submission_id, task_id, revision, reviewer_id,
                          decision, checked_kinds, comment, created_at, data_ref
                FROM annotation.annotation_reviews
                WHERE review_id = ANY(%s)""",
                (approved_review_ids,),
            )
            for row in cursor.fetchall():
                review = AnnotationReview(
                    review_id=str(row[0]),
                    submission_id=str(row[1]) if row[1] is not None else None,
                    task_id=str(row[2]),
                    revision=int(row[3]),
                    reviewer_id=str(row[4]),
                    decision=ReviewDecision(str(row[5])),
                    checked_kinds=tuple(
                        ReviewCheckKind(item) for item in _parse_json_value(row[6])
                    ),
                    comment=str(row[7]),
                    created_at=row[8],
                    data_ref=_parse_json_value(row[9]),
                )
                reviews_by_id[review.review_id] = review
                if review.submission_id:
                    submission_ids.append(review.submission_id)

        submissions_by_id: dict[str, AnnotationSubmission] = {}
        if submission_ids:
            cursor.execute(
                """SELECT submission_id, task_id, episode_version, revision, submitted_by,
                          base_lance_version, tag_schema_id, tag_schema_version,
                          tag_schema_hash, revision_content_hash, submission_kind,
                          submission_reason, checks, created_at, data_ref
                FROM annotation.annotation_submissions
                WHERE submission_id = ANY(%s)""",
                (sorted(set(submission_ids)),),
            )
            for row in cursor.fetchall():
                submission = AnnotationSubmission(
                    submission_id=str(row[0]),
                    task_id=str(row[1]),
                    episode_version=int(row[2]),
                    revision=int(row[3]),
                    submitted_by=str(row[4]),
                    base_lance_version=None if row[5] is None else int(row[5]),
                    tag_schema_id=str(row[6]),
                    tag_schema_version=int(row[7]),
                    tag_schema_hash=str(row[8]),
                    revision_content_hash=str(row[9]),
                    submission_kind=SubmissionKind(str(row[10] or "ANNOTATION")),
                    submission_reason=str(row[11] or ""),
                    checks=tuple(
                        AnnotationReviewCheck.model_validate(item)
                        for item in _parse_json_value(row[12])
                    ),
                    created_at=row[13],
                    data_ref=_parse_json_value(row[14]),
                )
                submissions_by_id[submission.submission_id] = submission

    files_by_key = {(str(r[0]), int(r[1])): r for r in file_rows}
    rev_hash_by_key = {(str(r[0]), int(r[1])): str(r[2]) for r in revision_rows}
    descriptors = {}
    for member in annotated_members:
        sel = member.annotation
        task_row = tasks_by_id.get(sel.task_id)
        if task_row is None:
            continue
        _, current_rev, approved_rev, approved_review_id, data_ref_doc = task_row
        if data_ref_doc is None:
            continue
        if _parse_json_value(data_ref_doc) != member.data.model_dump(mode="json"):
            raise PackageConflict("selected annotation is bound to different data")
        if int(current_rev) != sel.revision:
            raise failure("ANNOTATION_CHANGED", "当前标注已更新，请刷新后重新确认导出。", 409)
        rev_hash = rev_hash_by_key.get((sel.task_id, sel.revision))
        file_row = files_by_key.get((sel.task_id, sel.revision))
        if rev_hash is None or file_row is None:
            continue
        _, _, file_rev_hash, object_key, content_sha256, size_bytes, status = file_row
        if status != "READY" or not object_key or str(file_rev_hash) != rev_hash:
            continue
        approved = approved_rev is not None and sel.revision == int(approved_rev)
        review = None
        submission = None
        if approved:
            review = reviews_by_id.get(str(approved_review_id)) if approved_review_id else None
            submission = (
                submissions_by_id.get(review.submission_id)
                if review is not None and review.submission_id
                else None
            )
            if (
                review is None
                or review.revision != sel.revision
                or review.decision != ReviewDecision.APPROVE
                or submission is None
                or submission.revision != sel.revision
                or submission.revision_content_hash != rev_hash
            ):
                continue
        elif not sel.allow_unreviewed:
            continue
        descriptors[(sel.task_id, sel.revision)] = {
            "object_key": str(object_key),
            "content_sha256": str(content_sha256),
            "size_bytes": int(size_bytes),
            "approved": approved,
            "review": review,
            "submission": submission,
        }
    return descriptors




def _batch_load_worker_annotations(repository, scope: tuple[str, str, str], annotated_members):
    if not annotated_members or repository is None:
        return {}
    tx = getattr(repository, "transaction", None)
    if not callable(tx):
        return {}
    cm = tx()
    if not hasattr(cm, "__enter__") or not hasattr(cm, "__exit__"):
        return {}

    from hc_data_platform.annotation.revision_files import FORMAT as ANNOTATION_FILE_FORMAT
    from hc_data_platform.annotation.revision_models import AnnotationRevisionFile

    organization, project, region = scope
    task_ids = sorted({m.annotation.binding.task_id for m in annotated_members})
    approval_ids = sorted(
        {m.annotation.approval.review_id for m in annotated_members if m.annotation.approval is not None}
    )
    submission_ids = sorted(
        {
            m.annotation.submission.submission_id
            for m in annotated_members
            if m.annotation.submission is not None
        }
    )
    with cm as cursor:
        cursor.execute(
            """SELECT task_id, data_ref
            FROM annotation.annotation_tasks
            WHERE organization_id=%s AND project_id=%s AND region_code=%s
              AND task_id = ANY(%s)""",
            (organization, project, region, task_ids),
        )
        tasks_by_id = {str(r[0]): r[1] for r in cursor.fetchall()}
        cursor.execute(
            """SELECT task_id, revision, revision_content_hash, format_version, status,
                      generation, attempts, content_sha256, size_bytes, error_code,
                      updated_at, object_key
            FROM annotation.revision_files
            WHERE organization_id=%s AND project_id=%s AND region_code=%s
              AND format_version=%s AND status='READY'
              AND task_id = ANY(%s)""",
            (organization, project, region, ANNOTATION_FILE_FORMAT, task_ids),
        )
        files_by_key = {(str(r[0]), int(r[1])): r for r in cursor.fetchall()}
        review_ids_found = set()
        if approval_ids:
            cursor.execute(
                "SELECT review_id FROM annotation.annotation_reviews WHERE review_id = ANY(%s)",
                (approval_ids,),
            )
            review_ids_found = {str(r[0]) for r in cursor.fetchall()}
        submission_ids_found = set()
        if submission_ids:
            cursor.execute(
                "SELECT submission_id FROM annotation.annotation_submissions WHERE submission_id = ANY(%s)",
                (submission_ids,),
            )
            submission_ids_found = {str(r[0]) for r in cursor.fetchall()}

    descriptors = {}
    for member in annotated_members:
        sel = member.annotation
        binding = sel.binding
        task_data_ref = tasks_by_id.get(binding.task_id)
        if task_data_ref is None:
            continue
        if _parse_json_value(task_data_ref) != binding.data.model_dump(mode="json"):
            continue
        if sel.approval is not None:
            if (
                sel.approval.review_id not in review_ids_found
                or sel.submission is None
                or sel.submission.submission_id not in submission_ids_found
            ):
                continue
        file_row = files_by_key.get((binding.task_id, binding.revision))
        if file_row is None:
            continue
        (
            f_task_id,
            f_revision,
            f_rev_hash,
            f_fmt,
            f_status,
            f_gen,
            f_attempts,
            f_sha,
            f_size,
            f_err,
            f_updated,
            f_key,
        ) = file_row
        if (
            not f_key
            or f_status != "READY"
            or str(f_rev_hash) != binding.revision_content_hash
            or str(f_sha) != binding.annotation_file_sha256
            or int(f_size) != sel.annotation_size
        ):
            continue
        public_file = AnnotationRevisionFile(
            task_id=str(f_task_id),
            revision=int(f_revision),
            revision_content_hash=str(f_rev_hash),
            format_version=str(f_fmt),
            status=str(f_status),
            generation=int(f_gen),
            attempts=int(f_attempts),
            content_sha256=str(f_sha),
            size_bytes=int(f_size),
            error_code=f_err,
            updated_at=f_updated,
        )
        descriptors[(binding.task_id, binding.revision, binding.annotation_file_sha256)] = {
            "object_key": str(f_key),
            "file": public_file,
        }
    return descriptors


def _open_fast_package(receipt: CommitReceipt, ref, storage, cache) -> _FastFrozenPackage:
    assert_scope(ref.identity)
    key = f"{receipt.data.package_prefix}/hc/manifest.json"
    raw = cache.read_verified_bytes(
        storage,
        key,
        expected_sha256=receipt.manifest_sha256,
        max_bytes=16 * 1024**2,
    )
    manifest = PackageManifest.model_validate_json(raw)
    source, data = manifest.input, receipt.data
    if (
        manifest.content_hash != data.content_hash
        or source.identity != ref.identity
        or source.data_version_id != data.data_version_id
        or source.package_prefix != data.package_prefix
        or source.schema_snapshot_id != data.schema_snapshot_id
        or manifest.frame_count != data.frame_count
    ):
        raise PackageConflict("manifest differs from authorized data version")
    return _FastFrozenPackage(receipt, manifest, storage, cache)


class CollectionDelivery:
    def __init__(self, owner):
        self.owner = owner

    def authorize(self, plan, auth, *, metadata_only=False):
        annotated = [member for member in plan.members if member.annotation is not None]
        if not annotated:
            return
        if self.owner.annotations is None:
            raise failure(
                "ANNOTATIONS_UNAVAILABLE", "Annotation delivery is not configured.", 503
            )
        tx = getattr(self.owner.repository, "transaction", None)
        if len(annotated) > 1 and callable(tx) and hasattr(self.owner.annotations, "files"):
            organization, project, region = scope_key()
            ScopeGuard.require(auth, project, region, organization)
            capability = "annotation_task.read" if metadata_only else "export.download"
            auth.require_capability(capability, project, organization)
            cm = tx()
            if hasattr(cm, "__enter__") and hasattr(cm, "__exit__"):
                task_ids = sorted({member.annotation.binding.task_id for member in annotated})
                with cm as cursor:
                    cursor.execute(
                        """SELECT task_id, data_ref
                        FROM annotation.annotation_tasks
                        WHERE organization_id=%s AND project_id=%s AND region_code=%s
                          AND task_id = ANY(%s)""",
                        (organization, project, region, task_ids),
                    )
                    rows = cursor.fetchall()
                if isinstance(rows, (list, tuple)):
                    refs_by_task = {
                        str(row[0]): row[1]
                        for row in rows
                        if isinstance(row, (list, tuple)) and len(row) == 2
                    }
                    missing = [
                        member
                        for member in annotated
                        if member.annotation.binding.task_id not in refs_by_task
                        or refs_by_task[member.annotation.binding.task_id] is None
                    ]
                    if not missing:
                        for member in annotated:
                            expected = member.data.model_dump(mode="json")
                            if refs_by_task[member.annotation.binding.task_id] != expected:
                                raise PackageConflict(
                                    "selected annotation task differs from collection data"
                                )
                        return
        for member in annotated:
            task = self.owner.annotations.authorize(
                member.annotation.binding.task_id, auth, metadata_only=metadata_only
            )
            if task.data_ref != member.data:
                raise PackageConflict("selected annotation task differs from collection data")

    def freeze(self, body, auth):
        if body.export_filter is not None:
            self.owner.verify_export_filter(body.export_filter, [m.data for m in body.members], auth)
        from .export_formats import (
            CLEAN_LEROBOT_ARCHIVES,
            TRAINING_LEROBOT_ARCHIVES,
            WAIST_SELECTABLE_LEROBOT_ARCHIVES,
        )

        adapter = body.adapter
        if body.modalities == "auto":
            modalities = "rgb" if adapter.archive in {"lerobot_collection_zip/3", "lerobot_collection_zip/4", "lerobot_collection_zip/5"} else "rgbd"
        else:
            modalities = body.modalities
        members, sources, preselected = [], [], {}
        records = episode_records(self.owner.repository, scope_key(), [m.data for m in body.members], body.export_filter)
        approved_exclusions_by_version = _resolve_approved_exclusions(
            self.owner.repository,
            scope_key(),
            [m.data for m in body.members if m.annotation is None],
        )
        ordered = sorted(body.members, key=lambda m: m.data.data_version_id)
        scope = scope_key()
        pass_parent_manifest = (
            self.owner.annotations is not None
            and "parent_manifest_sha256"
            in inspect.signature(self.owner.annotations.freeze_selection).parameters
        )
        files_svc = getattr(getattr(self.owner, "packages", None), "files", None)
        storage = getattr(self.owner, "storage", None)
        fast_batch = (
            len(ordered) > 1
            and callable(getattr(self.owner.repository, "transaction", None))
            and files_svc is not None
            and hasattr(files_svc, "cache")
            and hasattr(files_svc.cache, "read_verified_bytes")
            and "open" not in vars(files_svc)
            and storage is not None
            and "read_chunks" not in vars(storage)
        )
        prefetched_receipts = {}
        prefetched_annotations = {}
        if fast_batch:
            receipt_repo = getattr(files_svc, "repository", None) or self.owner.repository
            prefetched_receipts = _batch_load_receipts(
                receipt_repo, scope, [m.data for m in ordered]
            )
            annotated_members = [m for m in ordered if m.annotation is not None]
            if annotated_members and self.owner.annotations is not None and hasattr(self.owner.annotations, "files"):
                prefetched_annotations = _batch_load_frozen_annotations(
                    self.owner.repository, scope, annotated_members, auth
                )
        pkg_storage = getattr(files_svc, "storage", None) or storage

        def _freeze_member(selected):
            data = selected.data
            if data.identity.scope != scope:
                raise PermissionError("collection selection differs from authorized scope")
            receipt = prefetched_receipts.get(data.data_version_id) if fast_batch else None
            if receipt is not None:
                package = _open_fast_package(receipt, data, pkg_storage, files_svc.cache)
            else:
                package = self.owner.packages.files.open(data.identity, data.data_version_id)
            if package.receipt.data != data:
                raise PackageConflict("collection data differs from its committed reference")
            if adapter.name in {"mcap", "holobrain"}:
                from .normalized_export import selected_source

                selected_source(package, holobrain=adapter.name == "holobrain", storage=self.owner.storage)
            if adapter.name == "hc_lerobot":
                from .original_export import require_original_mcap

                require_original_mcap(package)
            elif adapter.originals:
                from .original_export import originals

                originals(package, self.owner.storage)
            calibration = None
            if adapter.name == "lerobot" and adapter.archive not in CLEAN_LEROBOT_ARCHIVES:
                from .camera_calibration import freeze_camera_calibration

                calibration = freeze_camera_calibration(
                    package, self.owner.repository.connections, modalities
                )
            annotation = None
            if selected.annotation is not None:
                if self.owner.annotations is None:
                    raise failure(
                        "ANNOTATIONS_UNAVAILABLE", "Annotation delivery is not configured.", 503
                    )
                fast_ann = (
                    prefetched_annotations.get((selected.annotation.task_id, selected.annotation.revision))
                    if fast_batch
                    else None
                )
                if fast_ann is not None:
                    from hc_data_platform.annotation.delivery_models import AnnotationDeliveryPlan
                    from hc_data_platform.annotation.revision_models import ReviewReference
                    from hc_data_platform.annotation.subtasks import (
                        SubtaskProjection,
                        SubtaskProjectionError,
                    )
                    from hc_data_platform.core.errors import problem

                    ann_bytes = files_svc.cache.read_verified_bytes(
                        self.owner.annotations.files.storage,
                        fast_ann["object_key"],
                        expected_sha256=fast_ann["content_sha256"],
                        expected_size=fast_ann["size_bytes"],
                        max_bytes=64 * 1024**2,
                    )
                    try:
                        projection = SubtaskProjection.freeze(
                            json.loads(ann_bytes),
                            data,
                            fast_ann["content_sha256"],
                            selected.annotation.track,
                        )
                    except SubtaskProjectionError as exc:
                        raise problem(
                            status=422,
                            code=exc.code,
                            title="Invalid subtask selection",
                            detail=str(exc),
                            details={"annotation_ids": list(exc.annotation_ids)},
                        ) from exc
                    review = fast_ann["review"] if fast_ann["approved"] else None
                    submission = fast_ann["submission"] if fast_ann["approved"] else None
                    annotation = AnnotationDeliveryPlan(
                        binding=projection.binding,
                        annotation_size=len(ann_bytes),
                        review=ReviewReference(
                            status="APPROVED" if fast_ann["approved"] else "UNREVIEWED",
                            review_id=review.review_id if review is not None else None,
                            submission_id=submission.submission_id if submission is not None else None,
                        ),
                        approval=review,
                        submission=submission,
                        parent_manifest_sha256=package.receipt.manifest_sha256,
                    )
                else:
                    task = self.owner.annotations.authorize(selected.annotation.task_id, auth)
                    if task.data_ref != data:
                        raise PackageConflict("selected annotation is bound to different data")
                    if task.current_revision != selected.annotation.revision:
                        raise failure(
                            "ANNOTATION_CHANGED", "当前标注已更新，请刷新后重新确认导出。", 409
                        )
                    freeze_kwargs = (
                        {"parent_manifest_sha256": package.receipt.manifest_sha256}
                        if pass_parent_manifest
                        else {}
                    )
                    selection = self.owner.annotations.freeze_selection(
                        selected.annotation.task_id,
                        RequestAnnotationDelivery(
                            **selected.annotation.model_dump(exclude={"task_id"})
                        ),
                        auth,
                        **freeze_kwargs,
                    )
                    annotation = selection.plan
            sel_tuple = selected_info(package, modalities)
            _, depth, _ = sel_tuple
            evidence = package.document("hc/modalities.json")["depth"]
            profiles = {
                feature: package.document(evidence[feature]["evidence_path"] + "/profile.json")[
                    "profile_sha256"
                ]
                for feature in depth
                if modalities == "rgbd"
            }
            member = CollectionDeliveryMember(
                data=data,
                manifest_sha256=package.receipt.manifest_sha256,
                annotation=annotation,
                camera_calibration=calibration,
                collection_record=records.get(data.data_version_id),
                selected_depth_profiles=profiles,
                excluded_depth_features=tuple(sorted(depth))
                if modalities == "rgb"
                else (),
                approved_exclusions=(
                    approved_exclusions_by_version.get(data.data_version_id, ())
                    if annotation is None
                    else ()
                ),
            )
            return member, CollectionSource(package), id(package), sel_tuple

        if len(ordered) > 1:
            workers = min(48 if fast_batch else 6, len(ordered))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [
                    pool.submit(copy_context().run, _freeze_member, item)
                    for item in ordered
                ]
                frozen_items = [future.result() for future in futures]
        else:
            frozen_items = [_freeze_member(selected) for selected in ordered]
        for member, source_item, package_id, sel_tuple in frozen_items:
            members.append(member)
            sources.append(source_item)
            preselected[package_id] = sel_tuple
        if adapter.homogeneous:
            # freeze() has resolved the annotation plan but has no worker snapshot yet.
            # Explicit intervals must use the same selection processor on replay.
            from .exports.normalized_lerobot import PROCESSOR as selected_processor

            has_intervals = any(m.annotation and m.annotation.binding.track.annotation_ids for m in members)
            _, _, metadata = preflight(
                sources,
                modalities,
                processor_version=selected_processor if has_intervals else None,
                preselected=preselected,
            )
        return (
            CollectionDeliveryPlan(
                members=tuple(members),
                modalities=modalities,
                contract_sha256=digest(contract(metadata.info))
                if adapter.homogeneous
                else digest(
                    [
                        {"data": m.data.data_version_id, "manifest": m.manifest_sha256}
                        for m in members
                    ]
                ),
                processor_version=metadata.processor_version
                if adapter.homogeneous
                else "hc-export/1",
                reader_version=adapter.reader_version,
                archive_format=adapter.archive,
                merge_gripper_into_action=(
                    body.merge_gripper_into_action
                    if adapter.archive in TRAINING_LEROBOT_ARCHIVES
                    else None
                ),
                include_waist=(
                    body.include_waist
                    if adapter.archive in WAIST_SELECTABLE_LEROBOT_ARCHIVES
                    else None
                ),
                val_split_ratio=(
                    body.val_split_ratio
                    if body.val_split_ratio is not None
                    and body.val_split_ratio > 0
                    and adapter.archive in TRAINING_LEROBOT_ARCHIVES
                    else None
                ),
                task_instruction_lang=(
                    "zh"
                    if body.task_instruction_lang == "zh"
                    and adapter.archive in TRAINING_LEROBOT_ARCHIVES
                    else None
                ),
            ),
            None,
            None,
        )

    def sources(self, plan):
        from .export_formats import from_archive

        adapter = from_archive(plan.archive_format)
        if not adapter.homogeneous and plan.contract_sha256 != digest(
            [{"data": m.data.data_version_id, "manifest": m.manifest_sha256} for m in plan.members]
        ):
            raise PackageConflict("export source inventory differs from frozen contract")
        # Worker identity is constructed only after the persisted outbox event is verified.
        organization, project, region = scope_key()
        auth = AuthContext(
            subject_id="collection-delivery-worker",
            service_identity=True,
            capabilities=frozenset({"annotation_task.read", "export.download"}),
            organization_ids=frozenset({organization}),
            project_ids=frozenset({project}),
            region_codes=frozenset({region}),
            scope_pairs=frozenset({(project, region)}),
            organization_scope_triples=frozenset({(organization, project, region)}),
        )
        files_svc = getattr(getattr(self.owner, "packages", None), "files", None)
        storage = getattr(self.owner, "storage", None)
        scope = (organization, project, region)
        fast_batch = (
            len(plan.members) > 1
            and callable(getattr(getattr(self.owner, "repository", None), "transaction", None))
            and files_svc is not None
            and hasattr(files_svc, "cache")
            and hasattr(files_svc.cache, "read_verified_bytes")
            and "open" not in vars(files_svc)
            and storage is not None
            and "read_chunks" not in vars(storage)
        )
        prefetched_receipts = {}
        prefetched_worker_anns = {}
        if fast_batch:
            receipt_repo = getattr(files_svc, "repository", None) or self.owner.repository
            prefetched_receipts = _batch_load_receipts(
                receipt_repo, scope, [m.data for m in plan.members]
            )
            annotated_members = [m for m in plan.members if m.annotation is not None]
            if annotated_members and self.owner.annotations is not None and hasattr(self.owner.annotations, "files"):
                prefetched_worker_anns = _batch_load_worker_annotations(
                    self.owner.repository, scope, annotated_members
                )
        pkg_storage = getattr(files_svc, "storage", None) or storage

        def _load_source(member):
            receipt = prefetched_receipts.get(member.data.data_version_id) if fast_batch else None
            if receipt is not None:
                package = _open_fast_package(receipt, member.data, pkg_storage, files_svc.cache)
            else:
                package = self.owner.packages.files.open(
                    member.data.identity, member.data.data_version_id
                )
            if (
                package.receipt.data != member.data
                or package.receipt.manifest_sha256 != member.manifest_sha256
            ):
                raise PackageConflict("collection source differs from frozen plan")
            annotation, track, review = None, None, None
            if member.annotation is not None:
                selected = member.annotation
                fast_ann = (
                    prefetched_worker_anns.get(
                        (
                            selected.binding.task_id,
                            selected.binding.revision,
                            selected.binding.annotation_file_sha256,
                        )
                    )
                    if fast_batch
                    else None
                )
                if fast_ann is not None:
                    from hc_data_platform.annotation.revision_models import RevisionFileDownload

                    ann_bytes = files_svc.cache.read_verified_bytes(
                        self.owner.annotations.files.storage,
                        fast_ann["object_key"],
                        expected_sha256=selected.binding.annotation_file_sha256,
                        expected_size=selected.annotation_size,
                        max_bytes=64 * 1024**2,
                    )
                    annotation = RevisionFileDownload(
                        ann_bytes,
                        fast_ann["file"],
                        selected.review.status == "APPROVED",
                        selected.review.review_id,
                        selected.review.submission_id,
                        object_key=fast_ann["object_key"],
                    )
                else:
                    annotation = self.owner.annotations.snapshot_for_plan(selected, auth)
                track = selected.binding.track
                review = {
                    "format": "hc-annotation-review/1",
                    "review": selected.review.model_dump(mode="json"),
                    "approval": selected.approval.model_dump(mode="json")
                    if selected.approval
                    else None,
                    "submission": selected.submission.model_dump(mode="json")
                    if selected.submission
                    else None,
                }
            sel_tuple = selected_info(package, plan.modalities)
            _, depth, _ = sel_tuple
            evidence = package.document("hc/modalities.json")["depth"]
            profiles = {
                feature: package.document(evidence[feature]["evidence_path"] + "/profile.json")[
                    "profile_sha256"
                ]
                for feature in depth
                if plan.modalities == "rgbd"
            }
            if (
                profiles != member.selected_depth_profiles
                or (tuple(sorted(depth)) if plan.modalities == "rgb" else ())
                != member.excluded_depth_features
            ):
                raise PackageConflict("collection depth selection differs from frozen plan")
            source = CollectionSource(
                package,
                annotation,
                track,
                review,
                member.camera_calibration,
                approved_exclusions=tuple(
                    (span.start_step, span.end_step) for span in member.approved_exclusions
                ),
            )
            return source, id(package), sel_tuple

        if fast_batch:
            with ThreadPoolExecutor(max_workers=min(32, len(plan.members))) as pool:
                futures = [
                    pool.submit(copy_context().run, _load_source, member)
                    for member in plan.members
                ]
                loaded = [future.result() for future in futures]
        else:
            loaded = [_load_source(member) for member in plan.members]
        result, preselected = [], {}
        for source, pkg_id, sel_tuple in loaded:
            result.append(source)
            preselected[pkg_id] = sel_tuple
        from .export_formats import TRAINING_LEROBOT_ARCHIVES

        repo = getattr(self.owner, "repository", None)
        robot_types = _resolve_robot_types(
            repo,
            organization,
            {s.package.manifest.input.robot_id for s in result},
        )
        task_meta = (
            _resolve_task_metadata_for_versions(
                repo,
                scope_key(),
                [m.data for m in plan.members],
                preferred_lang=(getattr(plan, "task_instruction_lang", None) or "en"),
            )
            if adapter.archive in TRAINING_LEROBOT_ARCHIVES
            else {}
        )
        episode_skus = (
            _resolve_episode_skus(
                repo, scope_key(), [m.data for m in plan.members], task_meta
            )
            if adapter.archive in TRAINING_LEROBOT_ARCHIVES and getattr(plan, "val_split_ratio", None)
            else {}
        )
        if robot_types or task_meta or episode_skus:
            result = [
                CollectionSource(
                    s.package,
                    s.annotation_file,
                    s.track,
                    s.review_document,
                    s.camera_calibration,
                    robot_type=robot_types.get(s.package.manifest.input.robot_id),
                    approved_exclusions=s.approved_exclusions,
                    task_instruction=(
                        task_meta.get(s.package.receipt.data.data_version_id, {}).get("task_instruction")
                    ),
                    sku_key=episode_skus.get(s.package.receipt.data.data_version_id),
                )
                for s in result
            ]
        if adapter.homogeneous:
            _, _, metadata = preflight(
                result,
                plan.modalities,
                processor_version=plan.processor_version,
                preselected=preselected,
            )
            if digest(contract(metadata.info)) != plan.contract_sha256:
                raise PackageConflict("collection contract differs from frozen plan")
        return result

    def build(self, plan, directory, archive_path, row, checkpoint, *, file_names=None, cache_receipt=False):
        self.owner.repository.phase(row, "projecting")
        root = directory / "collection"
        from .export_formats import CLEAN_LEROBOT_ARCHIVES, MCAP_PAYLOAD_ARCHIVES, from_archive

        adapter = from_archive(plan.archive_format)
        mcap_payload = plan.archive_format in MCAP_PAYLOAD_ARCHIVES
        omit_manifest = adapter.standalone_dataset or mcap_payload
        omit_records = mcap_payload or plan.archive_format in CLEAN_LEROBOT_ARCHIVES
        private_files = plan.archive_format in {"mcap_collection_zip/9", *MCAP_PAYLOAD_ARCHIVES}
        skip_writer_hash = private_files or (
            omit_manifest and "hash_files" in inspect.signature(adapter.writer).parameters
        )
        manifest, _ = adapter.writer(
            root,
            self.sources(plan),
            storage=self.owner.storage,
            modalities=plan.modalities,
            checkpoint=checkpoint,
            **({"hash_files": False} if skip_writer_hash else {}),
            **({"processor_version": plan.processor_version} if adapter.homogeneous else {}),
            **(
                {"merge_gripper_into_action": bool(plan.merge_gripper_into_action)}
                if getattr(plan, "merge_gripper_into_action", None) is not None
                and "merge_gripper_into_action" in inspect.signature(adapter.writer).parameters
                else {}
            ),
            **(
                {"include_waist": bool(plan.include_waist)}
                if getattr(plan, "include_waist", None) is not None
                and "include_waist" in inspect.signature(adapter.writer).parameters
                else {}
            ),
            **(
                {"val_split_ratio": float(plan.val_split_ratio)}
                if getattr(plan, "val_split_ratio", None) is not None
                and "val_split_ratio" in inspect.signature(adapter.writer).parameters
                else {}
            ),
        )
        prefix = "" if adapter.standalone_dataset else "collection/"
        extra = {} if omit_manifest else {
            "collection/hc/collection_manifest.json": canonical(manifest),
            "delivery.json": inventory_document(plan),
        }
        records = {m.data.data_version_id: m.collection_record for m in plan.members if m.collection_record}
        if records and not omit_records:
            extra["collection_records.json"] = record_document(records)
        inventory = [
            (
                prefix + entry["path"],
                entry["size"],
                None if (private_files or omit_manifest) else entry.get("sha256"),
                root / entry["path"],
            )
            for entry in manifest["files"]
        ] + [
            (name, len(body), hashlib.sha256(body).hexdigest(), body)
            for name, body in extra.items()
        ]
        self.owner.repository.pin_totals(row, len(inventory), sum(item[1] for item in inventory))
        self.owner.repository.phase(row, "archiving")
        count = size = 0
        last_report = time.monotonic()
        with zipfile.ZipFile(
            archive_path, "w", compression=zipfile.ZIP_STORED, allowZip64=True
        ) as archive:
            if mcap_payload:
                # Bundle readers identify this layout without adding a delivery.json file.
                archive.comment = plan.archive_format.encode("ascii")
            for name, expected_size, expected_hash, origin in sorted(inventory):
                entry = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
                entry.external_attr = 0o100644 << 16
                checksum = hashlib.sha256() if expected_hash is not None else None
                read_size = 0
                with (
                    (
                        io.BytesIO(origin) if isinstance(origin, bytes) else origin.open("rb")
                    ) as source,
                    archive.open(entry, "w", force_zip64=True) as output,
                ):
                    for block in iter(lambda: source.read(1024**2), b""):
                        checkpoint()
                        read_size += len(block)
                        if read_size > expected_size:
                            raise PackageConflict("collection member exceeds frozen size")
                        if checksum is not None:
                            checksum.update(block)
                        output.write(block)
                        size += len(block)
                        if time.monotonic() - last_report >= 1:
                            self.owner.repository.progress(row, count, size)
                            last_report = time.monotonic()
                if read_size != expected_size or (checksum is not None and checksum.hexdigest() != expected_hash):
                    raise PackageConflict("collection member differs from frozen inventory")
                if not isinstance(origin, bytes):
                    # Halve peak scratch disk usage once bytes are safely verified in delivery.zip.
                    origin.unlink(missing_ok=True)
                count += 1
                self.owner.repository.progress(row, count, size)
        if cache_receipt and file_names is None:
            # The local cache hashes its publication stream and returns the receipt.
            return None, archive_path.stat().st_size
        checksum = hashlib.sha256()
        with archive_path.open("rb") as source:
            for block in iter(lambda: source.read(1024**2), b""):
                checkpoint()
                checksum.update(block)
        if file_names is not None:
            from .export_file_names import collection_files

            file_names.extend(collection_files(manifest, plan))
        return checksum.hexdigest(), archive_path.stat().st_size
