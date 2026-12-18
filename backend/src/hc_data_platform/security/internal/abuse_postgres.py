"""PostgreSQL-backed distributed authentication abuse protection."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from hc_data_platform.core.dbapi import (
    fence_connection_if_bound,
    normalize_postgres_dsn,
    pooled_psycopg_connect,
)
from hc_data_platform.core.errors import ProblemException

from .abuse_models import (
    _AUTH_BUCKET_RETENTION,
    AuthAbusePolicy,
    PublicAuthAttempt,
    RateLimit,
    RateLimitDimension,
    _key,
    _rate_limited,
)


class PostgresAbuseProtection:
    """Transactional PostgreSQL adapter shared by every API replica."""

    def __init__(
        self,
        connection_factory: Callable[[], Any],
        *,
        hmac_secret: str,
        policy: AuthAbusePolicy | None = None,
    ) -> None:
        if len(hmac_secret) < 32:
            raise ValueError("auth abuse HMAC secret must contain at least 32 characters")
        self._connection_factory: Callable[[], Any] = lambda: fence_connection_if_bound(
            connection_factory()
        )
        self._secret = hmac_secret.encode("utf-8")
        self._policy = policy or AuthAbusePolicy()

    @classmethod
    def from_dsn(
        cls,
        dsn: str,
        *,
        hmac_secret: str,
        policy: AuthAbusePolicy | None = None,
    ) -> PostgresAbuseProtection:
        normalized = normalize_postgres_dsn(dsn)

        def connect() -> Any:
            return pooled_psycopg_connect(normalized)

        return cls(connect, hmac_secret=hmac_secret, policy=policy)

    def check(self, attempt: PublicAuthAttempt, *, request_id: str) -> bool:
        connection = self._connection_factory()
        cursor = connection.cursor()
        denial: ProblemException | None = None
        challenge_required = False
        try:
            timestamp = self._database_timestamp(cursor)
            self._purge_expired(cursor, timestamp)
            subject_key = self._subject_key(attempt)
            if attempt.operation == "LOGIN":
                cursor.execute(
                    """
                    SELECT next_allowed_at, locked_until
                    FROM access_control.auth_login_states
                    WHERE subject_key_hash = %s
                    FOR UPDATE
                    """,
                    (subject_key,),
                )
                state = cursor.fetchone()
                if state is not None:
                    next_allowed_at, locked_until = state
                    until = locked_until or next_allowed_at
                    if until is not None and until > timestamp:
                        self._audit(
                            cursor,
                            action="auth.login.locked.denied",
                            resource_id=subject_key,
                            request_id=request_id,
                            safe_details={"reason": "TEMPORARY_LOCK"},
                            occurred_at=timestamp,
                        )
                        denial = _rate_limited(
                            code="AUTH_ACCOUNT_TEMPORARILY_LOCKED",
                            until=until,
                            now=timestamp,
                        )
            if denial is None:
                for dimension, limit in self._policy.limits_for(attempt.operation):
                    denial = self._check_bucket(
                        cursor,
                        attempt=attempt,
                        dimension=dimension,
                        limit=limit,
                        timestamp=timestamp,
                        request_id=request_id,
                    )
                    if denial is not None:
                        break
            if denial is None and attempt.operation == "LOGIN":
                cursor.execute(
                    """
                    SELECT challenge_required_at
                    FROM access_control.auth_rate_limit_buckets
                    WHERE operation = 'LOGIN' AND dimension = 'SUBJECT'
                      AND bucket_key_hash = %s
                    FOR UPDATE
                    """,
                    (self._bucket_key(attempt, "SUBJECT"),),
                )
                row = cursor.fetchone()
                challenge_required = row is not None and row[0] is not None
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()
            connection.close()
        if denial is not None:
            raise denial
        return challenge_required

    def check_authenticated(self, *, operation: str, subject_hint: str | None) -> None:
        del operation, subject_hint

    def record_login_failure(
        self,
        attempt: PublicAuthAttempt,
        *,
        principal_id: str | None,
        request_id: str,
    ) -> None:
        if attempt.operation != "LOGIN":
            raise ValueError("only login failures may update login state")
        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
            timestamp = self._database_timestamp(cursor)
            self._purge_expired(cursor, timestamp)
            subject_key = self._subject_key(attempt)
            cursor.execute(
                """
                INSERT INTO access_control.auth_login_states (
                    subject_key_hash, principal_id, expires_at
                ) VALUES (%s, %s::uuid, %s)
                ON CONFLICT (subject_key_hash) DO NOTHING
                """,
                (subject_key, principal_id, timestamp + _AUTH_BUCKET_RETENTION),
            )
            cursor.execute(
                """
                SELECT principal_id::text, consecutive_failures, failure_window_started_at,
                       last_failed_at
                FROM access_control.auth_login_states
                WHERE subject_key_hash = %s
                FOR UPDATE
                """,
                (subject_key,),
            )
            row = cursor.fetchone()
            if row is None:
                raise RuntimeError("auth login state insert was not visible")
            prior_principal_id, failures, started_at, last_failed_at = row
            window = timedelta(seconds=self._policy.failure_window_seconds)
            if last_failed_at is None or timestamp >= last_failed_at + window:
                failures = 1
                started_at = timestamp
            else:
                failures = int(failures) + 1
            next_allowed_at: datetime | None = None
            locked_at: datetime | None = None
            locked_until: datetime | None = None
            action: str | None = None
            safe_details: dict[str, object] | None = None
            if failures >= self._policy.lock_after_failures:
                locked_at = timestamp
                locked_until = timestamp + timedelta(seconds=self._policy.lock_seconds)
                next_allowed_at = locked_until
                action = "auth.login.locked"
                safe_details = {"reason": "TEMPORARY_LOCK", "failure_count": failures}
            elif failures >= self._policy.delay_after_failures:
                exponent = failures - self._policy.delay_after_failures
                delay = min(
                    self._policy.delay_initial_seconds * (2**exponent),
                    self._policy.delay_max_seconds,
                )
                next_allowed_at = timestamp + timedelta(seconds=delay)
                action = "auth.login.delay.applied"
                safe_details = {"reason": "PROGRESSIVE_DELAY", "failure_count": failures}
            expires_at = max(
                timestamp + _AUTH_BUCKET_RETENTION,
                next_allowed_at or timestamp,
                locked_until or timestamp,
            )
            cursor.execute(
                """
                UPDATE access_control.auth_login_states
                SET principal_id = COALESCE(%s::uuid, principal_id),
                    consecutive_failures = %s,
                    failure_window_started_at = %s,
                    last_failed_at = %s,
                    next_allowed_at = %s,
                    locked_at = %s,
                    locked_until = %s,
                    updated_at = %s,
                    expires_at = %s
                WHERE subject_key_hash = %s
                """,
                (
                    principal_id or prior_principal_id,
                    failures,
                    started_at,
                    timestamp,
                    next_allowed_at,
                    locked_at,
                    locked_until,
                    timestamp,
                    expires_at,
                    subject_key,
                ),
            )
            if failures >= self._policy.challenge_after_failures:
                cursor.execute(
                    """
                    UPDATE access_control.auth_rate_limit_buckets
                    SET challenge_required_at = COALESCE(challenge_required_at, %s),
                        updated_at = %s
                    WHERE operation = 'LOGIN' AND dimension = 'SUBJECT'
                      AND bucket_key_hash = %s
                    """,
                    (timestamp, timestamp, self._bucket_key(attempt, "SUBJECT")),
                )
            if action is not None and safe_details is not None:
                self._audit(
                    cursor,
                    action=action,
                    resource_id=subject_key,
                    request_id=request_id,
                    safe_details=safe_details,
                    occurred_at=timestamp,
                    actor_id=principal_id or prior_principal_id,
                )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()
            connection.close()

    def record_login_success(self, attempt: PublicAuthAttempt, *, request_id: str) -> None:
        del request_id
        if attempt.operation != "LOGIN":
            return
        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
            timestamp = self._database_timestamp(cursor)
            subject_key = self._subject_key(attempt)
            cursor.execute(
                "DELETE FROM access_control.auth_login_states WHERE subject_key_hash = %s",
                (subject_key,),
            )
            cursor.execute(
                """
                UPDATE access_control.auth_rate_limit_buckets
                SET challenge_required_at = NULL, updated_at = %s
                WHERE operation = 'LOGIN' AND dimension = 'SUBJECT'
                  AND bucket_key_hash = %s
                """,
                (timestamp, self._bucket_key(attempt, "SUBJECT")),
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()
            connection.close()

    def record_challenge_denied(
        self,
        attempt: PublicAuthAttempt,
        *,
        reason: str,
        request_id: str,
    ) -> None:
        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
            timestamp = self._database_timestamp(cursor)
            action = (
                "auth.challenge.denied"
                if reason in {"AUTH_CHALLENGE_REQUIRED", "AUTH_CHALLENGE_INVALID"}
                else "auth.challenge.unavailable"
            )
            self._audit(
                cursor,
                action=action,
                resource_id=self._subject_key(attempt),
                request_id=request_id,
                safe_details={"provider": "TURNSTILE", "reason": reason},
                occurred_at=timestamp,
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()
            connection.close()

    def unlock_account(
        self,
        *,
        principal_id: str,
        actor_id: str,
        request_id: str,
    ) -> bool:
        """Clear one active temporary lock atomically and audit only a real transition."""

        connection = self._connection_factory()
        cursor = connection.cursor()
        try:
            timestamp = self._database_timestamp(cursor)
            self._purge_expired(cursor, timestamp)
            cursor.execute(
                """
                SELECT subject_key_hash, locked_until
                FROM access_control.auth_login_states
                WHERE principal_id = %s::uuid
                FOR UPDATE
                """,
                (principal_id,),
            )
            row = cursor.fetchone()
            if row is None or row[1] is None or row[1] <= timestamp:
                connection.commit()
                return False
            subject_key = str(row[0])
            cursor.execute(
                "DELETE FROM access_control.auth_login_states WHERE subject_key_hash = %s",
                (subject_key,),
            )
            self._audit(
                cursor,
                action="auth.login.unlocked",
                resource_type="account",
                resource_id=principal_id,
                request_id=request_id,
                safe_details={"reason": "ADMIN_UNLOCK"},
                occurred_at=timestamp,
                actor_id=actor_id,
                outcome="SUCCEEDED",
            )
            connection.commit()
            return True
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()
            connection.close()

    def _check_bucket(
        self,
        cursor: Any,
        *,
        attempt: PublicAuthAttempt,
        dimension: RateLimitDimension,
        limit: RateLimit,
        timestamp: datetime,
        request_id: str,
    ) -> ProblemException | None:
        key = self._bucket_key(attempt, dimension)
        cursor.execute(
            """
            INSERT INTO access_control.auth_rate_limit_buckets (
                operation, dimension, bucket_key_hash, window_started_at,
                attempt_count, expires_at
            ) VALUES (%s, %s, %s, %s, 0, %s)
            ON CONFLICT (operation, dimension, bucket_key_hash) DO NOTHING
            """,
            (
                attempt.operation,
                dimension,
                key,
                timestamp,
                timestamp + _AUTH_BUCKET_RETENTION,
            ),
        )
        cursor.execute(
            """
            SELECT window_started_at, attempt_count, blocked_until
            FROM access_control.auth_rate_limit_buckets
            WHERE operation = %s AND dimension = %s AND bucket_key_hash = %s
            FOR UPDATE
            """,
            (attempt.operation, dimension, key),
        )
        row = cursor.fetchone()
        if row is None:
            raise RuntimeError("auth rate-limit bucket insert was not visible")
        started_at, count, blocked_until = row
        window = timedelta(seconds=limit.window_seconds)
        until = started_at + window
        if blocked_until is not None and blocked_until > timestamp:
            return self._rate_denial(
                cursor, key=key, request_id=request_id, timestamp=timestamp, until=blocked_until
            )
        if timestamp >= until:
            cursor.execute(
                """
                UPDATE access_control.auth_rate_limit_buckets
                SET window_started_at = %s, attempt_count = 1, blocked_until = NULL,
                    updated_at = %s, expires_at = %s
                WHERE operation = %s AND dimension = %s AND bucket_key_hash = %s
                """,
                (
                    timestamp,
                    timestamp,
                    timestamp + _AUTH_BUCKET_RETENTION,
                    attempt.operation,
                    dimension,
                    key,
                ),
            )
            return None
        if int(count) >= limit.limit:
            cursor.execute(
                """
                UPDATE access_control.auth_rate_limit_buckets
                SET blocked_until = %s, updated_at = %s, expires_at = %s
                WHERE operation = %s AND dimension = %s AND bucket_key_hash = %s
                """,
                (
                    until,
                    timestamp,
                    max(timestamp + _AUTH_BUCKET_RETENTION, until),
                    attempt.operation,
                    dimension,
                    key,
                ),
            )
            return self._rate_denial(
                cursor, key=key, request_id=request_id, timestamp=timestamp, until=until
            )
        cursor.execute(
            """
            UPDATE access_control.auth_rate_limit_buckets
            SET attempt_count = attempt_count + 1, updated_at = %s, expires_at = %s
            WHERE operation = %s AND dimension = %s AND bucket_key_hash = %s
            """,
            (timestamp, timestamp + _AUTH_BUCKET_RETENTION, attempt.operation, dimension, key),
        )
        return None

    def _rate_denial(
        self,
        cursor: Any,
        *,
        key: str,
        request_id: str,
        timestamp: datetime,
        until: datetime,
    ) -> ProblemException:
        self._audit(
            cursor,
            action="auth.rate_limit.denied",
            resource_id=key,
            request_id=request_id,
            safe_details={"reason": "RATE_LIMIT"},
            occurred_at=timestamp,
        )
        return _rate_limited(code="AUTH_RATE_LIMITED", until=until, now=timestamp)

    def _purge_expired(self, cursor: Any, timestamp: datetime) -> None:
        # Bounded cleanup prevents random usernames and networks from growing the state tables
        # without bound while avoiding a table-wide delete on any authentication request.
        for relation in (
            "access_control.auth_login_states",
            "access_control.auth_rate_limit_buckets",
        ):
            cursor.execute(
                f"""
                DELETE FROM {relation}
                WHERE ctid IN (
                    SELECT ctid FROM {relation}
                    WHERE expires_at <= %s
                    ORDER BY expires_at
                    LIMIT 128
                )
                """,
                (timestamp,),
            )

    def _database_timestamp(self, cursor: Any) -> datetime:
        cursor.execute("SELECT clock_timestamp()")
        row = cursor.fetchone()
        if row is None:
            raise RuntimeError("PostgreSQL did not return a clock timestamp")
        timestamp = row[0]
        if not isinstance(timestamp, datetime) or timestamp.tzinfo is None:
            raise RuntimeError("PostgreSQL returned an invalid clock timestamp")
        return timestamp.astimezone(timezone.utc)

    def _subject_key(self, attempt: PublicAuthAttempt) -> str:
        return _key(self._secret, "subject", attempt.subject_hint)

    def _bucket_key(self, attempt: PublicAuthAttempt, dimension: RateLimitDimension) -> str:
        value = {
            "GLOBAL": "global",
            "SOURCE": attempt.source_network,
            "SUBJECT": attempt.subject_hint,
        }[dimension]
        return _key(self._secret, f"{attempt.operation.lower()}:{dimension.lower()}", value)

    @staticmethod
    def _audit(
        cursor: Any,
        *,
        action: str,
        resource_type: str = "authentication",
        resource_id: str,
        request_id: str,
        safe_details: dict[str, object],
        occurred_at: datetime,
        actor_id: str | None = None,
        outcome: str = "DENIED",
    ) -> None:
        cursor.execute(
            """
            INSERT INTO access_control.audit_events (
                event_id, scope_kind, project_id, actor_id, action, resource_type,
                resource_id, request_id, outcome, safe_details, occurred_at
            ) VALUES (
                %s::uuid, 'PLATFORM', NULL, %s, %s, %s,
                %s, %s, %s, %s::jsonb, %s
            )
            """,
            (
                str(uuid4()),
                actor_id,
                action,
                resource_type,
                resource_id,
                request_id,
                outcome,
                json.dumps(safe_details, sort_keys=True),
                occurred_at,
            ),
        )
