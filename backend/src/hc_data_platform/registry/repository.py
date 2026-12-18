"""Repository contracts, row hydrators, and adapter re-exports for P14 robot model registry."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .internal.postgres_assets import _PostgresRegistryAssetsMixin
from .internal.postgres_models import _PostgresRegistryModelsMixin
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
    RegistryAuditEvent as RegistryAuditEvent,
)
from .internal.repository_contracts import (
    RegistryRepository as RegistryRepository,
)
from .internal.repository_contracts import (
    RobotModelAssetUploadFileRecord as RobotModelAssetUploadFileRecord,
)
from .internal.repository_contracts import (
    RobotModelAssetUploadRecord as RobotModelAssetUploadRecord,
)
from .internal.repository_contracts import (
    RobotModelImportCleanup as RobotModelImportCleanup,
)
from .internal.repository_contracts import (
    RobotModelPublishPreflightRecord as RobotModelPublishPreflightRecord,
)
from .internal.repository_contracts import (
    _asset as _asset,
)
from .internal.repository_contracts import (
    _asset_upload_file as _asset_upload_file,
)
from .internal.repository_contracts import (
    _blocked_reasons as _blocked_reasons,
)
from .internal.repository_contracts import (
    _joint_mapping_hash as _joint_mapping_hash,
)
from .internal.repository_contracts import (
    _publish_preflight as _publish_preflight,
)
from .internal.repository_contracts import (
    _row as _row,
)
from .internal.repository_contracts import (
    _version as _version,
)


class PostgresRegistryRepository(_PostgresRegistryModelsMixin, _PostgresRegistryAssetsMixin):
    """RLS-compatible PostgreSQL repository for P14 registry reads and audit facts."""

    def __init__(
        self,
        connection_factory: ConnectionFactory,
        *,
        binding_usage: Callable[[Any, str, str], bool],
    ) -> None:
        self._connection_factory = connection_factory
        self._binding_usage = binding_usage
