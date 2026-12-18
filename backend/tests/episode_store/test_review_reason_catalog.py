"""Unit tests for manual anti-gaming review reason catalog and validation."""

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from hc_data_platform.episode_store.governance.review_models import (
    MANUAL_REVIEW_REASON_CATALOG,
    MANUAL_REVIEW_REASON_CODES,
    EpisodeDataReview,
    EpisodeDataReviewPage,
    SubmitEpisodeDataReview,
)
from hc_data_platform.episode_store.models import DataVersionRef, EpisodeIdentity


def _ref() -> DataVersionRef:
    return DataVersionRef(
        identity=EpisodeIdentity(
            organization_id="org-1",
            project_id="proj-1",
            region_code="cn-hz",
            dataset_id="dataset_a",
            episode_id="ep_1",
            rollout_id="roll_1",
        ),
        data_version_id="ver_1",
        version=1,
        content_hash="a" * 64,
        schema_snapshot_id="snap_1",
        package_prefix="episodes/ep_1",
        frame_count=100,
    )


def test_catalog_contains_all_9_anti_gaming_and_padding_codes():
    assert len(MANUAL_REVIEW_REASON_CATALOG) == 9
    assert {item.category for item in MANUAL_REVIEW_REASON_CATALOG} == {
        "REDLINE",
        "PADDING",
        "STAGING",
    }
    assert "REDLINE_PURE_RELOCATION" in MANUAL_REVIEW_REASON_CODES
    assert "PADDING_REPETITIVE_NO_CHANGE" in MANUAL_REVIEW_REASON_CODES
    assert "STAGING_PSEUDO_VARIATION" in MANUAL_REVIEW_REASON_CODES


def test_submit_deduplicates_and_rejects_unknown_reason_codes():
    cmd = SubmitEpisodeDataReview(
        expected_content_hash="a" * 64,
        expected_sequence=0,
        decision="RETURNED",
        comment="存在空气空操作",
        reason_codes=(
            "REDLINE_AIR_MOTION",
            "REDLINE_IDLE_PAUSE",
            "REDLINE_AIR_MOTION",
        ),
    )
    assert cmd.reason_codes == ("REDLINE_AIR_MOTION", "REDLINE_IDLE_PAUSE")

    with pytest.raises(ValidationError, match="unsupported manual review reason"):
        SubmitEpisodeDataReview(
            expected_content_hash="a" * 64,
            expected_sequence=0,
            decision="RETURNED",
            comment="bad",
            reason_codes=("UNKNOWN_CODE",),
        )


def test_review_model_and_page_preserve_legacy_compatibility():
    legacy = EpisodeDataReview.model_validate(
        {
            "review_id": "er_1",
            "data": _ref().model_dump(mode="json"),
            "sequence": 1,
            "previous_review_id": None,
            "decision": "RETURNED",
            "actor_id": "reviewer",
            "created_at": datetime.now(UTC).isoformat(),
            "comment": "legacy comment",
            "locations": [],
        }
    )
    assert legacy.reason_codes == ()
    page = EpisodeDataReviewPage(
        data=_ref(),
        status="NOT_REVIEWED",
        current_sequence=0,
        latest=None,
        items=(),
        next_before=None,
    )
    assert len(page.reason_catalog) == 9
