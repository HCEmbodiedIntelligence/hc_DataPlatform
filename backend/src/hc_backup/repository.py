"""Independent S3 and filesystem repositories for platform backups."""

from __future__ import annotations

from hc_backup.internal.repository_contracts import (
    BackupManifestRepository as BackupManifestRepository,
)
from hc_backup.internal.repository_contracts import (
    BackupPayloadRepository as BackupPayloadRepository,
)
from hc_backup.internal.repository_contracts import (
    BackupRepositoryError as BackupRepositoryError,
)
from hc_backup.internal.repository_contracts import (
    LockedRepositoryConfig as LockedRepositoryConfig,
)
from hc_backup.internal.repository_contracts import (
    RepositoryMultipartState as RepositoryMultipartState,
)
from hc_backup.internal.repository_contracts import (
    RepositorySignedManifestArtifacts as RepositorySignedManifestArtifacts,
)
from hc_backup.internal.repository_contracts import (
    RepositoryStoredObject as RepositoryStoredObject,
)
from hc_backup.internal.repository_contracts import (
    RepositoryUploadCheckpoint as RepositoryUploadCheckpoint,
)
from hc_backup.internal.repository_contracts import (
    RepositoryUploadSource as RepositoryUploadSource,
)
from hc_backup.internal.repository_contracts import (
    RepositoryVerifiedBackup as RepositoryVerifiedBackup,
)
from hc_backup.internal.repository_contracts import (
    RepositoryVerifiedManifest as RepositoryVerifiedManifest,
)
from hc_backup.internal.repository_contracts import (
    S3BackupManifestRepository as S3BackupManifestRepository,
)
from hc_backup.internal.repository_contracts import (
    S3Client as S3Client,
)
from hc_backup.internal.repository_contracts import (
    S3WholeBackupClient as S3WholeBackupClient,
)
from hc_backup.internal.repository_files import (
    FunctionalFileBackupRepository as FunctionalFileBackupRepository,
)
from hc_backup.internal.repository_files import (
    FunctionalFileRepositoryConfig as FunctionalFileRepositoryConfig,
)
from hc_backup.internal.repository_s3_locked import (
    S3LockedBackupRepository as S3LockedBackupRepository,
)
