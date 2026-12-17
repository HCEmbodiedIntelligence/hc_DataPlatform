from hc_data_platform.dashboard.analytics_sql import QUALITY


def test_quality_analytics_only_counts_risk_or_reject_packages_for_issues():
    """Advisory warnings on PASS packages must not inflate affected_packages."""
    assert "package_issues AS (" in QUALITY
    package_issues_block = QUALITY.split("package_issues AS (", 1)[1].split("SELECT 'outcome'", 1)[0]
    assert "r.status IN ('RISK', 'REJECT')" in package_issues_block
    assert "lower(f->>'severity') != 'info'" in package_issues_block
    assert "issue.code <> 'QUALITY_REJECT'" in package_issues_block
