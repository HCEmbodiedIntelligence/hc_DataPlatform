"""Application service orchestrating robot ingest identities, credentials, and uploads."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime, timezone
from uuid import NAMESPACE_URL, uuid5

from hc_data_platform.capture_schemes.ports import RecordingPlans
from hc_data_platform.object_storage.memory import InMemoryObjectStorage
from hc_data_platform.object_storage.ports import ObjectStoragePort

from .episode_delivery import EpisodeDeliveries
from .internal.adapters import RobotFormatAdapterRegistry
from .repository import (
    InMemoryRobotIngestRepository,
    RobotIngestRepository,
)

Clock = Callable[[], datetime]
_TOKEN_PATTERN = re.compile(r"^hcri_([0-9a-f]{32})\.([A-Za-z0-9_-]{32,256})$")
_UPLOAD_NAMESPACE = uuid5(NAMESPACE_URL, "hc-data-platform/robot-ingest/upload")
_JOB_NAMESPACE = uuid5(NAMESPACE_URL, "hc-data-platform/robot-ingest/collection-job")
_RAW_NAMESPACE = uuid5(NAMESPACE_URL, "hc-data-platform/robot-ingest/raw-source")
from .internal.identity_service import _RobotIdentityServiceMixin
from .internal.upload_service import (
    _manifest_fingerprint as _manifest_fingerprint,
)
from .internal.upload_service import (
    _replace_asset as _replace_asset,
)
from .internal.upload_service import (
    _RobotUploadServiceMixin,
)
from .internal.upload_service import (
    _storage_prefix as _storage_prefix,
)
from .internal.upload_service import (
    _validate_time_filter as _validate_time_filter,
)


class RobotIngestService(_RobotIdentityServiceMixin, _RobotUploadServiceMixin):
    def __init__(
        self,
        repository: RobotIngestRepository,
        storage: ObjectStoragePort,
        *,
        credential_hmac_key: str,
        adapters: RobotFormatAdapterRegistry | None = None,
        capture_plans: RecordingPlans | None = None,
        episode_deliveries: EpisodeDeliveries | None = None,
        clock: Clock = lambda: datetime.now(timezone.utc),
    ) -> None:
        if len(credential_hmac_key) < 16:
            raise ValueError("robot credential HMAC key must contain at least 16 characters")
        self.repository = repository
        self.storage = storage
        self.adapters = adapters or RobotFormatAdapterRegistry()
        self.episode_deliveries = episode_deliveries
        self._credential_key = credential_hmac_key.encode("utf-8")
        from .internal.credential_vault import CredentialVault

        self._credential_vault = CredentialVault(self._credential_key)
        self._clock = clock
        from .connections import Connections

        self.connections = Connections(self, capture_plans=capture_plans)

    @classmethod
    def in_memory(
        cls,
        *,
        repository: InMemoryRobotIngestRepository | None = None,
        storage: InMemoryObjectStorage | None = None,
        credential_hmac_key: str = "robot-ingest-local-hmac-key",
        clock: Clock = lambda: datetime.now(timezone.utc),
    ) -> RobotIngestService:
        return cls(
            repository or InMemoryRobotIngestRepository(),
            storage or InMemoryObjectStorage(),
            credential_hmac_key=credential_hmac_key,
            clock=clock,
        )
