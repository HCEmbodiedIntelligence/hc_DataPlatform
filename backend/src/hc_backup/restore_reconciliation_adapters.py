"""Concrete read-only inspectors for RST3-03 restore reconciliation."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence

from hc_backup.internal.reconciliation_contracts import (
    ConnectionFactory as ConnectionFactory,
)
from hc_backup.internal.reconciliation_contracts import (
    PostgresReconciliationResult as PostgresReconciliationResult,
)
from hc_backup.internal.reconciliation_contracts import (
    RestoreReadOnlyRuntimePort as RestoreReadOnlyRuntimePort,
)
from hc_backup.internal.reconciliation_contracts import (
    WorkflowDatabaseFacts as WorkflowDatabaseFacts,
)
from hc_backup.internal.reconciliation_postgres import (
    _audit_integrity_check,
    _connect_postgres,
    _database_content_check,
    _database_object_reference_check,
    _outbox_check,
    _permissions_check,
    _sha_json,
    _workflow_database_facts,
)
from hc_backup.internal.reconciliation_postgres import (
    _database_object_references as _database_object_references,
)
from hc_backup.objects import (
    AgeDecryptedReader,
    ObjectBackupArtifact,
    ObjectBackupVerifier,
    ObjectInventoryRecord,
    S3ObjectRestoreAdapter,
)
from hc_backup.postgresql import (
    DatabaseVerificationEvidence,
    PostgresEndpoint,
    collect_database_evidence,
)
from hc_backup.restore import RestorePlanV1
from hc_backup.restore_execution import LoadedRestoreCheckpoint
from hc_backup.restore_reconciliation import (
    ReconciliationCheckName,
    RestoreReconciliationCheckV1,
    RestoreReconciliationInspector,
    reconciliation_check,
)
from hc_backup.temporal import TemporalAdminVisibilityPort, TemporalPolicyDocument


class StaticReconciliationInspector:
    """Expose a precomputed fact from one shared PostgreSQL snapshot."""

    def __init__(self, result: RestoreReconciliationCheckV1) -> None:
        self._result = result

    def inspect(
        self,
        plan: RestorePlanV1,
        checkpoint: LoadedRestoreCheckpoint,
    ) -> RestoreReconciliationCheckV1:
        del plan, checkpoint
        return self._result


class RestoredObjectInventoryInspector:
    """Verify every target object version against authenticated inventory bytes."""

    def __init__(
        self,
        adapter: S3ObjectRestoreAdapter,
        artifact: ObjectBackupArtifact,
        *,
        source_prefix: str,
        decryptor: AgeDecryptedReader | None = None,
    ) -> None:
        self._adapter = adapter
        self._artifact = artifact
        self._source_prefix = source_prefix
        self._decryptor = decryptor

    def inspect(
        self,
        plan: RestorePlanV1,
        checkpoint: LoadedRestoreCheckpoint,
    ) -> RestoreReconciliationCheckV1:
        del checkpoint
        if plan.object_restore_mode == "reuse_external":
            report = self._adapter.verify_external(
                self._artifact,
                source_prefix=self._source_prefix,
                decryptor=self._decryptor,
            )
        else:
            report = self._adapter.verify_restored(
                self._artifact,
                source_prefix=self._source_prefix,
                decryptor=self._decryptor,
            )
        target_matches = (
            report.target_bucket_reference == plan.target_object_store_bucket_reference
            and report.target_prefix == plan.target_object_store_prefix
        )
        return reconciliation_check(
            "object_inventory",
            total_count=report.object_count + 1,
            issue_count=0 if target_matches else 1,
            issue_codes=(() if target_matches else ("OBJECT_TARGET_IDENTITY_MISMATCH",)),
            evidence=report.model_dump(mode="json"),
        )


def authenticated_object_records(
    artifact: ObjectBackupArtifact,
    *,
    source_bucket_reference: str,
    source_prefix: str,
    decryptor: AgeDecryptedReader | None = None,
) -> tuple[ObjectInventoryRecord, ...]:
    """Parse the authenticated inventory once for database-reference matching."""

    return ObjectBackupVerifier().inventory_records(
        artifact,
        decryptor=decryptor,
        expected_bucket_reference=source_bucket_reference,
        expected_prefix=source_prefix,
    )


class TemporalWorkflowInspector:
    def __init__(
        self,
        provider: TemporalAdminVisibilityPort,
        policy: TemporalPolicyDocument,
        database: WorkflowDatabaseFacts,
    ) -> None:
        self._provider = provider
        self._policy = policy
        self._database = database

    def inspect(
        self,
        plan: RestorePlanV1,
        checkpoint: LoadedRestoreCheckpoint,
    ) -> RestoreReconciliationCheckV1:
        del plan, checkpoint
        live = asyncio.run(self._provider.capture_inventory())
        schedule_hash = _sha_json([item.model_dump(mode="json") for item in live.schedules])
        workflow_hash = _sha_json([item.model_dump(mode="json") for item in live.open_workflows])
        issues: dict[str, int] = {}
        if (
            live.namespace != self._policy.namespace
            or live.namespace_identity_sha256 != self._policy.namespace_identity_sha256
            or live.cluster_identity_sha256 != self._policy.cluster_identity_sha256
            or live.service_version != self._policy.service_version
        ):
            issues["TEMPORAL_IDENTITY_MISMATCH"] = 1
        if schedule_hash != self._policy.schedule_inventory_sha256:
            issues["TEMPORAL_SCHEDULE_INVENTORY_MISMATCH"] = 1
        if workflow_hash != self._policy.open_workflow_inventory_sha256:
            issues["TEMPORAL_WORKFLOW_INVENTORY_MISMATCH"] = 1

        live_runs = {(item.workflow_id, item.run_id) for item in live.open_workflows}
        live_ids = {item.workflow_id for item in live.open_workflows}
        database_mismatches = sum(
            1
            for workflow_id, run_id in self._database.running_workflow_runs
            if (
                (workflow_id, run_id) not in live_runs
                if run_id is not None
                else workflow_id not in live_ids
            )
        )
        database_mismatches += sum(
            1
            for workflow_id in self._database.dispatched_workflow_ids
            if workflow_id not in live_ids
        )
        if database_mismatches:
            issues["WORKFLOW_DATABASE_TEMPORAL_MISMATCH"] = database_mismatches
        unresolved = (
            self._database.unresolved_reconciliation_count
            + self._database.pending_lance_reconciliation_count
        )
        if unresolved:
            issues["WORKFLOW_RECONCILIATION_PENDING"] = unresolved
        evidence = {
            "namespace_identity_sha256": live.namespace_identity_sha256,
            "cluster_identity_sha256": live.cluster_identity_sha256,
            "service_version": live.service_version,
            "schedule_inventory_sha256": schedule_hash,
            "open_workflow_inventory_sha256": workflow_hash,
            "database_workflow_evidence_sha256": self._database.evidence_sha256,
            "schedule_count": len(live.schedules),
            "open_workflow_count": len(live.open_workflows),
        }
        return reconciliation_check(
            "workflow_temporal",
            total_count=(
                len(live.schedules) + len(live.open_workflows) + self._database.total_fact_count + 4
            ),
            issue_count=sum(issues.values()),
            issue_codes=tuple(issues),
            evidence=evidence,
        )


class ReadOnlyRuntimeInspector:
    def __init__(self, runtime: RestoreReadOnlyRuntimePort) -> None:
        self._runtime = runtime

    def inspect(
        self,
        plan: RestorePlanV1,
        checkpoint: LoadedRestoreCheckpoint,
    ) -> RestoreReconciliationCheckV1:
        value = checkpoint.checkpoint
        evidence_sha256 = self._runtime.assert_read_only(
            plan,
            execution_owner_id=value.execution_owner_id,
            fencing_token=value.fencing_token,
        )
        return RestoreReconciliationCheckV1(
            name="read_only_runtime",
            status="PASS",
            total_count=1,
            checked_count=1,
            issue_count=0,
            evidence_sha256=evidence_sha256,
        )


def reconciliation_inspector_map(
    *,
    postgres: PostgresReconciliationResult,
    objects: RestoreReconciliationInspector,
    temporal: RestoreReconciliationInspector,
    runtime: RestoreReconciliationInspector,
) -> Mapping[ReconciliationCheckName, RestoreReconciliationInspector]:
    return {
        "database_content": StaticReconciliationInspector(postgres.checks["database_content"]),
        "object_inventory": objects,
        "database_object_references": StaticReconciliationInspector(
            postgres.checks["database_object_references"]
        ),
        "audit_integrity": StaticReconciliationInspector(postgres.checks["audit_integrity"]),
        "outbox": StaticReconciliationInspector(postgres.checks["outbox"]),
        "workflow_temporal": temporal,
        "permissions": StaticReconciliationInspector(postgres.checks["permissions"]),
        "read_only_runtime": runtime,
    }


def inspect_postgresql_restore(
    plan: RestorePlanV1,
    checkpoint: LoadedRestoreCheckpoint,
    *,
    endpoint: PostgresEndpoint,
    source_evidence: DatabaseVerificationEvidence,
    source_server_major: int,
    object_records: Sequence[ObjectInventoryRecord],
    source_object_prefix: str,
    target_object_prefix: str,
    connection_factory: ConnectionFactory | None = None,
) -> PostgresReconciliationResult:
    """Collect every database-backed gate in one read-only repeatable snapshot."""

    factory = connection_factory or _connect_postgres
    connection = factory(endpoint)
    try:
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY, DEFERRABLE")
        identity = connection.execute(
            """
            SELECT current_database(),
                   current_setting('server_version_num')::integer / 10000,
                   current_setting('transaction_read_only')::boolean
            """
        ).fetchone()
        if identity is None or not bool(identity[2]):
            raise RuntimeError("PostgreSQL reconciliation is not read-only")
        current = collect_database_evidence(connection)
        database_check = _database_content_check(
            plan,
            checkpoint,
            source_evidence=source_evidence,
            current=current,
            database_name=str(identity[0]),
            server_major=int(identity[1]),
            source_server_major=source_server_major,
        )
        reference_check = _database_object_reference_check(
            connection,
            object_records=object_records,
            source_prefix=source_object_prefix,
            target_prefix=target_object_prefix,
        )
        audit_check = _audit_integrity_check(connection)
        outbox_check = _outbox_check(connection)
        workflow = _workflow_database_facts(connection)
        permissions_check = _permissions_check(connection)
        connection.rollback()
        return PostgresReconciliationResult(
            checks={
                "database_content": database_check,
                "database_object_references": reference_check,
                "audit_integrity": audit_check,
                "outbox": outbox_check,
                "permissions": permissions_check,
            },
            workflow=workflow,
        )
    finally:
        connection.close()


def failed_postgresql_reconciliation(error: Exception) -> PostgresReconciliationResult:
    """Represent an unavailable PostgreSQL snapshot without leaking its message."""

    checks: dict[ReconciliationCheckName, RestoreReconciliationCheckV1] = {}
    for name in (
        "database_content",
        "database_object_references",
        "audit_integrity",
        "outbox",
        "permissions",
    ):
        checks[name] = reconciliation_check(
            name,
            total_count=1,
            issue_count=1,
            issue_codes=("RESTORE_RECONCILIATION_INSPECTOR_ERROR",),
            evidence={"check": name, "exception_type": type(error).__name__},
        )
    workflow = WorkflowDatabaseFacts(
        running_workflow_runs=(),
        dispatched_workflow_ids=(),
        unresolved_reconciliation_count=1,
        pending_lance_reconciliation_count=0,
        total_fact_count=1,
        evidence_sha256=_sha_json(
            {"check": "workflow_temporal", "exception_type": type(error).__name__}
        ),
    )
    return PostgresReconciliationResult(checks=checks, workflow=workflow)
