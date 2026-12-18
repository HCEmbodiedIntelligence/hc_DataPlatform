"""Review workflow, diff job creation, and deletion preflight mixin for P05."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Literal, TypeVar

from hc_data_platform.core.errors import problem
from hc_data_platform.security.audit import canonical_hash
from hc_data_platform.security.auth import AuthContext

from .internal.repository_contracts import (
    DatasetPageAuditEvent,
    DatasetPagePreconditionError,
)
from .internal.review_helpers import _DatasetReviewSupportMixin
from .models import (
    DatasetPageAllowedAction,
    DatasetPageApproveReviewCommand,
    DatasetPageApproveReviewMutationRecord,
    DatasetPageApproveReviewOutputVersion,
    DatasetPageAsyncJob,
    DatasetPageAsyncJobMutationRecord,
    DatasetPageDiffJobCommand,
    DatasetPageReturnedVersion,
    DatasetPageReturnReviewCommand,
    DatasetPageReturnReviewMutationRecord,
    DatasetPageReviewChecksCommand,
    DatasetPageReviewChecksData,
    DatasetPageReviewChecksEnvelope,
    DatasetPageReviewDecision,
    DatasetPageReviewFinding,
)
from .query_helpers import (
    DatasetPageApproveReviewOutcome,
    DatasetPageAsyncJobOutcome,
    DatasetPageReturnReviewOutcome,
    _dataset_job_id,
    _next_etag,
    _next_version_token,
    _review_catalog,
    _review_decision_id,
    _review_finding_id,
    _successor_draft_id,
    _version_precondition_failed,
)

Clock = Callable[[], datetime]
DatasetSort = Literal[
    "activity_at:desc,dataset_id:desc",
    "created_at:desc,dataset_id:desc",
    "name:asc,dataset_id:asc",
]
DatasetVersionSort = Literal[
    "created_at:desc,version_id:desc",
    "created_at:asc,version_id:asc",
    "display_version:desc,version_id:desc",
    "display_version:asc,version_id:asc",
]
DatasetSourceProvenanceSort = Literal[
    "registered_at:desc,provenance_id:desc",
    "registered_at:asc,provenance_id:asc",
    "source_display_name:asc,provenance_id:asc",
]
DatasetEpisodeSort = Literal[
    "ordinal:asc,episode_id:asc",
    "started_at_ns:desc,episode_id:desc",
    "started_at_ns:asc,episode_id:asc",
]
ProjectionRecord = TypeVar("ProjectionRecord")



class _DatasetReviewMixin(_DatasetReviewSupportMixin):
    def get_async_job(
        self,
        *,
        auth: AuthContext,
        organization_id: str | None,
        project_id: str | None,
        region_code: str | None,
        job_id: str,
    ) -> DatasetPageAsyncJob | None:
        if organization_id is None or project_id is None or region_code is None:
            return None
        scope = self._authorize("dataset_version.read", 
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )
        return self._repository.get_async_job(scope=scope, job_id=job_id)

    def review_checks(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        dataset_id: str,
        version_id: str,
        command: DatasetPageReviewChecksCommand,
        if_match: str,
        request_id: str,
    ) -> DatasetPageReviewChecksEnvelope:
        scope = self._authorize("dataset_version.review", 
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )
        version = self._reviewing_version(scope=scope, dataset_id=dataset_id, version_id=version_id)
        self._require_version_etag(version=version, if_match=if_match)
        if command.expected_status != version.status:
            raise problem(
                status=409,
                code="REVIEW_STATUS_STALE",
                title="Review status changed",
                detail="Reload the fixed version before starting review checks.",
            )
        blockers, targets = self._review_prerequisites(
            scope=scope,
            dataset_id=dataset_id,
            version=version,
        )
        if not targets:
            raise problem(
                status=409,
                code="REVIEW_TARGETS_UNAVAILABLE",
                title="Review targets are unavailable",
                detail="No durable revision and stream targets are available for this version.",
            )
        now = self._clock()
        catalog = _review_catalog()
        expires_at = now + timedelta(minutes=10)
        token = self._review_token(
            scope=scope,
            version=version,
            catalog=catalog,
            expires_at=expires_at,
        )
        self._audit(
            auth=auth,
            scope=scope,
            action="dataset.version_review_checked",
            resource_id=version_id,
            request_id=request_id,
            outcome="SUCCEEDED",
            details={"blocker_count": len(blockers), "target_count": len(targets)},
        )
        return DatasetPageReviewChecksEnvelope(
            data=DatasetPageReviewChecksData(
                scope=scope,
                dataset_id=dataset_id,
                output_version_id=version_id,
                source_draft_id=version.source_draft_id,
                review_token=token,
                review_token_expires_at=expires_at,
                version_token=version.version_token,
                blockers=blockers,
                finding_catalog=catalog,
                eligible_targets=targets,
            ),
            meta=self._meta(request_id=request_id, now=now),
        )

    def approve_review(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        dataset_id: str,
        version_id: str,
        command: DatasetPageApproveReviewCommand,
        if_match: str,
        idempotency_key: str,
        request_id: str,
    ) -> DatasetPageApproveReviewOutcome:
        scope = self._authorize("dataset_version.review", 
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )
        self._authorize_capability("dataset_version.publish", auth=auth, project_id=project_id, region_code=region_code)
        catalog = _review_catalog()
        payload = {
            "command": command.model_dump(mode="json"),
            "if_match": if_match,
            "version_id": version_id,
        }

        def action() -> DatasetPageApproveReviewMutationRecord:
            version = self._reviewing_version(
                scope=scope,
                dataset_id=dataset_id,
                version_id=version_id,
            )
            record = self._required_dataset(scope=scope, dataset_id=dataset_id)
            self._require_version_etag(version=version, if_match=if_match)
            self._require_review_token(
                scope=scope,
                version=version,
                review_token=command.review_token,
                catalog=catalog,
            )
            blockers, targets = self._review_prerequisites(
                scope=scope,
                dataset_id=dataset_id,
                version=version,
            )
            if not targets or blockers:
                raise problem(
                    status=409,
                    code="REVIEW_BLOCKED",
                    title="Version review is blocked",
                    detail="Resolve the current review blockers and run review checks again.",
                    details={"blocker_count": len(blockers)},
                )
            projection = self._required_content_projection(
                scope=scope,
                dataset_id=dataset_id,
                version_id=version_id,
            )
            now = self._clock()
            decision = DatasetPageReviewDecision(
                id=_review_decision_id(
                    scope=scope,
                    version_id=version_id,
                    idempotency_key=idempotency_key,
                    decision="approved",
                ),
                output_version_id=version_id,
                decision="APPROVED",
                created_at=now,
            )
            next_version = version.model_copy(
                update={
                    "etag": _next_etag(version.etag, "approved", decision.id),
                    "version_token": _next_version_token(
                        version.version_token,
                        "approved",
                        decision.id,
                    ),
                    "delivery_status": "CANDIDATE_READY",
                    "approved_review_decision_id": decision.id,
                }
            )
            next_record = record.model_copy(
                update={
                    "etag": _next_etag(record.etag, "review-approved", decision.id),
                    "updated_at": now,
                    "activity_at": now,
                }
            )
            job = DatasetPageAsyncJob(
                job_id=_dataset_job_id(
                    scope=scope,
                    dataset_id=dataset_id,
                    version_id=version_id,
                    idempotency_key=idempotency_key,
                    kind="manifest-materialization",
                ),
                job_type="MANIFEST_MATERIALIZATION",
                status="SUCCEEDED",
                resource_type="DATASET_VERSION",
                resource_id=version_id,
                progress={"completed_steps": "1", "total_steps": "1"},
                result_ref={
                    "state": "CANDIDATE_READY",
                    "manifest_id": projection.manifest.manifest_id,
                },
                created_at=now,
                updated_at=now,
                resource_version="1",
            )
            audit = DatasetPageAuditEvent(
                project_id=scope.project_id,
                region_code=scope.region_code,
                actor_id=auth.subject_id,
                action="dataset.version_review_approved",
                resource_id=version_id,
                request_id=request_id,
                outcome="SUCCEEDED",
                occurred_at=now,
                before_hash=canonical_hash(version.model_dump(mode="json")),
                after_hash=canonical_hash(next_version.model_dump(mode="json")),
                details={"review_decision_id": decision.id, "job_id": job.job_id},
            )
            try:
                self._repository.apply_review_approval(
                    expected_version_etag=version.etag,
                    expected_dataset_etag=record.etag,
                    previous_version=version,
                    next_version=next_version,
                    next_record=next_record,
                    decision=decision,
                    job=job,
                    audit_event=audit,
                )
            except DatasetPagePreconditionError as exc:
                raise _version_precondition_failed() from exc
            return DatasetPageApproveReviewMutationRecord(
                scope=scope,
                review_decision=decision,
                output_version=DatasetPageApproveReviewOutputVersion(
                    id=version_id,
                    version_token=next_version.version_token,
                ),
                job=job,
            )

        result = self._idempotency.execute(
            scope=project_id,
            key=f"dataset-version:approve:{dataset_id}:{version_id}:{idempotency_key}",
            payload=payload,
            action=action,
        )
        return DatasetPageApproveReviewOutcome(
            record=result.value,
            replayed=result.replayed,
        )

    def return_review(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        dataset_id: str,
        version_id: str,
        command: DatasetPageReturnReviewCommand,
        if_match: str,
        idempotency_key: str,
        request_id: str,
    ) -> DatasetPageReturnReviewOutcome:
        scope = self._authorize("dataset_version.review", 
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )
        catalog = _review_catalog()
        payload = {
            "command": command.model_dump(mode="json"),
            "if_match": if_match,
            "version_id": version_id,
        }

        def action() -> DatasetPageReturnReviewMutationRecord:
            version = self._reviewing_version(
                scope=scope,
                dataset_id=dataset_id,
                version_id=version_id,
            )
            record = self._required_dataset(scope=scope, dataset_id=dataset_id)
            self._require_version_etag(version=version, if_match=if_match)
            self._require_review_token(
                scope=scope,
                version=version,
                review_token=command.review_token,
                catalog=catalog,
            )
            _blockers, targets = self._review_prerequisites(
                scope=scope,
                dataset_id=dataset_id,
                version=version,
            )
            if not targets:
                raise problem(
                    status=409,
                    code="REVIEW_TARGETS_UNAVAILABLE",
                    title="Review targets are unavailable",
                    detail="No durable revision and stream targets are available for this version.",
                )
            if command.finding_catalog_version != catalog.version:
                raise problem(
                    status=409,
                    code="FINDING_CATALOG_STALE",
                    title="Finding catalog changed",
                    detail="Run review checks again before returning this version.",
                )
            self._validate_return_findings(command=command, catalog=catalog, targets=targets)
            now = self._clock()
            decision = DatasetPageReviewDecision(
                id=_review_decision_id(
                    scope=scope,
                    version_id=version_id,
                    idempotency_key=idempotency_key,
                    decision="returned",
                ),
                output_version_id=version_id,
                decision="RETURNED",
                created_at=now,
            )
            findings = tuple(
                DatasetPageReviewFinding(
                    id=_review_finding_id(decision.id, index),
                    output_revision_id=finding.output_revision_id,
                    episode_stream_id=finding.episode_stream_id,
                    start_ns=finding.start_ns,
                    end_ns=finding.end_ns,
                    finding_type=finding.finding_type,
                    severity=finding.severity,
                    note=finding.note.strip(),
                    created_at=now,
                )
                for index, finding in enumerate(command.findings)
            )
            successor_draft_id = _successor_draft_id(decision.id)
            next_version = DatasetPageReturnedVersion(
                scope=scope,
                dataset_id=dataset_id,
                version_id=version_id,
                display_version=version.display_version,
                kind=version.kind,
                created_at=version.created_at,
                etag=_next_etag(version.etag, "returned", decision.id),
                version_token=_next_version_token(version.version_token, "returned", decision.id),
                source_draft_id=version.source_draft_id,
                review_decision_id=decision.id,
                review_finding_ids=tuple(finding.id for finding in findings),
                successor_draft_id=successor_draft_id,
                supersedes_draft_id=version.source_draft_id,
                returned_from_version_id=version_id,
                returned_from_review_decision_id=decision.id,
                allowed_actions=(DatasetPageAllowedAction(action="OPEN_VERSION", allowed=True),),
            )
            next_record = record.model_copy(
                update={
                    "etag": _next_etag(record.etag, "review-returned", decision.id),
                    "updated_at": now,
                    "activity_at": now,
                    "pending_review_version_count": str(
                        max(0, int(record.pending_review_version_count) - 1)
                    ),
                    "returned_version_count": str(int(record.returned_version_count) + 1),
                    "actionable_draft_count": str(int(record.actionable_draft_count) + 1),
                }
            )
            episode_updates = self._returned_episode_updates(
                scope=scope,
                dataset_id=dataset_id,
                version_id=version_id,
                findings=findings,
            )
            audit = DatasetPageAuditEvent(
                project_id=scope.project_id,
                region_code=scope.region_code,
                actor_id=auth.subject_id,
                action="dataset.version_review_returned",
                resource_id=version_id,
                request_id=request_id,
                outcome="SUCCEEDED",
                occurred_at=now,
                before_hash=canonical_hash(version.model_dump(mode="json")),
                after_hash=canonical_hash(next_version.model_dump(mode="json")),
                details={"review_decision_id": decision.id, "finding_count": len(findings)},
            )
            try:
                self._repository.apply_review_return(
                    expected_version_etag=version.etag,
                    expected_dataset_etag=record.etag,
                    previous_version=version,
                    next_version=next_version,
                    next_record=next_record,
                    decision=decision,
                    findings=findings,
                    successor_draft_id=successor_draft_id,
                    supersedes_draft_id=version.source_draft_id,
                    episode_updates=episode_updates,
                    audit_event=audit,
                )
            except DatasetPagePreconditionError as exc:
                raise _version_precondition_failed() from exc
            return DatasetPageReturnReviewMutationRecord(
                scope=scope,
                review_decision=decision,
                findings=findings,
                review_finding_ids=tuple(finding.id for finding in findings),
                output_version_id=version_id,
                version_token=next_version.version_token,
                successor_draft_id=successor_draft_id,
                supersedes_draft_id=version.source_draft_id,
                returned_from_version_id=version_id,
                returned_from_review_decision_id=decision.id,
            )

        result = self._idempotency.execute(
            scope=project_id,
            key=f"dataset-version:return:{dataset_id}:{version_id}:{idempotency_key}",
            payload=payload,
            action=action,
        )
        return DatasetPageReturnReviewOutcome(
            record=result.value,
            replayed=result.replayed,
        )

    def create_diff_job(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        dataset_id: str,
        version_id: str,
        command: DatasetPageDiffJobCommand,
        if_match: str,
        idempotency_key: str,
        request_id: str,
    ) -> DatasetPageAsyncJobOutcome:
        scope = self._authorize("dataset_version.read", 
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )
        payload = {
            "compare_to": command.compare_to,
            "snapshot_token": command.snapshot_token,
            "if_match": if_match,
        }

        def action() -> DatasetPageAsyncJobMutationRecord:
            version = self._required_version(
                scope=scope,
                dataset_id=dataset_id,
                version_id=version_id,
            )
            self._require_version_etag(version=version, if_match=if_match)
            projection = self._required_content_projection(
                scope=scope,
                dataset_id=dataset_id,
                version_id=version_id,
            )
            self._require_snapshot_token(
                scope=scope,
                version=version,
                projection=projection,
                snapshot_token=command.snapshot_token,
            )
            if command.compare_to == version_id:
                raise problem(
                    status=422,
                    code="VERSION_DIFF_SELF_COMPARE",
                    title="Invalid version comparison",
                    detail="A fixed version cannot be compared with itself.",
                )
            compare_version = self._required_version(
                scope=scope,
                dataset_id=dataset_id,
                version_id=command.compare_to,
            )
            compare_projection = self._required_content_projection(
                scope=scope,
                dataset_id=dataset_id,
                version_id=compare_version.version_id,
            )
            current_entries = self._repository.list_manifest_entries(
                scope=scope,
                dataset_id=dataset_id,
                version_id=version_id,
            )
            compare_entries = self._repository.list_manifest_entries(
                scope=scope,
                dataset_id=dataset_id,
                version_id=compare_version.version_id,
            )
            now = self._clock()
            current_ids = {item.entry_id: item.sha256 for item in current_entries}
            compare_ids = {item.entry_id: item.sha256 for item in compare_entries}
            job = DatasetPageAsyncJob(
                job_id=_dataset_job_id(
                    scope=scope,
                    dataset_id=dataset_id,
                    version_id=version_id,
                    idempotency_key=idempotency_key,
                    kind="version-diff",
                ),
                job_type="VERSION_DIFF",
                status="SUCCEEDED",
                resource_type="DATASET_VERSION",
                resource_id=version_id,
                progress={"completed_steps": "1", "total_steps": "1"},
                result_ref={
                    "compare_to": compare_version.version_id,
                    "content_snapshot_id": projection.content_snapshot.content_snapshot_id,
                    "compare_content_snapshot_id": (
                        compare_projection.content_snapshot.content_snapshot_id
                    ),
                    "added_entry_count": str(len(current_ids.keys() - compare_ids.keys())),
                    "removed_entry_count": str(len(compare_ids.keys() - current_ids.keys())),
                    "changed_entry_count": str(
                        sum(
                            current_ids[key] != compare_ids[key]
                            for key in current_ids.keys() & compare_ids.keys()
                        )
                    ),
                },
                created_at=now,
                updated_at=now,
                resource_version="1",
            )
            audit = DatasetPageAuditEvent(
                project_id=scope.project_id,
                region_code=scope.region_code,
                actor_id=auth.subject_id,
                action="dataset.version_diff_created",
                resource_id=version_id,
                request_id=request_id,
                outcome="SUCCEEDED",
                occurred_at=now,
                details={"job_id": job.job_id, "compare_to": compare_version.version_id},
            )
            try:
                self._repository.create_async_job(
                    scope=scope,
                    dataset_id=dataset_id,
                    version_id=version_id,
                    job=job,
                    audit_event=audit,
                )
            except DatasetPagePreconditionError as exc:
                raise _version_precondition_failed() from exc
            return DatasetPageAsyncJobMutationRecord(scope=scope, job=job)

        result = self._idempotency.execute(
            scope=project_id,
            key=f"dataset-version:diff:{dataset_id}:{version_id}:{idempotency_key}",
            payload=payload,
            action=action,
        )
        return DatasetPageAsyncJobOutcome(
            record=result.value,
            replayed=result.replayed,
        )
