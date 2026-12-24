from __future__ import annotations

from types import SimpleNamespace

from hc_data_platform.dashboard.models import DashboardAnalytics, DashboardModelQcSummary
from hc_data_platform.dashboard.postgres import PostgresDashboardRepository
from hc_data_platform.quality.model_qc import (
    L1EpisodeResult,
    ModelQcEpisodeItem,
    build_batch_health_report,
    localize_qc_reason,
)


class _UndefinedTable(Exception):
    pass


_UndefinedTable.__name__ = "UndefinedTable"


def test_localize_qc_reason_and_chinese_markdown_report() -> None:
    assert localize_qc_reason("l3_task_failed") == "任务未完成"
    assert localize_qc_reason("l1_tracking_runaway") == "机械臂跟踪偏差过大"
    assert localize_qc_reason("已经是中文原因") == "已经是中文原因"

    items = [
        ModelQcEpisodeItem(
            dataset_id="ds-1",
            episode_id="ep-1",
            data_version_id="dv-1",
            tier="Reject",
            tier_reasons=("l3_task_failed",),
            l1=L1EpisodeResult(passed=True),
        ),
        ModelQcEpisodeItem(
            dataset_id="ds-1",
            episode_id="ep-2",
            data_version_id="dv-2",
            tier="A-Recovery",
            tier_reasons=("l3_has_recovery",),
            l1=L1EpisodeResult(passed=True),
        ),
    ]
    report = build_batch_health_report(items=items, static_joints=[])
    assert "合格（标准 / A-Standard）" in report.markdown
    assert "合格（含纠错 / A-Recovery）" in report.markdown
    assert "待复核（Review）" in report.markdown
    assert "不合格（Reject）" in report.markdown
    assert "## 不合格原因分布" in report.markdown
    assert "任务未完成（`l3_task_failed`）：1 条" in report.markdown
    assert report.top_reject_reasons[0]["reason"] == "l3_task_failed"


def test_dashboard_model_qc_summary_deduplicates_latest_and_handles_missing_table() -> None:
    repo = object.__new__(PostgresDashboardRepository)

    def fake_read(query: str, params: tuple[object, ...]) -> tuple[dict[str, object], ...]:
        if "collection_tasks.collection_tasks" in query:
            return ({"dataset_id": "ds-1"},)
        # Newer job first (dv-1 upgraded to A-Standard, dv-2 rejected)
        return (
            {
                "job_id": "job-new",
                "created_at": 200.0,
                "updated_at": 210.0,
                "config_json": {"scheme_name": "默认方案"},
                "items_json": [
                    {
                        "data_version_id": "dv-1",
                        "dataset_id": "ds-1",
                        "episode_id": "ep-1",
                        "source_file_name": "teleop_001",
                        "tier": "A-Standard",
                        "tier_reasons": ["l1_l3_passed"],
                    },
                    {
                        "data_version_id": "dv-2",
                        "dataset_id": "ds-1",
                        "episode_id": "ep-2",
                        "source_file_name": "teleop_002",
                        "task_id": "task-2",
                        "tier": "Reject",
                        "tier_reasons": ["l3_task_failed"],
                        "l3": {"reasoning": "未抓起目标"},
                    },
                    {
                        "data_version_id": "dv-other",
                        "dataset_id": "ds-other",
                        "episode_id": "ep-other",
                        "tier": "Reject",
                        "tier_reasons": ["l3_empty_scene"],
                    },
                ],
            },
            {
                "job_id": "job-old",
                "created_at": 100.0,
                "updated_at": 110.0,
                "config_json": {"scheme_name": "旧方案"},
                "items_json": [
                    {
                        "data_version_id": "dv-1",
                        "dataset_id": "ds-1",
                        "episode_id": "ep-1",
                        "tier": "Reject",
                        "tier_reasons": ["l3_heavy_occlusion"],
                    },
                ],
            },
        )

    repo._read = fake_read  # type: ignore[method-assign]
    summary = repo._read_model_qc_summary(
        organization_id="org-1",
        project_id="proj-1",
        region_code="cn-1",
        task_id="ct-1",
    )
    assert isinstance(summary, DashboardModelQcSummary)
    assert summary.total_checked == 2
    assert summary.passed_standard == 1
    assert summary.rejected == 1
    assert summary.reject_reasons == {"l3_task_failed": 1}
    assert len(summary.recent_rejected) == 1
    assert summary.recent_rejected[0].label == "teleop_002"
    assert summary.recent_rejected[0].reasoning == "未抓起目标"

    def raise_missing(query: str, params: tuple[object, ...]) -> tuple[dict[str, object], ...]:
        raise _UndefinedTable("relation quality.model_qc_jobs does not exist")

    repo._read = raise_missing  # type: ignore[method-assign]
    empty = repo._read_model_qc_summary(
        organization_id="org-1",
        project_id="proj-1",
        region_code="cn-1",
        task_id=None,
    )
    assert empty.total_checked == 0

    # Ensure backward compatibility when model_qc is omitted
    payload = DashboardAnalytics(
        reports={},
        affected_packages=0,
        buckets=[],
        outcomes={},
        issues={},
    )
    assert payload.model_qc is None
    _ = SimpleNamespace
