"""Discard-file lifecycle helper for MCAP processing attempts."""

from __future__ import annotations

import logging
from types import SimpleNamespace

from hc_data_platform.core.errors import problem


def _discard_file_impl(
    scope,
    raw_id,
    *,
    processing_id: str | None = None,
    actor: str,
    storage=None,
    manifest=None,
    connections_fn,
    lock_source_fn,
    progress_fn,
    set_source_status_fn,
    sync_source_fn,
):
    """Discard failed MCAP preparation(s) without mutating immutable Raw receipts."""
    discarded_ids: list[str] = []
    with connections_fn()() as db:
        lock_source_fn(db, scope, raw_id)
        source = db.execute(
            """SELECT upload_id FROM ingest.raw_sources
            WHERE organization_id=%s AND project_id=%s AND region_code=%s
              AND raw_source_id=%s AND source_format='MCAP' AND raw_status='COMMITTED'
            FOR UPDATE""",
            (*scope, raw_id),
        ).fetchone()
        if source is None:
            raise problem(
                status=404,
                code="RAW_SOURCE_NOT_FOUND",
                title="原始数据不存在",
                detail="没有找到可删除的 MCAP 原始数据。",
            )
        upload_id = source[0]
        rows = db.execute(
            """SELECT DISTINCT ON (source_path) processing_id, source_path, status, recording_id
            FROM ingest.mcap_processing_files
            WHERE organization_id=%s AND project_id=%s AND region_code=%s AND raw_source_id=%s
            ORDER BY source_path, created_at DESC, processing_id""",
            (*scope, raw_id),
        ).fetchall()
        if rows:
            if (
                processing_id
                and not processing_id.startswith("receipt:")
                and processing_id != upload_id
            ):
                matched = next((r for r in rows if r[0] == processing_id), None)
                if matched is None:
                    exists = db.execute(
                        """SELECT 1 FROM ingest.mcap_processing_files
                        WHERE organization_id=%s AND project_id=%s AND region_code=%s
                          AND raw_source_id=%s AND processing_id=%s LIMIT 1""",
                        (*scope, raw_id, processing_id),
                    ).fetchone()
                    if exists is not None:
                        raise problem(
                            status=409,
                            code="MCAP_PROCESSING_CHANGED",
                            title="处理记录已更新",
                            detail="该处理记录已有更新状态，请刷新后重试。",
                        )
                    raise problem(
                        status=404,
                        code="MCAP_PROCESSING_NOT_FOUND",
                        title="处理记录不存在",
                        detail="未找到对应的 MCAP 处理记录。",
                    )
                if matched[2] == "DISCARDED":
                    pass
                elif matched[2] != "FAILED" or matched[3] is not None:
                    raise problem(
                        status=409,
                        code="MCAP_DISCARD_NOT_ALLOWED",
                        title="当前记录不可删除",
                        detail="仅未生成录制的处理失败记录可直接删除。",
                    )
                else:
                    db.execute(
                        """UPDATE ingest.mcap_processing_files
                        SET status='DISCARDED', discarded_at=clock_timestamp(),
                            discarded_by=%s, updated_at=clock_timestamp()
                        WHERE organization_id=%s AND project_id=%s AND region_code=%s
                          AND processing_id=%s AND status='FAILED' AND recording_id IS NULL""",
                        (actor, *scope, processing_id),
                    )
                    discarded_ids.append(processing_id)
            else:
                if any(r[2] in ("PENDING", "RUNNING") for r in rows):
                    raise problem(
                        status=409,
                        code="MCAP_DISCARD_BUSY",
                        title="当前正在处理中",
                        detail="当前文件正在处理，请等待结束后再操作。",
                    )
                targets = [r[0] for r in rows if r[2] == "FAILED" and r[3] is None]
                if not targets:
                    if not all(r[2] == "DISCARDED" for r in rows):
                        raise problem(
                            status=409,
                            code="MCAP_DISCARD_NOT_ALLOWED",
                            title="当前记录不可删除",
                            detail="仅未生成录制的处理失败记录可直接删除。",
                        )
                else:
                    db.execute(
                        """UPDATE ingest.mcap_processing_files
                        SET status='DISCARDED', discarded_at=clock_timestamp(),
                            discarded_by=%s, updated_at=clock_timestamp()
                        WHERE organization_id=%s AND project_id=%s AND region_code=%s
                          AND processing_id=ANY(%s) AND status='FAILED' AND recording_id IS NULL""",
                        (actor, *scope, targets),
                    )
                    discarded_ids.extend(targets)
            if discarded_ids:
                sync_source_fn(db, scope, raw_id)
        else:
            job = db.execute(
                """SELECT status FROM ingest.raw_ingest_jobs
                WHERE organization_id=%s AND project_id=%s AND region_code=%s
                  AND raw_source_id=%s FOR UPDATE""",
                (*scope, raw_id),
            ).fetchone()
            if job is None:
                raise problem(
                    status=404,
                    code="RAW_SOURCE_NOT_FOUND",
                    title="原始数据不存在",
                    detail="没有找到对应的处理任务。",
                )
            if job[0] == "DISCARDED":
                pass
            elif job[0] not in ("FAILED", "PARTIALLY_FAILED", "CANCELLED"):
                raise problem(
                    status=409,
                    code="MCAP_DISCARD_NOT_ALLOWED",
                    title="当前记录不可删除",
                    detail="仅处理失败的记录可直接删除。",
                )
            else:
                set_source_status_fn(db, scope, raw_id, "DISCARDED", None)
        db.commit()

    if storage is not None and discarded_ids:
        from hc_data_platform.lerobot_imports.mcap_retention import purge_failed

        handler = SimpleNamespace(connections=connections_fn(), storage=storage)
        for ident in discarded_ids:
            try:
                with connections_fn()() as lock:
                    if not lock.execute(
                        "SELECT pg_try_advisory_lock(hashtextextended(%s,0))",
                        ("mcap:" + ident,),
                    ).fetchone()[0]:
                        continue
                    try:
                        purge_failed(handler, scope, ident)
                    finally:
                        lock.execute(
                            "SELECT pg_advisory_unlock(hashtextextended(%s,0))",
                            ("mcap:" + ident,),
                        )
            except Exception:
                logging.getLogger(__name__).warning(
                    "best-effort cleanup for discarded MCAP %s failed", ident, exc_info=True
                )
    return progress_fn(scope, raw_id, manifest)

