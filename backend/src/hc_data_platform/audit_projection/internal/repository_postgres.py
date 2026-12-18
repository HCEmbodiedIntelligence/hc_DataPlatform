"""PostgreSQL audit projection reader and display-name resolvers."""

from __future__ import annotations

from collections.abc import Sequence

from .repository_contracts import (
    ConnectionFactory,
)
from .repository_postgres_reads import _PostgresAuditReadMixin
from .sql_helpers import (
    _close_cleanly,
    _integer,
    _safe_fetchall,
    _sanitize_hint,
    _short_id,
)


class PostgresAuditProjectionRepository(_PostgresAuditReadMixin):
    def __init__(self, connection_factory: ConnectionFactory) -> None:
        self._connection_factory = connection_factory

    def resolve_actor_display_names(
        self,
        *,
        organization_id: str,
        project_id: str,
        region_code: str | None,
        actor_ids: Sequence[str],
    ) -> dict[str, str]:
        del project_id, region_code
        candidates = tuple(
            dict.fromkeys(
                actor_id
                for actor_id in actor_ids
                if actor_id and not actor_id.startswith("system")
            )
        )
        if not candidates:
            return {}
        resolved: dict[str, str] = {}
        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
            account_rows = _safe_fetchall(
                connection,
                cursor,
                """
                SELECT principal_id::text AS principal_id,
                       display_name,
                       display_username,
                       canonical_username
                  FROM access_control.accounts
                 WHERE principal_id::text = ANY(%s)
                """,
                (list(candidates),),
            )
            for row in account_rows:
                principal_id = str(row["principal_id"])
                display_name = _sanitize_hint(row.get("display_name"))
                username = _sanitize_hint(row.get("display_username")) or _sanitize_hint(
                    row.get("canonical_username")
                )
                if display_name and username and display_name != username:
                    label = f"{display_name} ({username})"
                else:
                    label = display_name or username
                if label:
                    resolved[principal_id] = label[:256]

            unresolved = [actor_id for actor_id in candidates if actor_id not in resolved]
            if unresolved:
                robot_rows = _safe_fetchall(
                    connection,
                    cursor,
                    """
                    SELECT robot_id, display_name
                      FROM robotics.robot_assets
                     WHERE organization_id = %s
                       AND robot_id = ANY(%s)
                    """,
                    (organization_id, unresolved),
                )
                for row in robot_rows:
                    robot_id = str(row["robot_id"])
                    robot_name = _sanitize_hint(row.get("display_name")) or _short_id(robot_id)
                    resolved[robot_id] = f"机器人 · {robot_name}"[:256]
            return resolved
        finally:
            _close_cleanly(connection, cursor)

    def resolve_resource_display_names(
        self,
        *,
        organization_id: str,
        project_id: str,
        region_code: str | None,
        resources: Sequence[tuple[str, str]],
    ) -> dict[tuple[str, str], str]:
        by_type: dict[str, list[str]] = {}
        for raw_type, raw_id in resources:
            rtype = raw_type.strip().lower()
            if not rtype or not raw_id:
                continue
            bucket = by_type.setdefault(rtype, [])
            if raw_id not in bucket:
                bucket.append(raw_id)

        db_types = {
            "dataset",
            "datasets",
            "dataset_version",
            "collection_task",
            "episode_delivery",
            "annotation_task",
            "continuous_recording",
            "raw_source",
            "upload_batch",
            "manual_issue",
            "account",
            "robot",
            "robot_asset",
            "project",
            "organization_project",
        }
        if not any(rtype in db_types for rtype in by_type):
            return {}

        resolved: dict[tuple[str, str], str] = {}
        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
            dataset_ids: list[str] = []
            for key in ("dataset", "datasets"):
                for item in by_type.get(key, ()):
                    if item not in dataset_ids:
                        dataset_ids.append(item)
            if dataset_ids:
                for row in _safe_fetchall(
                    connection,
                    cursor,
                    """
                    SELECT dataset_id, name
                      FROM dataset_registry.datasets
                     WHERE organization_id = %s
                       AND project_id = %s
                       AND (%s::text IS NULL OR region_code = %s)
                       AND dataset_id = ANY(%s)
                    """,
                    (organization_id, project_id, region_code, region_code, dataset_ids),
                ):
                    did = str(row["dataset_id"])
                    name = _sanitize_hint(row.get("name")) or _short_id(did)
                    label = f"数据集 · {name}"[:256]
                    for key in ("dataset", "datasets"):
                        if did in by_type.get(key, ()):
                            resolved[(key, did)] = label

            version_ids = list(by_type.get("dataset_version", ()))
            unresolved_dataset_ids = [
                did
                for did in dataset_ids
                if ("dataset", did) not in resolved and ("datasets", did) not in resolved
            ]
            version_lookup = list(dict.fromkeys([*version_ids, *unresolved_dataset_ids]))
            if version_lookup:
                for row in _safe_fetchall(
                    connection,
                    cursor,
                    """
                    SELECT v.version_id, v.display_version, d.name AS dataset_name
                      FROM dataset_registry.dataset_versions AS v
                      LEFT JOIN dataset_registry.datasets AS d
                        ON d.organization_id = v.organization_id
                       AND d.project_id = v.project_id
                       AND d.region_code = v.region_code
                       AND d.dataset_id = v.dataset_id
                     WHERE v.organization_id = %s
                       AND v.project_id = %s
                       AND (%s::text IS NULL OR v.region_code = %s)
                       AND v.version_id = ANY(%s)
                    """,
                    (organization_id, project_id, region_code, region_code, version_lookup),
                ):
                    vid = str(row["version_id"])
                    dname = _sanitize_hint(row.get("dataset_name"))
                    dver = _sanitize_hint(row.get("display_version")) or _short_id(vid)
                    label = (
                        f"数据集版本 · {dname} ({dver})"
                        if dname
                        else f"数据集版本 · {dver}"
                    )[:256]
                    for key in ("dataset_version", "dataset", "datasets"):
                        if vid in by_type.get(key, ()):
                            resolved[(key, vid)] = label

            still_unresolved_datasets = [
                did
                for did in dataset_ids
                if ("dataset", did) not in resolved and ("datasets", did) not in resolved
            ]
            if still_unresolved_datasets:
                for row in _safe_fetchall(
                    connection,
                    cursor,
                    """
                    SELECT project_id, display_name
                      FROM registry.organization_projects
                     WHERE organization_id = %s
                       AND project_id = ANY(%s)
                    """,
                    (organization_id, still_unresolved_datasets),
                ):
                    pid = str(row["project_id"])
                    pname = _sanitize_hint(row.get("display_name")) or _short_id(pid)
                    label = f"数据集 · {pname}"[:256]
                    for key in ("dataset", "datasets"):
                        if pid in by_type.get(key, ()):
                            resolved[(key, pid)] = label

            task_ids = by_type.get("collection_task", ())
            if task_ids:
                for row in _safe_fetchall(
                    connection,
                    cursor,
                    """
                    SELECT collection_task_id, name, task_code
                      FROM collection_tasks.collection_tasks
                     WHERE organization_id = %s
                       AND project_id = %s
                       AND collection_task_id = ANY(%s)
                    """,
                    (organization_id, project_id, list(task_ids)),
                ):
                    tid = str(row["collection_task_id"])
                    tname = _sanitize_hint(row.get("name"))
                    tcode = _sanitize_hint(row.get("task_code"))
                    if tname and tcode:
                        label = f"采集任务 · {tname} ({tcode})"
                    else:
                        label = f"采集任务 · {tname or tcode or _short_id(tid)}"
                    resolved[("collection_task", tid)] = label[:256]

            delivery_ids = by_type.get("episode_delivery", ())
            if delivery_ids:
                for row in _safe_fetchall(
                    connection,
                    cursor,
                    """
                    SELECT job_id,
                           CASE
                               WHEN jsonb_typeof(plan -> 'members') = 'array'
                               THEN jsonb_array_length(plan -> 'members')
                               ELSE 0
                           END AS member_count
                      FROM episode_store.delivery_jobs
                     WHERE organization_id = %s
                       AND project_id = %s
                       AND (%s::text IS NULL OR region_code = %s)
                       AND job_id = ANY(%s)
                    """,
                    (organization_id, project_id, region_code, region_code, list(delivery_ids)),
                ):
                    jid = str(row["job_id"])
                    count = _integer(row.get("member_count") or 0, field="member_count")
                    if count > 0:
                        label = f"数据导出包 · {count} 条成片 ({_short_id(jid)})"
                    else:
                        label = f"数据导出包 · {_short_id(jid)}"
                    resolved[("episode_delivery", jid)] = label[:256]

            ann_task_ids = by_type.get("annotation_task", ())
            if ann_task_ids:
                for row in _safe_fetchall(
                    connection,
                    cursor,
                    """
                    SELECT t.task_id, d.name AS dataset_name
                      FROM annotation.annotation_tasks AS t
                      LEFT JOIN dataset_registry.datasets AS d
                        ON d.organization_id = t.organization_id
                       AND d.project_id = t.project_id
                       AND d.region_code = t.region_code
                       AND d.dataset_id = t.dataset_id
                     WHERE t.organization_id = %s
                       AND t.project_id = %s
                       AND (%s::text IS NULL OR t.region_code = %s)
                       AND t.task_id = ANY(%s)
                    """,
                    (organization_id, project_id, region_code, region_code, list(ann_task_ids)),
                ):
                    tid = str(row["task_id"])
                    dname = _sanitize_hint(row.get("dataset_name"))
                    label = (
                        f"标注任务 · {dname} ({_short_id(tid)})"
                        if dname
                        else f"标注任务 · {_short_id(tid)}"
                    )
                    resolved[("annotation_task", tid)] = label[:256]

            rec_ids = by_type.get("continuous_recording", ())
            if rec_ids:
                for row in _safe_fetchall(
                    connection,
                    cursor,
                    """
                    SELECT recording_id, robot_id
                      FROM ingest.continuous_recordings
                     WHERE organization_id = %s
                       AND project_id = %s
                       AND (%s::text IS NULL OR region_code = %s)
                       AND recording_id = ANY(%s)
                    """,
                    (organization_id, project_id, region_code, region_code, list(rec_ids)),
                ):
                    rid = str(row["recording_id"])
                    robot = _sanitize_hint(row.get("robot_id"))
                    label = (
                        f"连续录制 · {robot} ({_short_id(rid)})"
                        if robot
                        else f"连续录制 · {_short_id(rid)}"
                    )
                    resolved[("continuous_recording", rid)] = label[:256]

            raw_source_ids = by_type.get("raw_source", ())
            if raw_source_ids:
                for row in _safe_fetchall(
                    connection,
                    cursor,
                    """
                    SELECT raw_source_id, source_format
                      FROM ingest.raw_sources
                     WHERE organization_id = %s
                       AND project_id = %s
                       AND (%s::text IS NULL OR region_code = %s)
                       AND raw_source_id = ANY(%s)
                    """,
                    (
                        organization_id,
                        project_id,
                        region_code,
                        region_code,
                        list(raw_source_ids),
                    ),
                ):
                    rsid = str(row["raw_source_id"])
                    fmt = _sanitize_hint(row.get("source_format"))
                    label = (
                        f"原始上传 · {fmt} ({_short_id(rsid)})"
                        if fmt
                        else f"原始上传 · {_short_id(rsid)}"
                    )
                    resolved[("raw_source", rsid)] = label[:256]

            batch_ids = by_type.get("upload_batch", ())
            if batch_ids:
                for row in _safe_fetchall(
                    connection,
                    cursor,
                    """
                    SELECT batch_key, batch_number
                      FROM ingest.upload_batches
                     WHERE organization_id = %s
                       AND project_id = %s
                       AND (%s::text IS NULL OR region_code = %s)
                       AND batch_key = ANY(%s)
                    """,
                    (organization_id, project_id, region_code, region_code, list(batch_ids)),
                ):
                    bkey = str(row["batch_key"])
                    bnum = _sanitize_hint(row.get("batch_number"))
                    label = (
                        f"原始上传 · 批次 #{bnum}" if bnum else f"原始上传 · {_short_id(bkey)}"
                    )
                    resolved[("upload_batch", bkey)] = label[:256]

            issue_ids = by_type.get("manual_issue", ())
            if issue_ids:
                for row in _safe_fetchall(
                    connection,
                    cursor,
                    """
                    SELECT manual_issue_id, issue_type
                      FROM manual_cleaning.manual_issues
                     WHERE organization_id = %s
                       AND project_id = %s
                       AND (%s::text IS NULL OR region_code = %s)
                       AND manual_issue_id = ANY(%s)
                    """,
                    (organization_id, project_id, region_code, region_code, list(issue_ids)),
                ):
                    iid = str(row["manual_issue_id"])
                    itype = _sanitize_hint(row.get("issue_type"))
                    label = (
                        f"问题数据 · {itype} ({_short_id(iid)})"
                        if itype
                        else f"问题数据 · {_short_id(iid)}"
                    )
                    resolved[("manual_issue", iid)] = label[:256]

            account_ids = by_type.get("account", ())
            if account_ids:
                for row in _safe_fetchall(
                    connection,
                    cursor,
                    """
                    SELECT principal_id::text AS principal_id,
                           display_name,
                           display_username,
                           canonical_username
                      FROM access_control.accounts
                     WHERE principal_id::text = ANY(%s)
                    """,
                    (list(account_ids),),
                ):
                    aid = str(row["principal_id"])
                    uname = (
                        _sanitize_hint(row.get("display_username"))
                        or _sanitize_hint(row.get("canonical_username"))
                        or _sanitize_hint(row.get("display_name"))
                        or _short_id(aid)
                    )
                    resolved[("account", aid)] = f"账户 · {uname}"[:256]

            robot_ids: list[str] = []
            for key in ("robot", "robot_asset"):
                for item in by_type.get(key, ()):
                    if item not in robot_ids:
                        robot_ids.append(item)
            if robot_ids:
                for row in _safe_fetchall(
                    connection,
                    cursor,
                    """
                    SELECT robot_id, display_name
                      FROM robotics.robot_assets
                     WHERE organization_id = %s
                       AND robot_id = ANY(%s)
                    """,
                    (organization_id, robot_ids),
                ):
                    rid = str(row["robot_id"])
                    rname = _sanitize_hint(row.get("display_name")) or _short_id(rid)
                    label = f"机器人 · {rname}"[:256]
                    for key in ("robot", "robot_asset"):
                        if rid in by_type.get(key, ()):
                            resolved[(key, rid)] = label

            proj_ids: list[str] = []
            for key in ("project", "organization_project"):
                for item in by_type.get(key, ()):
                    if item not in proj_ids:
                        proj_ids.append(item)
            if proj_ids:
                for row in _safe_fetchall(
                    connection,
                    cursor,
                    """
                    SELECT project_id, display_name
                      FROM registry.organization_projects
                     WHERE organization_id = %s
                       AND project_id = ANY(%s)
                    """,
                    (organization_id, proj_ids),
                ):
                    pid = str(row["project_id"])
                    pname = _sanitize_hint(row.get("display_name")) or _short_id(pid)
                    label = f"项目 · {pname}"[:256]
                    for key in ("project", "organization_project"):
                        if pid in by_type.get(key, ()):
                            resolved[(key, pid)] = label

            return resolved
        finally:
            _close_cleanly(connection, cursor)
