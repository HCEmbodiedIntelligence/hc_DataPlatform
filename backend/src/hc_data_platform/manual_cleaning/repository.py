"""Repository contracts, in-memory store, and PostgreSQL re-exports for P09."""

from __future__ import annotations

_MAX_SOURCE_TEXT = 256
_MAX_DETAIL_JSON = 1024

from .internal.repository_contracts import (
    ConnectionFactory as ConnectionFactory,
)
from .internal.repository_contracts import (
    DbApiConnection as DbApiConnection,
)
from .internal.repository_contracts import (
    DbApiCursor as DbApiCursor,
)
from .internal.repository_contracts import (
    ManualIssueDuplicateError as ManualIssueDuplicateError,
)
from .internal.repository_contracts import (
    ManualIssueFilters as ManualIssueFilters,
)
from .internal.repository_contracts import (
    ManualIssuePreconditionError as ManualIssuePreconditionError,
)
from .internal.repository_contracts import (
    ManualIssueRepository as ManualIssueRepository,
)
from .internal.repository_memory import (
    InMemoryManualIssueRepository as InMemoryManualIssueRepository,
)
from .internal.repository_postgres import (
    PostgresManualIssueRepository as PostgresManualIssueRepository,
)
