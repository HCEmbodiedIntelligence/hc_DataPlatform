from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from hc_data_platform.data_formats.catalog_models import (
    AlignedFragmentManifestV1,
    DatasetSchemaSnapshot,
    StepRecord,
)
from hc_data_platform.data_formats.fragment_hash import compute_fragment_hash
from tests.fakes.catalog_memory import (
    CatalogIndexPendingError,
    InMemoryLanceCatalog,
)
from hc_data_platform.quality import QualityEngine, QualityInputV1, QualityProfileV1
from hc_data_platform.quality.ports import (
    FakeMetadataSink,
    FakeReportSink,
    QualityPersistenceError,
)
from tests.fakes.sync_workflows import DatasetWriterWorkflow

FIXTURES = Path(__file__).parents[1] / "fixtures"


class _FailOnceSummarySink(FakeMetadataSink):
    def __init__(self) -> None:
        super().__init__()
        self.fail_next_summary = True

    def put_summary(self, summary: Any) -> None:
        if self.fail_next_summary:
            self.fail_next_summary = False
            raise ConnectionError("injected metadata-store interruption")
        super().put_summary(summary)



def _catalog_fixture() -> tuple[
    InMemoryLanceCatalog,
    AlignedFragmentManifestV1,
    tuple[StepRecord, ...],
]:
    snapshot = DatasetSchemaSnapshot.create(
        project_id="fault-project",
        dataset_id="fault-dataset",
        schema_snapshot_id="schema-v1",
        frequency_hz=30,
        fields={"camera": "string"},
    )
    steps = tuple(
        StepRecord(
            rollout_id="fault-rollout",
            step_index=index,
            timestamp_ns=index * 33_333_333,
            modalities={"camera": f"frame-{index}"},
            source_timestamps_ns={"camera": (index * 33_333_333,)},
            time_error_ns={"camera": 0},
            valid={"camera": True},
            repeated={"camera": False},
        )
        for index in range(3)
    )
    manifest = AlignedFragmentManifestV1(
        project_id=snapshot.project_id,
        dataset_id=snapshot.dataset_id,
        schema_snapshot_id=snapshot.schema_snapshot_id,
        schema_fingerprint=snapshot.fingerprint,
        frequency_hz=snapshot.frequency_hz,
        rollout_id="fault-rollout",
        source_sha256="a" * 64,
        converter_version="converter-v1",
        attempt_id="attempt-1",
        fragment_uri="memory://staging/attempt-1",
        step_count=len(steps),
        content_hash=compute_fragment_hash(steps),
    )
    catalog = InMemoryLanceCatalog()
    catalog.register_schema(snapshot)
    return catalog, manifest, steps



def test_qc_sink_interruption_reuses_one_immutable_report() -> None:
    case = json.loads((FIXTURES / "structured" / "legal_30hz.json").read_text())
    data = QualityInputV1.model_validate(case["input"])
    profile = QualityProfileV1.model_validate(case["profile"])
    reports = FakeReportSink()
    summaries = _FailOnceSummarySink()
    engine = QualityEngine(reports, summaries)

    with pytest.raises(QualityPersistenceError) as captured:
        engine.evaluate(data, profile)
    assert captured.value.stage == "metadata"
    assert len(reports.reports) == 1
    report = engine.evaluate(data, profile)
    assert len(reports.reports) == 1
    assert summaries.summaries[data.rollout_id].status == report.status
    assert summaries.summaries[data.rollout_id].report_sha256 == report.content_sha256


def test_lance_commit_then_db_registration_failure_reconciles_once() -> None:
    catalog, manifest, steps = _catalog_fixture()

    with pytest.raises(CatalogIndexPendingError):
        catalog.commit_fragment(manifest, steps, simulate_catalog_failure=True)
    assert catalog.current_version("fault-dataset") is None

    version, ready = catalog.commit_fragment(manifest, steps)
    assert (version.version, ready.step_count) == (1, 3)
    assert len(catalog.list_versions("fault-dataset")) == 1
    assert len(catalog.read_steps("fault-dataset", "fault-rollout", 0, 10).steps) == 3


def test_worker_death_after_lance_side_effect_replays_without_duplicate_steps() -> None:
    catalog, manifest, steps = _catalog_fixture()

    class CommitThenDie:
        def __init__(self) -> None:
            self.fail = True

        def commit(self, fragment: dict[str, Any]) -> dict[str, Any]:
            del fragment
            version, ready = catalog.commit_fragment(manifest, steps)
            if self.fail:
                self.fail = False
                raise ConnectionError("injected worker death after Lance commit")
            return {"version": version.version, "steps": ready.step_count}

    workflow = DatasetWriterWorkflow(CommitThenDie())
    with pytest.raises(ConnectionError, match="worker death"):
        workflow.submit("fault-rollout:a:converter-v1", {})
    result = workflow.submit("fault-rollout:a:converter-v1", {})
    assert workflow.submit("fault-rollout:a:converter-v1", {}) == result
    assert result == {"version": 1, "steps": 3}
    assert len(catalog.list_versions("fault-dataset")) == 1

