"""Version-aware S3 snapshot and encrypted portable object backup artifacts.

The adapter reads immutable S3 object versions, hashes the exact bytes behind
each ``VersionId``, and verifies that the current version set is unchanged
across the maintenance window.  Portable artifacts are deterministic tar/zstd
segments wrapped by an external age X25519 implementation.  Only ciphertext
and owner-only checkpoints are ever persisted.
"""

from __future__ import annotations

from hc_backup.internal.objects_age import (
    AgeCliDecryptor as AgeCliDecryptor,
)
from hc_backup.internal.objects_age import (
    AgeCliEncryptor as AgeCliEncryptor,
)
from hc_backup.internal.objects_backup import (
    S3ObjectBackupAdapter as S3ObjectBackupAdapter,
)
from hc_backup.internal.objects_contracts import (
    AgeDecryptedReader as AgeDecryptedReader,
)
from hc_backup.internal.objects_contracts import (
    AgeEncryptedWriter as AgeEncryptedWriter,
)
from hc_backup.internal.objects_contracts import (
    AgeRecipient as AgeRecipient,
)
from hc_backup.internal.objects_contracts import (
    AgeToolchain as AgeToolchain,
)
from hc_backup.internal.objects_contracts import (
    ObjectBackupArtifact as ObjectBackupArtifact,
)
from hc_backup.internal.objects_contracts import (
    ObjectBackupError as ObjectBackupError,
)
from hc_backup.internal.objects_contracts import (
    ObjectBackupVerificationReport as ObjectBackupVerificationReport,
)
from hc_backup.internal.objects_contracts import (
    ObjectInventoryArtifact as ObjectInventoryArtifact,
)
from hc_backup.internal.objects_contracts import (
    ObjectInventoryHeader as ObjectInventoryHeader,
)
from hc_backup.internal.objects_contracts import (
    ObjectInventoryRecord as ObjectInventoryRecord,
)
from hc_backup.internal.objects_contracts import (
    ObjectRestoreReport as ObjectRestoreReport,
)
from hc_backup.internal.objects_contracts import (
    PortableObjectPartArtifact as PortableObjectPartArtifact,
)
from hc_backup.internal.objects_contracts import (
    PortableObjectSegment as PortableObjectSegment,
)
from hc_backup.internal.objects_contracts import (
    S3ObjectRestoreClient as S3ObjectRestoreClient,
)
from hc_backup.internal.objects_contracts import (
    S3VersionClient as S3VersionClient,
)
from hc_backup.internal.objects_contracts import (
    SafeIdentifier as SafeIdentifier,
)
from hc_backup.internal.objects_restore import (
    S3ObjectRestoreAdapter as S3ObjectRestoreAdapter,
)
from hc_backup.internal.objects_verifier import (
    ObjectBackupVerifier as ObjectBackupVerifier,
)
