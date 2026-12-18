"""Repository contracts, row hydrators, and adapter re-exports for P05."""

from __future__ import annotations

from .internal.repository_contracts import (
    ConnectionFactory as ConnectionFactory,
)
from .internal.repository_contracts import (
    DatasetPageAuditEvent as DatasetPageAuditEvent,
)
from .internal.repository_contracts import (
    DatasetPageDuplicateError as DatasetPageDuplicateError,
)
from .internal.repository_contracts import (
    DatasetPageEpisodeFilters as DatasetPageEpisodeFilters,
)
from .internal.repository_contracts import (
    DatasetPageEpisodeKey as DatasetPageEpisodeKey,
)
from .internal.repository_contracts import (
    DatasetPageFacetRow as DatasetPageFacetRow,
)
from .internal.repository_contracts import (
    DatasetPageFilters as DatasetPageFilters,
)
from .internal.repository_contracts import (
    DatasetPagePreconditionError as DatasetPagePreconditionError,
)
from .internal.repository_contracts import (
    DatasetPageRecordKey as DatasetPageRecordKey,
)
from .internal.repository_contracts import (
    DatasetPageRepository as DatasetPageRepository,
)
from .internal.repository_contracts import (
    DatasetPageSourceProvenanceFilters as DatasetPageSourceProvenanceFilters,
)
from .internal.repository_contracts import (
    DatasetPageSummaryCounts as DatasetPageSummaryCounts,
)
from .internal.repository_contracts import (
    DatasetPageVersionFilters as DatasetPageVersionFilters,
)
from .internal.repository_contracts import (
    DbApiConnection as DbApiConnection,
)
from .internal.repository_contracts import (
    DbApiCursor as DbApiCursor,
)
from .internal.repository_contracts import (
    _async_job as _async_job,
)
from .internal.repository_contracts import (
    _capacity_facts as _capacity_facts,
)
from .internal.repository_contracts import (
    _content_projection as _content_projection,
)
from .internal.repository_contracts import (
    _decode_json as _decode_json,
)
from .internal.repository_contracts import (
    _detail_facts as _detail_facts,
)
from .internal.repository_contracts import (
    _document as _document,
)
from .internal.repository_contracts import (
    _episode as _episode,
)
from .internal.repository_contracts import (
    _episode_key as _episode_key,
)
from .internal.repository_contracts import (
    _episode_revision as _episode_revision,
)
from .internal.repository_contracts import (
    _episode_revision_history_item as _episode_revision_history_item,
)
from .internal.repository_contracts import (
    _inventory_key as _inventory_key,
)
from .internal.repository_contracts import (
    _key as _key,
)
from .internal.repository_contracts import (
    _manifest_entry as _manifest_entry,
)
from .internal.repository_contracts import (
    _manifest_entry_key as _manifest_entry_key,
)
from .internal.repository_contracts import (
    _matches as _matches,
)
from .internal.repository_contracts import (
    _matches_episode as _matches_episode,
)
from .internal.repository_contracts import (
    _matches_source_provenance as _matches_source_provenance,
)
from .internal.repository_contracts import (
    _matches_version as _matches_version,
)
from .internal.repository_contracts import (
    _operational_inventory as _operational_inventory,
)
from .internal.repository_contracts import (
    _provenance_key as _provenance_key,
)
from .internal.repository_contracts import (
    _record as _record,
)
from .internal.repository_contracts import (
    _required_storage as _required_storage,
)
from .internal.repository_contracts import (
    _revision_key as _revision_key,
)
from .internal.repository_contracts import (
    _row as _row,
)
from .internal.repository_contracts import (
    _schema_detail as _schema_detail,
)
from .internal.repository_contracts import (
    _schema_summary as _schema_summary,
)
from .internal.repository_contracts import (
    _source_provenance as _source_provenance,
)
from .internal.repository_contracts import (
    _storage_key as _storage_key,
)
from .internal.repository_contracts import (
    _version as _version,
)
from .internal.repository_contracts import (
    _version_key as _version_key,
)
from .repository_memory import (
    InMemoryDatasetPageRepository as InMemoryDatasetPageRepository,
)
from .repository_postgres import (
    PostgresDatasetPageRepository as PostgresDatasetPageRepository,
)
