import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from threading import RLock
from typing import Any

from .models import CaptureSlot, Endpoint, RobotPresence, Session

LEASE = 20


def _default_cache_enabled() -> bool:
    disable = os.getenv("HC_TELEOP_DISABLE_CACHE", "").strip().lower()
    if disable in {"1", "true", "yes", "on"}:
        return False
    raw_workers = os.getenv("WEB_CONCURRENCY") or os.getenv("UVICORN_WORKERS") or "1"
    try:
        workers = int(raw_workers)
    except ValueError:
        workers = 1
    return workers <= 1


def _pick_changed(base_val: Any, row_val: Any, cur_val: Any) -> Any:
    return row_val if row_val != base_val else cur_val


def _merge_session(
    base: Session | None,
    row: Session | None,
    current: Session | None,
    *,
    now: float,
) -> Session | None:
    if row == base:
        return current
    if row is None:
        if current is None or base is None:
            return current if row is None and base is None else None
        if current.id != base.id or base.expires <= now < current.expires:
            return current
        return None
    if current is None:
        if base is not None and row.id == base.id:
            return None
        return row
    if base is None:
        return current if current.expires > row.expires else row
    if row.id == base.id == current.id:
        expires = (
            max(current.expires, row.expires)
            if row.expires != base.expires and current.expires != base.expires
            else _pick_changed(base.expires, row.expires, current.expires)
        )
        return Session(
            id=current.id,
            owner=_pick_changed(base.owner, row.owner, current.owner),
            expires=expires,
            offer=_pick_changed(base.offer, row.offer, current.offer),
            answer=_pick_changed(base.answer, row.answer, current.answer),
        )
    if row.id == base.id and current.id != base.id:
        return current
    return row


def _merge_capture(
    base: CaptureSlot | None,
    base_rev: int,
    row: CaptureSlot | None,
    row_rev: int,
    current: CaptureSlot | None,
    cur_rev: int,
) -> tuple[CaptureSlot | None, int]:
    if row == base and row_rev == base_rev:
        return current, cur_rev
    if current is None:
        return row, max(cur_rev, row_rev)
    if (
        base is not None
        and row is not None
        and base.command.request_id == row.command.request_id == current.command.request_id
    ):
        receipt = _pick_changed(base.receipt, row.receipt, current.receipt)
        merged_slot = CaptureSlot(
            owner=_pick_changed(base.owner, row.owner, current.owner),
            instance_id=_pick_changed(base.instance_id, row.instance_id, current.instance_id),
            command=_pick_changed(base.command, row.command, current.command),
            expires=_pick_changed(base.expires, row.expires, current.expires),
            delivered=current.delivered or row.delivered,
            record_id=_pick_changed(base.record_id, row.record_id, current.record_id),
            previous_state=_pick_changed(
                base.previous_state, row.previous_state, current.previous_state
            ),
            receipt=receipt,
        )
        if current.receipt == row.receipt and row_rev != base_rev:
            rev = max(cur_rev, row_rev)
        else:
            rev = max(cur_rev + max(0, row_rev - base_rev), row_rev)
        return merged_slot, rev
    if (
        base is not None
        and current.command.request_id != base.command.request_id
        and (row is None or row.command.request_id == base.command.request_id)
    ):
        return current, cur_rev
    return row, max(cur_rev, row_rev)


def _merge_endpoint(base: Endpoint, row: Endpoint, current: Endpoint) -> Endpoint:
    merged_instance_id = _pick_changed(base.instance_id, row.instance_id, current.instance_id)
    merged_seen = (
        max(current.seen, row.seen) if merged_instance_id == current.instance_id else row.seen
    )
    merged_session = _merge_session(base.session, row.session, current.session, now=merged_seen)
    merged_capture, merged_revision = _merge_capture(
        base.capture,
        base.capture_revision,
        row.capture,
        row.capture_revision,
        current.capture,
        current.capture_revision,
    )
    return Endpoint(
        instance_id=merged_instance_id,
        name=_pick_changed(base.name, row.name, current.name),
        seen=merged_seen,
        session=merged_session,
        capture_project=_pick_changed(
            base.capture_project, row.capture_project, current.capture_project
        ),
        capture_tasks=_pick_changed(base.capture_tasks, row.capture_tasks, current.capture_tasks),
        capture_revision=merged_revision,
        capture=merged_capture,
    )


