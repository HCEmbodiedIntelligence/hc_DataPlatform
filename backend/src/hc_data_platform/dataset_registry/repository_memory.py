"""In-memory scoped persistence reference for P05 dataset-page projections."""

from __future__ import annotations

from collections.abc import Sequence
from threading import RLock

from .internal.repository_contracts import (
    DatasetPageAuditEvent,
    DatasetPageDuplicateError,
    DatasetPageEpisodeFilters,
    DatasetPageEpisodeKey,
    DatasetPageFacetRow,
    DatasetPageFilters,
    DatasetPagePreconditionError,
    DatasetPageRecordKey,
    DatasetPageSourceProvenanceFilters,
    DatasetPageSummaryCounts,
    DatasetPageVersionFilters,
    _episode_key,
    _episode_revision_history_item,
    _inventory_key,
    _key,
    _manifest_entry_key,
    _matches,
    _matches_episode,
    _matches_source_provenance,
    _matches_version,
    _provenance_key,
    _revision_key,
    _storage_key,
    _version_key,
)
from .models import (
    DatasetPageAsyncJob,
    DatasetPageDetailFacts,
    DatasetPageEpisodeRecord,
    DatasetPageEpisodeRevision,
    DatasetPageEpisodeRevisionHistoryItem,
    DatasetPageManifestEntry,
    DatasetPageOperationalInventoryItem,
    DatasetPageRecord,
    DatasetPageRequiredStorageItem,
    DatasetPageReturnedVersion,
    DatasetPageReviewDecision,
    DatasetPageReviewFinding,
    DatasetPageReviewingVersion,
    DatasetPageScope,
    DatasetPageSourceProvenance,
    DatasetPageVersion,
    DatasetPageVersionCapacityFacts,
    DatasetPageVersionContentProjection,
    DatasetPageVersionManifestEntryRecord,
    DatasetPageVersionSchemaDetail,
    DatasetPageVersionSchemaSummary,
)


