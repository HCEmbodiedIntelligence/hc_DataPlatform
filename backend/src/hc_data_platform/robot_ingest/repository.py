"""Repository contracts, row hydrators, and adapter re-exports for P04 robot ingest."""

from __future__ import annotations

from .internal.repository_contracts import (
    AuthenticationResult as AuthenticationResult,
)
from .internal.repository_contracts import (
    DbApiConnection as DbApiConnection,
)
from .internal.repository_contracts import (
    DbApiCursor as DbApiCursor,
)
from .internal.repository_contracts import (
    RobotIngestConflict as RobotIngestConflict,
)
from .internal.repository_contracts import (
    RobotIngestIdentityMissing as RobotIngestIdentityMissing,
)
from .internal.repository_contracts import (
    RobotIngestRepository as RobotIngestRepository,
)
from .internal.repository_contracts import (
    _CredentialRecord as _CredentialRecord,
)
from .internal.repository_contracts import (
    _document as _document,
)
from .internal.repository_contracts import (
    _json as _json,
)
from .internal.repository_contracts import (
    _require_writable_upload as _require_writable_upload,
)
from .internal.repository_contracts import (
    _row as _row,
)
from .internal.repository_memory import (
    InMemoryRobotIngestRepository as InMemoryRobotIngestRepository,
)
from .internal.repository_postgres import (
    PostgresRobotIngestRepository as PostgresRobotIngestRepository,
)