class PresenceStore:
    """One transaction per robot, including its exclusive operator lease.

    Note: ``_cache`` throttles unchanged heartbeats in-memory within a single
    API worker process and automatically disables itself when multi-worker mode
    (``WEB_CONCURRENCY`` / ``UVICORN_WORKERS`` > 1) or ``HC_TELEOP_DISABLE_CACHE=1``
    is active unless explicitly overridden via ``cache_enabled``.
    """

    def __init__(
        self,
        connect: Callable[[], Any] | None = None,
        *,
        cache_enabled: bool | None = None,
    ):
        self.connect = connect
        self.cache_enabled = _default_cache_enabled() if cache_enabled is None else cache_enabled
        self.rows: dict[tuple[str, str], Endpoint] = {}
        self._cache: dict[tuple[str, str], tuple[Endpoint, float]] = {}
        self._generations: dict[tuple[str, str], int] = {}
        self.lock = RLock()

    def _store_cache(self, org: str, robot: str, ep: Endpoint, persisted_seen: float) -> None:
        if not self.cache_enabled:
            return
        with self.lock:
            cur_cached = self._cache.get((org, robot))
            next_ep = ep.model_copy(deep=True)
            if (
                cur_cached is not None
                and cur_cached[0].instance_id == next_ep.instance_id
                and cur_cached[0].seen > next_ep.seen
            ):
                next_ep.seen = cur_cached[0].seen
            self._generations[org, robot] = self._generations.get((org, robot), 0) + 1
            self._cache[org, robot] = (next_ep, persisted_seen)

    @contextmanager
    def edit(
        self,
        org: str,
        robot: str,
        *,
        initial: Endpoint | None = None,
        heartbeat_persist_interval: float = 0.0,
    ) -> Iterator[Endpoint | None]:
        if self.connect is None:
            with self.lock:
                previous = self.rows.get((org, robot), initial)
                row = previous.model_copy(deep=True) if previous else None
                yield row
                if row:
                    self.rows[org, robot] = row
            return

        if self.cache_enabled and heartbeat_persist_interval > 0:
            with self.lock:
                cached = self._cache.get((org, robot))
                start_gen = self._generations.get((org, robot), 0)
            if cached is not None:
                cached_ep, persisted_seen = cached
                if initial is None or (
                    cached_ep.instance_id == initial.instance_id
                    and cached_ep.name == initial.name
                    and 0.0 <= (initial.seen - persisted_seen) < heartbeat_persist_interval
                ):
                    base = cached_ep.model_copy(deep=True)
                    row = cached_ep.model_copy(deep=True)
                    before_state = base.model_dump(exclude={"seen"})
                    yield row
                    within_window = 0.0 <= (row.seen - persisted_seen) < heartbeat_persist_interval
                    unchanged = row.model_dump(exclude={"seen"}) == before_state
                    if within_window and unchanged:
                        with self.lock:
                            cur_cached = self._cache.get((org, robot))
                            cur_gen = self._generations.get((org, robot), 0)
                            if cur_cached is not None and cur_gen == start_gen:
                                self._generations[org, robot] = cur_gen + 1
                                self._cache[org, robot] = (
                                    row.model_copy(deep=True),
                                    persisted_seen,
                                )
                                return
                            if (
                                cur_cached is not None
                                and cur_cached[0].instance_id == row.instance_id
                                and 0.0 <= (row.seen - cur_cached[1]) < heartbeat_persist_interval
                            ):
                                latest = cur_cached[0].model_copy(deep=True)
                                latest.seen = max(latest.seen, row.seen)
                                self._generations[org, robot] = cur_gen + 1
                                self._cache[org, robot] = (latest, cur_cached[1])
                                return

                    with self.connect() as db, db.cursor() as cur:
                        cur.execute(
                            """SELECT document FROM ingest.teleoperation_endpoints
                            WHERE organization_id=%s AND robot_id=%s FOR UPDATE""",
                            (org, robot),
                        )
                        locked = cur.fetchone()
                        if locked is None:
                            merged = row
                            cur.execute(
                                """INSERT INTO ingest.teleoperation_endpoints
                                (organization_id,robot_id,document) VALUES (%s,%s,%s::jsonb)
                                ON CONFLICT (organization_id,robot_id) DO NOTHING
                                RETURNING document""",
                                (org, robot, merged.model_dump_json()),
                            )
                            inserted = cur.fetchone()
                            if inserted is None:
                                cur.execute(
                                    """SELECT document FROM ingest.teleoperation_endpoints
                                    WHERE organization_id=%s AND robot_id=%s FOR UPDATE""",
                                    (org, robot),
                                )
                                locked = cur.fetchone()
                                if locked is not None:
                                    merged = _merge_endpoint(
                                        base, row, Endpoint.model_validate(locked[0])
                                    )
                                    cur.execute(
                                        """UPDATE ingest.teleoperation_endpoints
                                        SET document=%s::jsonb
                                        WHERE organization_id=%s AND robot_id=%s""",
                                        (merged.model_dump_json(), org, robot),
                                    )
                        else:
                            current = Endpoint.model_validate(locked[0])
                            merged = _merge_endpoint(base, row, current)
                            cur.execute(
                                """UPDATE ingest.teleoperation_endpoints SET document=%s::jsonb
                                WHERE organization_id=%s AND robot_id=%s""",
                                (merged.model_dump_json(), org, robot),
                            )
                    self._store_cache(org, robot, merged, merged.seen)
                    return

        cache_update: tuple[Endpoint, float] | None = None
        with self.connect() as db, db.cursor() as cur:
            cur.execute(
                """SELECT document FROM ingest.teleoperation_endpoints
                WHERE organization_id=%s AND robot_id=%s FOR UPDATE""",
                (org, robot),
            )
            result = cur.fetchone()
            newly_inserted = False
            if result is None and initial is not None:
                cur.execute(
                    """INSERT INTO ingest.teleoperation_endpoints
                    (organization_id,robot_id,document) VALUES (%s,%s,%s::jsonb)
                    ON CONFLICT DO NOTHING RETURNING document""",
                    (org, robot, initial.model_dump_json()),
                )
                result = cur.fetchone()
                if result is not None:
                    newly_inserted = True
                else:
                    cur.execute(
                        """SELECT document FROM ingest.teleoperation_endpoints
                        WHERE organization_id=%s AND robot_id=%s FOR UPDATE""",
                        (org, robot),
                    )
                    result = cur.fetchone()
            row = Endpoint.model_validate(result[0]) if result else None
            persisted_seen = row.seen if row is not None else 0.0
            if row is not None and self.cache_enabled:
                with self.lock:
                    cached = self._cache.get((org, robot))
                if (
                    cached is not None
                    and cached[0].instance_id == row.instance_id
                    and cached[0].seen > row.seen
                ):
                    # Preserve fresher throttled heartbeats stored in process memory.
                    row.seen = cached[0].seen
            before_full = row.model_dump() if (row is not None and newly_inserted) else None
            before_state = (
                row.model_dump(exclude={"seen"})
                if (row is not None and not newly_inserted and heartbeat_persist_interval > 0)
                else None
            )
            yield row
            if row is not None:
                if newly_inserted:
                    should_persist = row.model_dump() != before_full
                elif heartbeat_persist_interval <= 0 or before_state is None:
                    should_persist = True
                else:
                    should_persist = (
                        row.model_dump(exclude={"seen"}) != before_state
                        or not (0.0 <= (row.seen - persisted_seen) < heartbeat_persist_interval)
                    )
                if should_persist:
                    cur.execute(
                        """UPDATE ingest.teleoperation_endpoints SET document=%s::jsonb
                        WHERE organization_id=%s AND robot_id=%s""",
                        (row.model_dump_json(), org, robot),
                    )
                    next_persisted_seen = row.seen
                else:
                    next_persisted_seen = persisted_seen
                cache_update = (row.model_copy(deep=True), next_persisted_seen)
        if cache_update is not None:
            self._store_cache(org, robot, cache_update[0], cache_update[1])

    def online(self, org: str, now: float) -> list[RobotPresence]:
        if self.connect is None:
            with self.lock:
                rows = [
                    (rid, r.name, r.seen, bool(r.session and r.session.expires > now))
                    for (tenant, rid), r in self.rows.items()
                    if tenant == org and r.seen > now - LEASE
                ]
        else:
            with self.connect() as db, db.cursor() as cur:
                cur.execute(
                    """SELECT robot_id, document->>'name',
                    (document->>'seen')::double precision,
                    COALESCE((document#>>'{session,expires}')::double precision > %s, false)
                    FROM ingest.teleoperation_endpoints WHERE organization_id=%s
                    AND (document->>'seen')::double precision > %s""",
                    (now, org, now - LEASE),
                )
                db_rows = cur.fetchall()
            by_robot: dict[str, tuple[str, str, float, bool]] = {
                str(rid): (str(rid), str(name), float(seen), bool(busy))
                for rid, name, seen, busy in db_rows
            }
            if self.cache_enabled:
                with self.lock:
                    for (tenant, rid), (ep, _persisted) in self._cache.items():
                        if tenant != org or ep.seen <= now - LEASE:
                            continue
                        existing = by_robot.get(rid)
                        if existing is None or ep.seen > existing[2]:
                            by_robot[rid] = (
                                rid,
                                ep.name,
                                ep.seen,
                                bool(ep.session and ep.session.expires > now),
                            )
            rows = list(by_robot.values())
        return [
            RobotPresence(robot_id=rid, name=name, last_seen=seen, busy=busy)
            for rid, name, seen, busy in sorted(rows)
        ]
