"""Deletion preflight and review validation helpers for _DatasetReviewMixin."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta

from hc_data_platform.core.errors import problem
from hc_data_platform.security.auth import AuthContext

from ..models import (
    DatasetPageBlockedReason,
    DatasetPageDeletionAsyncImpact,
    DatasetPageDeletionCheck,
    DatasetPageDeletionPreflight,
    DatasetPageDeletionPreflightCommand,
    DatasetPageEpisodeRecord,
    DatasetPageReturnReviewCommand,
    DatasetPageReviewCheckTarget,
    DatasetPageReviewFinding,
    DatasetPageReviewFindingCatalog,
    DatasetPageReviewingVersion,
    DatasetPageScope,
)
from ..query_helpers import (
    _version_precondition_failed,
)
from .repository_contracts import (
    DatasetPageEpisodeFilters,
    DatasetPageVersionFilters,
)


class _DatasetReviewSupportMixin:
    def deletion_preflight(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        region_code: str,
        dataset_id: str,
        version_id: str | None,
        command: DatasetPageDeletionPreflightCommand,
        if_match: str,
        idempotency_key: str,
        request_id: str,
    ) -> DatasetPageDeletionPreflight:
        del idempotency_key
        scope = self._authorize("dataset_version.read", 
            auth=auth,
            organization_id=organization_id,
            project_id=project_id,
            region_code=region_code,
        )
        record = self._required_dataset(scope=scope, dataset_id=dataset_id)
        version = (
            None
            if version_id is None
            else self._required_version(scope=scope, dataset_id=dataset_id, version_id=version_id)
        )
        expected_etag = record.etag if version is None else version.etag
        if if_match != expected_etag or command.expected_etag != expected_etag:
            raise _version_precondition_failed()
        target_versions = (
            (version,)
            if version is not None
            else self._repository.list_versions(
                scope=scope,
                dataset_id=dataset_id,
                filters=DatasetPageVersionFilters(),
            )
        )
        has_active_projection = any(
            self._repository.content_projection(
                scope=scope,
                dataset_id=dataset_id,
                version_id=item.version_id,
            )
            is not None
            for item in target_versions
        )
        is_current_ready = any(item.status == "READY" for item in target_versions)
        operation = "dataset.delete" if version_id is None else "dataset_version.delete"
        resource = dataset_id if version_id is None else f"{dataset_id}/{version_id}"
        can_delete = auth.has_capability(
            auth.resource_action(operation, (resource,), project_id, organization_id), project_id, organization_id
        )
        active_reasons = (
            (
                DatasetPageBlockedReason(
                    code="ACTIVE_CONTENT_PROJECTION",
                    message="The selected resource still has durable content projections.",
                ),
            )
            if has_active_projection
            else ()
        )
        checks = (
            DatasetPageDeletionCheck(
                check_type="ACTIVE_REFERENCES",
                passed=not has_active_projection,
                blocked_reasons=active_reasons,
            ),
            DatasetPageDeletionCheck(
                check_type="RETENTION",
                passed=False,
                blocked_reasons=(
                    DatasetPageBlockedReason(
                        code="RETENTION_POLICY_UNRESOLVED",
                        message="Deletion retention evaluation is not an approved workflow.",
                    ),
                ),
            ),
            DatasetPageDeletionCheck(
                check_type="LEGAL_HOLD",
                passed=False,
                blocked_reasons=(
                    DatasetPageBlockedReason(
                        code="LEGAL_HOLD_UNRESOLVED",
                        message="Legal-hold evaluation is not an approved workflow.",
                    ),
                ),
            ),
            DatasetPageDeletionCheck(
                check_type="PERMISSION",
                passed=can_delete,
                blocked_reasons=(
                    ()
                    if can_delete
                    else (
                        DatasetPageBlockedReason(
                            code="DATASET_DELETE_CAPABILITY_REQUIRED",
                            message="The current scope cannot execute dataset deletion.",
                        ),
                    )
                ),
            ),
            DatasetPageDeletionCheck(
                check_type="CONCURRENT_JOBS",
                passed=False,
                blocked_reasons=(
                    DatasetPageBlockedReason(
                        code="DELETION_EXECUTION_UNAVAILABLE",
                        message=(
                            "No approved deletion executor is configured for this product flow."
                        ),
                    ),
                ),
            ),
            DatasetPageDeletionCheck(
                check_type="CURRENT_READY",
                passed=not is_current_ready,
                blocked_reasons=(
                    ()
                    if not is_current_ready
                    else (
                        DatasetPageBlockedReason(
                            code="CURRENT_READY_PROTECTED",
                            message="A current ready version cannot be deleted by this preflight.",
                        ),
                    )
                ),
            ),
            DatasetPageDeletionCheck(
                check_type="AUDIT_PROTECTION",
                passed=False,
                blocked_reasons=(
                    DatasetPageBlockedReason(
                        code="AUDIT_PROTECTED",
                        message="Audit retention prevents an executable deletion decision.",
                    ),
                ),
            ),
        )
        storage_items = tuple(
            item
            for candidate in target_versions
            for item in self._repository.list_required_storage(
                scope=scope,
                dataset_id=dataset_id,
                version_id=candidate.version_id,
            )
        )
        blockers = tuple(reason for check in checks for reason in check.blocked_reasons)
        now = self._clock()
        expires_at = now + timedelta(minutes=10)
        resource_id = dataset_id if version is None else version.version_id
        preflight_token = self._cursor.encode(
            {
                "kind": "p07-deletion-preflight",
                "organization_id": scope.organization_id,
                "project_id": scope.project_id,
                "region_code": scope.region_code,
                "resource_id": resource_id,
                "expected_etag": expected_etag,
                "expires_at": expires_at.isoformat(),
            }
        )
        self._audit(
            auth=auth,
            scope=scope,
            action="dataset.deletion_preflight_viewed",
            resource_id=resource_id,
            request_id=request_id,
            outcome="RESERVED_CONDITIONAL",
            details={"resource_type": "DATASET" if version is None else "DATASET_VERSION"},
        )
        return DatasetPageDeletionPreflight(
            scope=scope,
            resource_type="DATASET" if version is None else "DATASET_VERSION",
            resource_id=resource_id,
            domain_clear=not blockers,
            preflight_token=preflight_token,
            expires_at=expires_at,
            checks=checks,
            async_impact=DatasetPageDeletionAsyncImpact(
                object_count=str(len(storage_items)),
                estimated_bytes=str(sum(int(item.size_bytes) for item in storage_items)),
                dependent_projection_count=str(
                    sum(
                        1
                        for candidate in target_versions
                        if self._repository.content_projection(
                            scope=scope,
                            dataset_id=dataset_id,
                            version_id=candidate.version_id,
                        )
                        is not None
                    )
                ),
            ),
            blocked_reasons=blockers,
        )

    def _reviewing_version(
        self, *, scope: DatasetPageScope, dataset_id: str, version_id: str
    ) -> DatasetPageReviewingVersion:
        version = self._required_version(scope=scope, dataset_id=dataset_id, version_id=version_id)
        if isinstance(version, DatasetPageReviewingVersion):
            return version
        raise problem(
            status=409,
            code="REVIEW_STATUS_STALE",
            title="Version is not reviewable",
            detail="Only a current REVIEWING version can receive a review decision.",
        )

    @staticmethod
    def _review_token_payload(
        *,
        scope: DatasetPageScope,
        version: DatasetPageReviewingVersion,
        catalog: DatasetPageReviewFindingCatalog,
    ) -> dict[str, str]:
        return {
            "kind": "p07-review-token",
            "organization_id": scope.organization_id,
            "project_id": scope.project_id,
            "region_code": scope.region_code,
            "dataset_id": version.dataset_id,
            "version_id": version.version_id,
            "etag": version.etag,
            "version_token": version.version_token,
            "finding_catalog_version": catalog.version,
        }

    def _review_token(
        self,
        *,
        scope: DatasetPageScope,
        version: DatasetPageReviewingVersion,
        catalog: DatasetPageReviewFindingCatalog,
        expires_at: datetime,
    ) -> str:
        return self._cursor.encode(
            {
                **self._review_token_payload(scope=scope, version=version, catalog=catalog),
                "expires_at": expires_at.isoformat(),
            }
        )

    def _require_review_token(
        self,
        *,
        scope: DatasetPageScope,
        version: DatasetPageReviewingVersion,
        review_token: str,
        catalog: DatasetPageReviewFindingCatalog,
    ) -> None:
        payload = self._cursor.decode(review_token)
        expires_at_value = payload.get("expires_at")
        try:
            expires_at = (
                datetime.fromisoformat(expires_at_value)
                if isinstance(expires_at_value, str)
                else None
            )
        except ValueError:
            expires_at = None
        expected = self._review_token_payload(scope=scope, version=version, catalog=catalog)
        if (
            expires_at is None
            or expires_at.tzinfo is None
            or expires_at <= self._clock()
            or any(payload.get(key) != value for key, value in expected.items())
        ):
            raise problem(
                status=409,
                code="REVIEW_TOKEN_EXPIRED",
                title="Review token expired",
                detail="Run review checks again before submitting a decision.",
            )

    def _review_prerequisites(
        self,
        *,
        scope: DatasetPageScope,
        dataset_id: str,
        version: DatasetPageReviewingVersion,
    ) -> tuple[tuple[DatasetPageBlockedReason, ...], tuple[DatasetPageReviewCheckTarget, ...]]:
        blockers: list[DatasetPageBlockedReason] = []
        projection = self._repository.content_projection(
            scope=scope,
            dataset_id=dataset_id,
            version_id=version.version_id,
        )
        if projection is None:
            blockers.append(
                DatasetPageBlockedReason(
                    code="CONTENT_PROJECTION_MISSING",
                    message="Fixed content projection has not been recorded for this version.",
                )
            )
        elif not self._repository.list_manifest_entries(
            scope=scope,
            dataset_id=dataset_id,
            version_id=version.version_id,
        ):
            blockers.append(
                DatasetPageBlockedReason(
                    code="MANIFEST_ENTRIES_MISSING",
                    message="A version manifest must contain durable entries before approval.",
                )
            )
        if (
            self._repository.schema_detail(
                scope=scope,
                dataset_id=dataset_id,
                version_id=version.version_id,
            )
            is None
        ):
            blockers.append(
                DatasetPageBlockedReason(
                    code="SCHEMA_DETAIL_MISSING",
                    message="Fixed schema detail has not been recorded for this version.",
                )
            )
        capacity = self._repository.capacity_facts(
            scope=scope,
            dataset_id=dataset_id,
            version_id=version.version_id,
        )
        if capacity is None or capacity.state != "SETTLED":
            blockers.append(
                DatasetPageBlockedReason(
                    code="CAPACITY_NOT_SETTLED",
                    message="Capacity facts must be settled before an approval decision.",
                )
            )
        targets: list[DatasetPageReviewCheckTarget] = []
        episodes = self._repository.list_episodes(
            scope=scope,
            dataset_id=dataset_id,
            version_id=version.version_id,
            filters=DatasetPageEpisodeFilters(),
        )
        for episode in episodes:
            revision = self._repository.episode_revision(
                scope=scope,
                dataset_id=dataset_id,
                version_id=version.version_id,
                revision_id=episode.selected_revision.revision_id,
            )
            if revision is None:
                continue
            targets.append(
                DatasetPageReviewCheckTarget(
                    output_revision_id=revision.revision_id,
                    episode_id=revision.episode_id,
                    streams=revision.streams,
                )
            )
        if not targets:
            blockers.append(
                DatasetPageBlockedReason(
                    code="REVIEW_TARGETS_MISSING",
                    message="No durable episode revision stream can receive a review finding.",
                )
            )
        return tuple(blockers), tuple(targets)

    @staticmethod
    def _validate_return_findings(
        *,
        command: DatasetPageReturnReviewCommand,
        catalog: DatasetPageReviewFindingCatalog,
        targets: tuple[DatasetPageReviewCheckTarget, ...],
    ) -> None:
        allowed_types = {item.code: set(item.allowed_severities) for item in catalog.finding_types}
        available = {
            target.output_revision_id: {
                stream.episode_stream_id: stream for stream in target.streams
            }
            for target in targets
        }
        editable_bases = {finding.output_revision_id for finding in command.findings}
        if len(editable_bases) != 1:
            raise problem(
                status=422,
                code="REVIEW_RETURN_MULTI_BASE_UNSUPPORTED",
                title="Review Return must target one editable base",
                detail=(
                    "A P11 review-return successor has exactly one editable base revision; "
                    "split findings into separate return decisions."
                ),
            )
        seen: set[tuple[str, str, str, str, str]] = set()
        for finding in command.findings:
            stream = available.get(finding.output_revision_id, {}).get(finding.episode_stream_id)
            if stream is None:
                raise problem(
                    status=422,
                    code="REVIEW_FINDING_TARGET_INVALID",
                    title="Review finding target is invalid",
                    detail=(
                        "Each finding must target a revision and stream returned by review checks."
                    ),
                )
            if (
                finding.finding_type not in allowed_types
                or finding.severity not in allowed_types[finding.finding_type]
            ):
                raise problem(
                    status=422,
                    code="REVIEW_FINDING_CATALOG_INVALID",
                    title="Review finding catalog value is invalid",
                    detail="Finding type and severity must be allowed by the current catalog.",
                )
            if not finding.note.strip():
                raise problem(
                    status=422,
                    code="REVIEW_FINDING_NOTE_INVALID",
                    title="Review finding note is invalid",
                    detail="A non-empty review finding note is required.",
                )
            if not (
                int(stream.t_start_ns)
                <= int(finding.start_ns)
                < int(finding.end_ns)
                <= int(stream.t_end_ns)
            ):
                raise problem(
                    status=422,
                    code="REVIEW_FINDING_RANGE_INVALID",
                    title="Review finding range is invalid",
                    detail="Finding ranges must be non-empty and contained by their target stream.",
                )
            identity = (
                finding.output_revision_id,
                finding.episode_stream_id,
                finding.start_ns,
                finding.end_ns,
                finding.finding_type,
            )
            if identity in seen:
                raise problem(
                    status=422,
                    code="REVIEW_FINDING_DUPLICATE",
                    title="Duplicate review finding",
                    detail="A review command cannot repeat the same finding interval and type.",
                )
            seen.add(identity)

    def _returned_episode_updates(
        self,
        *,
        scope: DatasetPageScope,
        dataset_id: str,
        version_id: str,
        findings: tuple[DatasetPageReviewFinding, ...],
    ) -> tuple[DatasetPageEpisodeRecord, ...]:
        counts = Counter(finding.output_revision_id for finding in findings)
        records = self._repository.list_episodes(
            scope=scope,
            dataset_id=dataset_id,
            version_id=version_id,
            filters=DatasetPageEpisodeFilters(),
        )
        updates = tuple(
            record.model_copy(
                update={
                    "review_status": "HAS_FINDING",
                    "review_finding_count": str(
                        int(record.review_finding_count or "0")
                        + counts[record.selected_revision.revision_id]
                    ),
                    "has_finding": True,
                }
            )
            for record in records
            if record.selected_revision.revision_id in counts
        )
        if len(updates) != len(counts):
            raise problem(
                status=409,
                code="REVIEW_TARGETS_STALE",
                title="Review targets changed",
                detail="Run review checks again before returning this version.",
            )
        return updates
