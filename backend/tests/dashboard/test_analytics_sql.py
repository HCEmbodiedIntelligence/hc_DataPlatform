from hc_data_platform.continuous_recordings.current_qc import (
    ACTIVE_RECORDINGS_CTE,
    CURRENT_EPISODE_QC,
    CURRENT_EPISODE_QC_STAGE_SQL,
    CURRENT_RECORDING_QC_STAGE_SQL,
    CURRENT_ROLLOUT_QC_STAGE_SQL,
    CURRENT_THREE_STAGE_QC_REPORTS_SQL,
)
from hc_data_platform.dashboard.analytics_sql import QUALITY, VOLUME


def test_quality_analytics_only_counts_risk_or_reject_packages_for_issues():
    """Advisory warnings on PASS packages must not inflate affected_packages."""
    assert "package_issues AS (" in QUALITY
    package_issues_block = QUALITY.split("package_issues AS (", 1)[1].split(
        "SELECT 'outcome'", 1
    )[0]
    assert "r.status IN ('RISK', 'REJECT')" in package_issues_block
    assert "lower(f->>'severity') != 'info'" in package_issues_block
    assert "issue.code <> 'QUALITY_REJECT'" in package_issues_block


def test_quality_analytics_converges_three_stage_current_qc_and_parameter_contract():
    assert ACTIVE_RECORDINGS_CTE in QUALITY
    assert CURRENT_THREE_STAGE_QC_REPORTS_SQL in QUALITY
    assert CURRENT_ROLLOUT_QC_STAGE_SQL in CURRENT_THREE_STAGE_QC_REPORTS_SQL
    assert CURRENT_EPISODE_QC_STAGE_SQL in CURRENT_THREE_STAGE_QC_REPORTS_SQL
    assert CURRENT_RECORDING_QC_STAGE_SQL in CURRENT_THREE_STAGE_QC_REPORTS_SQL

    # Preserve CURRENT_EPISODE_QC contract and superseded exclusion across stages.
    assert "report.rechecked_report_id=p.qc_report_id" in CURRENT_EPISODE_QC
    assert "report_document" not in CURRENT_EPISODE_QC
    assert "r.superseded_by_processing_id IS NULL" in ACTIVE_RECORDINGS_CTE
    assert "old.superseded_by_processing_id IS NOT NULL" in CURRENT_ROLLOUT_QC_STAGE_SQL
    assert (
        "q.report_id=r.recording_document#>>'{quality_summary,report_id}'"
        in CURRENT_RECORDING_QC_STAGE_SQL
    )

    # Severity rollup precedence and exact %s bindings for dashboard/postgres.py.
    assert "WHEN bool_or(status='REJECT') THEN 'REJECT'" in QUALITY
    assert "WHEN bool_or(status='RISK') THEN 'RISK' ELSE 'PASS'" in QUALITY
    assert QUALITY.count("%s") == 6
    assert VOLUME.count("%s") == 7
