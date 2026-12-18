"""P05 dataset-page wire and persistence models.

The page contract is deliberately distinct from the lower-level Lance catalog.  A
dataset may exist before it has an immutable Lance version, so this registry owns
the user-visible dataset identity and safe page projections.
"""

from __future__ import annotations

from .internal.models_base import (
    CreateDatasetCommand as CreateDatasetCommand,
)
from .internal.models_base import (
    DatasetFolderPath as DatasetFolderPath,
)
from .internal.models_base import (
    DatasetFolderSegment as DatasetFolderSegment,
)
from .internal.models_base import (
    DatasetId as DatasetId,
)
from .internal.models_base import (
    DatasetPageActor as DatasetPageActor,
)
from .internal.models_base import (
    DatasetPageAllowedAction as DatasetPageAllowedAction,
)
from .internal.models_base import (
    DatasetPageBlockedReason as DatasetPageBlockedReason,
)
from .internal.models_base import (
    DatasetPageBootstrapData as DatasetPageBootstrapData,
)
from .internal.models_base import (
    DatasetPageBootstrapEnvelope as DatasetPageBootstrapEnvelope,
)
from .internal.models_base import (
    DatasetPageCapabilities as DatasetPageCapabilities,
)
from .internal.models_base import (
    DatasetPageCapabilitiesEnvelope as DatasetPageCapabilitiesEnvelope,
)
from .internal.models_base import (
    DatasetPageContentReference as DatasetPageContentReference,
)
from .internal.models_base import (
    DatasetPageContentSnapshot as DatasetPageContentSnapshot,
)
from .internal.models_base import (
    DatasetPageCurrentReadyVersion as DatasetPageCurrentReadyVersion,
)
from .internal.models_base import (
    DatasetPageDataset as DatasetPageDataset,
)
from .internal.models_base import (
    DatasetPageDatasetEnvelope as DatasetPageDatasetEnvelope,
)
from .internal.models_base import (
    DatasetPageDetailFacts as DatasetPageDetailFacts,
)
from .internal.models_base import (
    DatasetPageDetailSummary as DatasetPageDetailSummary,
)
from .internal.models_base import (
    DatasetPageEpisodeListEnvelope as DatasetPageEpisodeListEnvelope,
)
from .internal.models_base import (
    DatasetPageEpisodeListItem as DatasetPageEpisodeListItem,
)
from .internal.models_base import (
    DatasetPageEpisodeRecord as DatasetPageEpisodeRecord,
)
from .internal.models_base import (
    DatasetPageFacets as DatasetPageFacets,
)
from .internal.models_base import (
    DatasetPageFacetsEnvelope as DatasetPageFacetsEnvelope,
)
from .internal.models_base import (
    DatasetPageFacetValue as DatasetPageFacetValue,
)
from .internal.models_base import (
    DatasetPageInfo as DatasetPageInfo,
)
from .internal.models_base import (
    DatasetPageListEnvelope as DatasetPageListEnvelope,
)
from .internal.models_base import (
    DatasetPageListItem as DatasetPageListItem,
)
from .internal.models_base import (
    DatasetPageManifestSummary as DatasetPageManifestSummary,
)
from .internal.models_base import (
    DatasetPageMeta as DatasetPageMeta,
)
from .internal.models_base import (
    DatasetPageMetadata as DatasetPageMetadata,
)
from .internal.models_base import (
    DatasetPageMutationRecord as DatasetPageMutationRecord,
)
from .internal.models_base import (
    DatasetPageReadyVersion as DatasetPageReadyVersion,
)
from .internal.models_base import (
    DatasetPageRecord as DatasetPageRecord,
)
from .internal.models_base import (
    DatasetPageReturnedVersion as DatasetPageReturnedVersion,
)
from .internal.models_base import (
    DatasetPageReviewingVersion as DatasetPageReviewingVersion,
)
from .internal.models_base import (
    DatasetPageRevisionSnapshotReference as DatasetPageRevisionSnapshotReference,
)
from .internal.models_base import (
    DatasetPageScope as DatasetPageScope,
)
from .internal.models_base import (
    DatasetPageSourceProvenance as DatasetPageSourceProvenance,
)
from .internal.models_base import (
    DatasetPageSourceProvenanceListEnvelope as DatasetPageSourceProvenanceListEnvelope,
)
from .internal.models_base import (
    DatasetPageSummary as DatasetPageSummary,
)
from .internal.models_base import (
    DatasetPageSummaryEnvelope as DatasetPageSummaryEnvelope,
)
from .internal.models_base import (
    DatasetPageVersion as DatasetPageVersion,
)
from .internal.models_base import (
    DatasetPageVersionCapacityEnvelope as DatasetPageVersionCapacityEnvelope,
)
from .internal.models_base import (
    DatasetPageVersionCapacityFacts as DatasetPageVersionCapacityFacts,
)
from .internal.models_base import (
    DatasetPageVersionIdentity as DatasetPageVersionIdentity,
)
from .internal.models_base import (
    DatasetPageVersionListEnvelope as DatasetPageVersionListEnvelope,
)
from .internal.models_base import (
    DatasetPageVersionSchemaSummary as DatasetPageVersionSchemaSummary,
)
from .internal.models_base import (
    DatasetPageVersionSchemaSummaryEnvelope as DatasetPageVersionSchemaSummaryEnvelope,
)
from .internal.models_base import (
    DatasetVersionId as DatasetVersionId,
)
from .internal.models_base import (
    DatasetWorkflowState as DatasetWorkflowState,
)
from .internal.models_base import (
    DecimalString as DecimalString,
)
from .internal.models_base import (
    DraftId as DraftId,
)
from .internal.models_base import (
    EpisodeId as EpisodeId,
)
from .internal.models_base import (
    EpisodeRevisionId as EpisodeRevisionId,
)
from .internal.models_base import (
    ReviewDecisionId as ReviewDecisionId,
)
from .internal.models_base import (
    ReviewFindingId as ReviewFindingId,
)
from .internal.models_base import (
    _DatasetPageModel as _DatasetPageModel,
)
from .internal.models_review import (
    DatasetIngestViewerTarget as DatasetIngestViewerTarget,
)
from .internal.models_review import (
    DatasetPageApproveReviewCommand as DatasetPageApproveReviewCommand,
)
from .internal.models_review import (
    DatasetPageApproveReviewMutationRecord as DatasetPageApproveReviewMutationRecord,
)
from .internal.models_review import (
    DatasetPageApproveReviewOutputVersion as DatasetPageApproveReviewOutputVersion,
)
from .internal.models_review import (
    DatasetPageApproveReviewResult as DatasetPageApproveReviewResult,
)
from .internal.models_review import (
    DatasetPageAsyncJob as DatasetPageAsyncJob,
)
from .internal.models_review import (
    DatasetPageAsyncJobMutationRecord as DatasetPageAsyncJobMutationRecord,
)
from .internal.models_review import (
    DatasetPageDeletionAsyncImpact as DatasetPageDeletionAsyncImpact,
)
from .internal.models_review import (
    DatasetPageDeletionCheck as DatasetPageDeletionCheck,
)
from .internal.models_review import (
    DatasetPageDeletionPreflight as DatasetPageDeletionPreflight,
)
from .internal.models_review import (
    DatasetPageDeletionPreflightCommand as DatasetPageDeletionPreflightCommand,
)
from .internal.models_review import (
    DatasetPageDiffJobCommand as DatasetPageDiffJobCommand,
)
from .internal.models_review import (
    DatasetPageEpisodeAlignedMediaBinding as DatasetPageEpisodeAlignedMediaBinding,
)
from .internal.models_review import (
    DatasetPageEpisodeDataBinding as DatasetPageEpisodeDataBinding,
)
from .internal.models_review import (
    DatasetPageEpisodePackageBinding as DatasetPageEpisodePackageBinding,
)
from .internal.models_review import (
    DatasetPageEpisodeRevision as DatasetPageEpisodeRevision,
)
from .internal.models_review import (
    DatasetPageEpisodeRevisionEnvelope as DatasetPageEpisodeRevisionEnvelope,
)
from .internal.models_review import (
    DatasetPageEpisodeRevisionHistoryEnvelope as DatasetPageEpisodeRevisionHistoryEnvelope,
)
from .internal.models_review import (
    DatasetPageEpisodeRevisionHistoryItem as DatasetPageEpisodeRevisionHistoryItem,
)
from .internal.models_review import (
    DatasetPageEpisodeStream as DatasetPageEpisodeStream,
)
from .internal.models_review import (
    DatasetPageJobAccepted as DatasetPageJobAccepted,
)
from .internal.models_review import (
    DatasetPageManifestEntry as DatasetPageManifestEntry,
)
from .internal.models_review import (
    DatasetPageOperationalInventoryEnvelope as DatasetPageOperationalInventoryEnvelope,
)
from .internal.models_review import (
    DatasetPageOperationalInventoryItem as DatasetPageOperationalInventoryItem,
)
from .internal.models_review import (
    DatasetPageRequiredStorageEnvelope as DatasetPageRequiredStorageEnvelope,
)
from .internal.models_review import (
    DatasetPageRequiredStorageItem as DatasetPageRequiredStorageItem,
)
from .internal.models_review import (
    DatasetPageReturnReviewCommand as DatasetPageReturnReviewCommand,
)
from .internal.models_review import (
    DatasetPageReturnReviewData as DatasetPageReturnReviewData,
)
from .internal.models_review import (
    DatasetPageReturnReviewEnvelope as DatasetPageReturnReviewEnvelope,
)
from .internal.models_review import (
    DatasetPageReturnReviewFindingCommand as DatasetPageReturnReviewFindingCommand,
)
from .internal.models_review import (
    DatasetPageReturnReviewMutationRecord as DatasetPageReturnReviewMutationRecord,
)
from .internal.models_review import (
    DatasetPageReturnReviewOutputVersion as DatasetPageReturnReviewOutputVersion,
)
from .internal.models_review import (
    DatasetPageReviewChecksCommand as DatasetPageReviewChecksCommand,
)
from .internal.models_review import (
    DatasetPageReviewChecksData as DatasetPageReviewChecksData,
)
from .internal.models_review import (
    DatasetPageReviewChecksEnvelope as DatasetPageReviewChecksEnvelope,
)
from .internal.models_review import (
    DatasetPageReviewCheckTarget as DatasetPageReviewCheckTarget,
)
from .internal.models_review import (
    DatasetPageReviewDecision as DatasetPageReviewDecision,
)
from .internal.models_review import (
    DatasetPageReviewFinding as DatasetPageReviewFinding,
)
from .internal.models_review import (
    DatasetPageReviewFindingCatalog as DatasetPageReviewFindingCatalog,
)
from .internal.models_review import (
    DatasetPageReviewFindingType as DatasetPageReviewFindingType,
)
from .internal.models_review import (
    DatasetPageReviewSeverity as DatasetPageReviewSeverity,
)
from .internal.models_review import (
    DatasetPageVersionBootstrapData as DatasetPageVersionBootstrapData,
)
from .internal.models_review import (
    DatasetPageVersionBootstrapEnvelope as DatasetPageVersionBootstrapEnvelope,
)
from .internal.models_review import (
    DatasetPageVersionContentProjection as DatasetPageVersionContentProjection,
)
from .internal.models_review import (
    DatasetPageVersionManifestEntryRecord as DatasetPageVersionManifestEntryRecord,
)
from .internal.models_review import (
    DatasetPageVersionManifestEnvelope as DatasetPageVersionManifestEnvelope,
)
from .internal.models_review import (
    DatasetPageVersionSchema as DatasetPageVersionSchema,
)
from .internal.models_review import (
    DatasetPageVersionSchemaChannel as DatasetPageVersionSchemaChannel,
)
from .internal.models_review import (
    DatasetPageVersionSchemaDetail as DatasetPageVersionSchemaDetail,
)
from .internal.models_review import (
    DatasetPageVersionSchemaEnvelope as DatasetPageVersionSchemaEnvelope,
)
from .internal.models_review import (
    EpisodeStreamId as EpisodeStreamId,
)