class InMemoryDatasetPageRepository:
    """Thread-safe reference repository with the same scope and uniqueness rules."""

    def __init__(
        self,
        *,
        organization_projects: tuple[tuple[str, str], ...] = (),
        records: tuple[DatasetPageRecord, ...] = (),
        versions: tuple[DatasetPageVersion, ...] = (),
        detail_facts: tuple[DatasetPageDetailFacts, ...] = (),
        schema_summaries: tuple[DatasetPageVersionSchemaSummary, ...] = (),
        source_provenance: tuple[DatasetPageSourceProvenance, ...] = (),
        capacity_facts: tuple[DatasetPageVersionCapacityFacts, ...] = (),
        episodes: tuple[DatasetPageEpisodeRecord, ...] = (),
        content_projections: tuple[DatasetPageVersionContentProjection, ...] = (),
        episode_revisions: tuple[DatasetPageEpisodeRevision, ...] = (),
        schema_details: tuple[DatasetPageVersionSchemaDetail, ...] = (),
        manifest_entries: tuple[DatasetPageVersionManifestEntryRecord, ...] = (),
        required_storage: tuple[DatasetPageRequiredStorageItem, ...] = (),
        operational_inventory: tuple[DatasetPageOperationalInventoryItem, ...] = (),
    ) -> None:
        self._organization_projects = set(organization_projects)
        self._organization_projects.update(
            (record.scope.organization_id, record.scope.project_id) for record in records
        )
        self._records = {_key(record.scope, record.dataset_id): record for record in records}
        self._versions = {
            _version_key(version.scope, version.dataset_id, version.version_id): version
            for version in versions
        }
        self._detail_facts = {_key(fact.scope, fact.dataset_id): fact for fact in detail_facts}
        self._schema_summaries = {
            _version_key(summary.scope, summary.dataset_id, summary.version_id): summary
            for summary in schema_summaries
        }
        self._source_provenance = {
            _provenance_key(item.scope, item.dataset_id, item.version_id, item.provenance_id): item
            for item in source_provenance
        }
        self._capacity_facts = {
            _version_key(fact.scope, fact.dataset_id, fact.version_id): fact
            for fact in capacity_facts
        }
        self._episodes = {
            _episode_key(item.scope, item.dataset_id, item.version_id, item.episode_id): item
            for item in episodes
        }
        self._content_projections = {
            _version_key(item.scope, item.dataset_id, item.version_id): item
            for item in content_projections
        }
        self._episode_revisions = {
            _revision_key(item.scope, item.dataset_id, item.version_id, item.revision_id): item
            for item in episode_revisions
        }
        self._schema_details = {
            _version_key(item.scope, item.dataset_id, item.version_id): item
            for item in schema_details
        }
        self._manifest_entries = {
            _manifest_entry_key(
                item.scope, item.dataset_id, item.version_id, item.entry.entry_id
            ): item.entry
            for item in manifest_entries
        }
        self._required_storage = {
            _storage_key(item.scope, item.dataset_id, item.version_id, item.object_id): item
            for item in required_storage
        }
        self._operational_inventory = {
            _inventory_key(item.scope, item.dataset_id, item.version_id, item.inventory_id): item
            for item in operational_inventory
        }
        self._review_decisions: dict[
            tuple[str, str, str, str, str, str], DatasetPageReviewDecision
        ] = {}
        self._review_findings: dict[
            tuple[str, str, str, str, str, str], DatasetPageReviewFinding
        ] = {}
        self._successor_drafts: dict[tuple[str, str, str, str, str, str], tuple[str, str]] = {}
        self._jobs: dict[str, tuple[DatasetPageScope, DatasetPageAsyncJob]] = {}
        self.audit_events: list[DatasetPageAuditEvent] = []
        self._lock = RLock()

    def has_organization_project(self, *, organization_id: str, project_id: str) -> bool:
        with self._lock:
            return (organization_id, project_id) in self._organization_projects

    def list_records(
        self, *, scope: DatasetPageScope, filters: DatasetPageFilters
    ) -> tuple[DatasetPageRecord, ...]:
        with self._lock:
            return tuple(
                record
                for record in self._records.values()
                if record.scope == scope
                and _matches(
                    record,
                    filters,
                    task_matches=(
                        filters.task is None
                        or (
                            record.metadata.task is not None
                            and filters.task.casefold() in record.metadata.task.casefold()
                        )
                        or any(
                            episode.scope == scope
                            and episode.dataset_id == record.dataset_id
                            and episode.task is not None
                            and filters.task.casefold() in episode.task.casefold()
                            for episode in self._episodes.values()
                        )
                    ),
                )
            )

    def summarize_records(
        self, *, scope: DatasetPageScope, filters: DatasetPageFilters
    ) -> DatasetPageSummaryCounts:
        records = self.list_records(scope=scope, filters=filters)
        return DatasetPageSummaryCounts(
            dataset_count=len(records),
            episode_count=sum(int(record.episode_count) for record in records),
            pending_review_version_count=sum(
                int(record.pending_review_version_count) for record in records
            ),
            returned_version_count=sum(int(record.returned_version_count) for record in records),
            actionable_draft_count=sum(int(record.actionable_draft_count) for record in records),
        )

    def list_facet_rows(
        self, *, scope: DatasetPageScope, filters: DatasetPageFilters
    ) -> tuple[DatasetPageFacetRow, ...]:
        return tuple(
            DatasetPageFacetRow(
                robot_id=record.metadata.robot_id,
                robot_model_id=record.metadata.robot_model_id,
                task=record.metadata.task,
                labels=tuple(record.labels),
                scene=record.metadata.scene,
                asset_state=record.metadata.asset_state,
                storage_class=record.metadata.storage_class,
                channels=tuple(record.metadata.channels),
            )
            for record in self.list_records(scope=scope, filters=filters)
        )

    def list_record_keys(
        self, *, scope: DatasetPageScope, filters: DatasetPageFilters
    ) -> tuple[DatasetPageRecordKey, ...]:
        return tuple(
            DatasetPageRecordKey(
                dataset_id=record.dataset_id,
                etag=record.etag,
                name=record.name,
                created_at=record.created_at,
                activity_at=record.activity_at,
            )
            for record in self.list_records(scope=scope, filters=filters)
        )

    def get_records_by_ids(
        self, *, scope: DatasetPageScope, dataset_ids: Sequence[str]
    ) -> dict[str, DatasetPageRecord]:
        if not dataset_ids:
            return {}
        with self._lock:
            result: dict[str, DatasetPageRecord] = {}
            for dataset_id in dataset_ids:
                record = self._records.get(_key(scope, dataset_id))
                if record is not None:
                    result[dataset_id] = record
            return result

    def get_record(self, *, scope: DatasetPageScope, dataset_id: str) -> DatasetPageRecord | None:
        with self._lock:
            return self._records.get(_key(scope, dataset_id))

    def get_version(
        self, *, scope: DatasetPageScope, dataset_id: str, version_id: str
    ) -> DatasetPageVersion | None:
        with self._lock:
            return self._versions.get(_version_key(scope, dataset_id, version_id))

    def list_versions(
        self,
        *,
        scope: DatasetPageScope,
        dataset_id: str,
        filters: DatasetPageVersionFilters,
    ) -> tuple[DatasetPageVersion, ...]:
        with self._lock:
            return tuple(
                version
                for version in self._versions.values()
                if version.scope == scope
                and version.dataset_id == dataset_id
                and (
                    filters.include_internal
                    or not version.version_id.startswith(("version_lance_", "version_cv_"))
                )
                and _matches_version(version, filters)
            )

    def working_version_id(self, *, scope: DatasetPageScope, dataset_id: str) -> str | None:
        with self._lock:
            candidates = [
                v
                for v in self._versions.values()
                if v.scope == scope
                and v.dataset_id == dataset_id
                and v.status == "READY"
                and v.version_id.startswith(("version_lance_", "version_cv_"))
            ]
            return (
                max(candidates, key=lambda v: (v.created_at, v.version_id)).version_id
                if candidates
                else None
            )

    def detail_facts(
        self, *, scope: DatasetPageScope, dataset_id: str
    ) -> DatasetPageDetailFacts | None:
        with self._lock:
            return self._detail_facts.get(_key(scope, dataset_id))

    def schema_summary(
        self, *, scope: DatasetPageScope, dataset_id: str, version_id: str
    ) -> DatasetPageVersionSchemaSummary | None:
        with self._lock:
            return self._schema_summaries.get(_version_key(scope, dataset_id, version_id))

    def list_source_provenance(
        self,
        *,
        scope: DatasetPageScope,
        dataset_id: str,
        version_id: str,
        filters: DatasetPageSourceProvenanceFilters,
    ) -> tuple[DatasetPageSourceProvenance, ...]:
        with self._lock:
            return tuple(
                item
                for item in self._source_provenance.values()
                if item.scope == scope
                and item.dataset_id == dataset_id
                and item.version_id == version_id
                and _matches_source_provenance(item, filters)
            )

    def capacity_facts(
        self, *, scope: DatasetPageScope, dataset_id: str, version_id: str
    ) -> DatasetPageVersionCapacityFacts | None:
        with self._lock:
            return self._capacity_facts.get(_version_key(scope, dataset_id, version_id))

    def list_episodes(
        self,
        *,
        scope: DatasetPageScope,
        dataset_id: str,
        version_id: str,
        filters: DatasetPageEpisodeFilters,
    ) -> tuple[DatasetPageEpisodeRecord, ...]:
        with self._lock:
            return tuple(
                item
                for item in self._episodes.values()
                if item.scope == scope
                and item.dataset_id == dataset_id
                and item.version_id == version_id
                and _matches_episode(item, filters)
            )

    def list_episode_keys(
        self,
        *,
        scope: DatasetPageScope,
        dataset_id: str,
        version_id: str,
        filters: DatasetPageEpisodeFilters,
    ) -> tuple[DatasetPageEpisodeKey, ...]:
        return tuple(
            DatasetPageEpisodeKey(
                episode_id=item.episode_id,
                revision_id=item.selected_revision.revision_id,
                ordinal=item.selected_revision.ordinal,
                started_at_ns=item.started_at_ns,
            )
            for item in self.list_episodes(
                scope=scope,
                dataset_id=dataset_id,
                version_id=version_id,
                filters=filters,
            )
        )

    def get_episodes_by_ids(
        self,
        *,
        scope: DatasetPageScope,
        dataset_id: str,
        version_id: str,
        episode_ids: Sequence[str],
    ) -> dict[str, DatasetPageEpisodeRecord]:
        if not episode_ids:
            return {}
        with self._lock:
            result: dict[str, DatasetPageEpisodeRecord] = {}
            for episode_id in episode_ids:
                item = self._episodes.get(
                    (*_version_key(scope, dataset_id, version_id), episode_id)
                )
                if item is not None:
                    result[episode_id] = item
            return result

    def content_projection(
        self, *, scope: DatasetPageScope, dataset_id: str, version_id: str
    ) -> DatasetPageVersionContentProjection | None:
        with self._lock:
            return self._content_projections.get(_version_key(scope, dataset_id, version_id))

    def episode_revision(
        self, *, scope: DatasetPageScope, dataset_id: str, version_id: str, revision_id: str
    ) -> DatasetPageEpisodeRevision | None:
        with self._lock:
            return self._episode_revisions.get(
                _revision_key(scope, dataset_id, version_id, revision_id)
            )

    def find_rollout_revisions(
        self, *, scope: DatasetPageScope, dataset_id: str, version_id: str, rollout_id: str
    ) -> tuple[DatasetPageEpisodeRevision, ...]:
        with self._lock:
            return tuple(
                revision
                for revision in self.list_episode_revisions(
                    scope=scope, dataset_id=dataset_id, version_id=version_id
                )
                if any(
                    binding is not None and binding.rollout_id == rollout_id
                    for stream in revision.streams
                    for binding in (
                        stream.package_binding,
                        stream.data_binding,
                        stream.aligned_media_binding,
                    )
                )
            )[:2]

    def list_episode_revisions(
        self, *, scope: DatasetPageScope, dataset_id: str, version_id: str
    ) -> tuple[DatasetPageEpisodeRevision, ...]:
        prefix = _version_key(scope, dataset_id, version_id)
        with self._lock:
            return tuple(
                revision for key, revision in self._episode_revisions.items() if key[:5] == prefix
            )

    def list_episode_revision_history(
        self, *, scope: DatasetPageScope, dataset_id: str, episode_id: str
    ) -> tuple[DatasetPageEpisodeRevisionHistoryItem, ...]:
        with self._lock:
            history: list[DatasetPageEpisodeRevisionHistoryItem] = []
            for episode in self._episodes.values():
                if (
                    episode.scope != scope
                    or episode.dataset_id != dataset_id
                    or episode.episode_id != episode_id
                ):
                    continue
                revision = self._episode_revisions.get(
                    _revision_key(
                        scope,
                        dataset_id,
                        episode.version_id,
                        episode.selected_revision.revision_id,
                    )
                )
                version = self._versions.get(_version_key(scope, dataset_id, episode.version_id))
                if revision is None or version is None:
                    raise RuntimeError("episode revision history projection is inconsistent")
                history.append(_episode_revision_history_item(version, revision))
            return tuple(history)

    def schema_detail(
        self, *, scope: DatasetPageScope, dataset_id: str, version_id: str
    ) -> DatasetPageVersionSchemaDetail | None:
        with self._lock:
            return self._schema_details.get(_version_key(scope, dataset_id, version_id))

    def list_manifest_entries(
        self, *, scope: DatasetPageScope, dataset_id: str, version_id: str
    ) -> tuple[DatasetPageManifestEntry, ...]:
        with self._lock:
            prefix = _version_key(scope, dataset_id, version_id)
            return tuple(item for key, item in self._manifest_entries.items() if key[:5] == prefix)

    def list_required_storage(
        self, *, scope: DatasetPageScope, dataset_id: str, version_id: str
    ) -> tuple[DatasetPageRequiredStorageItem, ...]:
        with self._lock:
            return tuple(
                item
                for item in self._required_storage.values()
                if item.scope == scope
                and item.dataset_id == dataset_id
                and item.version_id == version_id
            )

    def list_operational_inventory(
        self,
        *,
        scope: DatasetPageScope,
        dataset_id: str,
        version_id: str,
        operational_revision: str,
    ) -> tuple[DatasetPageOperationalInventoryItem, ...]:
        with self._lock:
            return tuple(
                item
                for item in self._operational_inventory.values()
                if item.scope == scope
                and item.dataset_id == dataset_id
                and item.version_id == version_id
                and item.operational_revision == operational_revision
            )

    def get_async_job(self, *, scope: DatasetPageScope, job_id: str) -> DatasetPageAsyncJob | None:
        with self._lock:
            stored = self._jobs.get(job_id)
            return stored[1] if stored is not None and stored[0] == scope else None

    def apply_review_approval(
        self,
        *,
        expected_version_etag: str,
        expected_dataset_etag: str,
        previous_version: DatasetPageReviewingVersion,
        next_version: DatasetPageReviewingVersion,
        next_record: DatasetPageRecord,
        decision: DatasetPageReviewDecision,
        job: DatasetPageAsyncJob,
        audit_event: DatasetPageAuditEvent,
    ) -> None:
        version_key = _version_key(
            previous_version.scope, previous_version.dataset_id, previous_version.version_id
        )
        record_key = _key(previous_version.scope, previous_version.dataset_id)
        with self._lock:
            current = self._versions.get(version_key)
            record = self._records.get(record_key)
            if (
                current is None
                or current.etag != expected_version_etag
                or record is None
                or record.etag != expected_dataset_etag
            ):
                raise DatasetPagePreconditionError
            self._versions[version_key] = next_version
            self._records[record_key] = next_record
            self._review_decisions[(*version_key, decision.id)] = decision
            self._jobs[job.job_id] = (previous_version.scope, job)
            self.audit_events.append(audit_event)

    def apply_review_return(
        self,
        *,
        expected_version_etag: str,
        expected_dataset_etag: str,
        previous_version: DatasetPageReviewingVersion,
        next_version: DatasetPageReturnedVersion,
        next_record: DatasetPageRecord,
        decision: DatasetPageReviewDecision,
        findings: tuple[DatasetPageReviewFinding, ...],
        successor_draft_id: str,
        supersedes_draft_id: str,
        episode_updates: tuple[DatasetPageEpisodeRecord, ...],
        audit_event: DatasetPageAuditEvent,
    ) -> None:
        version_key = _version_key(
            previous_version.scope, previous_version.dataset_id, previous_version.version_id
        )
        record_key = _key(previous_version.scope, previous_version.dataset_id)
        with self._lock:
            current = self._versions.get(version_key)
            record = self._records.get(record_key)
            if (
                current is None
                or current.etag != expected_version_etag
                or record is None
                or record.etag != expected_dataset_etag
            ):
                raise DatasetPagePreconditionError
            self._versions[version_key] = next_version
            self._records[record_key] = next_record
            self._review_decisions[(*version_key, decision.id)] = decision
            self._successor_drafts[(*version_key, successor_draft_id)] = (
                supersedes_draft_id,
                decision.id,
            )
            for finding in findings:
                self._review_findings[(*version_key, finding.id)] = finding
            for episode in episode_updates:
                self._episodes[
                    _episode_key(
                        episode.scope, episode.dataset_id, episode.version_id, episode.episode_id
                    )
                ] = episode
            self.audit_events.append(audit_event)

    def create_async_job(
        self,
        *,
        scope: DatasetPageScope,
        dataset_id: str,
        version_id: str,
        job: DatasetPageAsyncJob,
        audit_event: DatasetPageAuditEvent,
    ) -> None:
        with self._lock:
            if _version_key(scope, dataset_id, version_id) not in self._versions:
                raise DatasetPagePreconditionError
            if job.job_id in self._jobs:
                raise DatasetPageDuplicateError
            self._jobs[job.job_id] = (scope, job)
            self.audit_events.append(audit_event)

    def create_record(
        self, *, record: DatasetPageRecord, audit_event: DatasetPageAuditEvent
    ) -> DatasetPageRecord:
        key = _key(record.scope, record.dataset_id)
        with self._lock:
            if key in self._records or any(
                candidate.scope == record.scope
                and candidate.name.casefold() == record.name.casefold()
                for candidate in self._records.values()
            ):
                raise DatasetPageDuplicateError
            self._records[key] = record
            self.audit_events.append(audit_event)
        return record

    def append_audit(self, event: DatasetPageAuditEvent) -> None:
        with self._lock:
            self.audit_events.append(event)
