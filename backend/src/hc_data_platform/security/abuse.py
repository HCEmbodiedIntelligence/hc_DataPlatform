"""Distributed public-auth admission, privacy-preserving lock state, and client IP handling.

The tables behind this module contain only keyed HMAC digests.  Keep raw usernames,
addresses, forwarded-header values, browser identifiers, and challenge responses at the HTTP
boundary; none belongs in persistence, audit payloads, exceptions, or logs.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from threading import RLock

from .internal.abuse_models import (
    AbuseProtection as AbuseProtection,
)
from .internal.abuse_models import (
    AuthAbusePolicy as AuthAbusePolicy,
)
from .internal.abuse_models import (
    PublicAuthAttempt as PublicAuthAttempt,
)
from .internal.abuse_models import (
    PublicAuthOperation as PublicAuthOperation,
)
from .internal.abuse_models import (
    RateLimit as RateLimit,
)
from .internal.abuse_models import (
    RateLimitDimension as RateLimitDimension,
)
from .internal.abuse_models import (
    UnconfiguredAbuseProtection as UnconfiguredAbuseProtection,
)
from .internal.abuse_models import (
    _key as _key,
)
from .internal.abuse_models import (
    _rate_limited as _rate_limited,
)
from .internal.abuse_models import (
    _retry_after as _retry_after,
)
from .internal.abuse_models import (
    _utc_now as _utc_now,
)
from .internal.abuse_models import (
    client_network_from_request as client_network_from_request,
)
from .internal.abuse_models import (
    policy_from_settings as policy_from_settings,
)
from .internal.abuse_postgres import PostgresAbuseProtection as PostgresAbuseProtection


@dataclass(slots=True)
class _Bucket:
    window_started_at: datetime
    attempt_count: int
    blocked_until: datetime | None
    challenge_required_at: datetime | None = None


@dataclass(slots=True)
class _LoginState:
    principal_id: str | None
    consecutive_failures: int
    failure_window_started_at: datetime | None
    last_failed_at: datetime | None
    next_allowed_at: datetime | None
    locked_at: datetime | None
    locked_until: datetime | None


class InMemoryAbuseProtection:
    """Deterministic parity adapter used by memory runtime and focused unit tests."""

    def __init__(
        self,
        *,
        hmac_secret: str,
        policy: AuthAbusePolicy | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if len(hmac_secret) < 32:
            raise ValueError("auth abuse HMAC secret must contain at least 32 characters")
        self._secret = hmac_secret.encode("utf-8")
        self._policy = policy or AuthAbusePolicy()
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock = RLock()
        self._buckets: dict[tuple[str, str, str], _Bucket] = {}
        self._states: dict[str, _LoginState] = {}
        self.events: list[tuple[str, str]] = []

    def check(self, attempt: PublicAuthAttempt, *, request_id: str) -> bool:
        del request_id
        with self._lock:
            timestamp = _utc_now(self._clock)
            subject_key = self._subject_key(attempt)
            if attempt.operation == "LOGIN":
                state = self._states.get(subject_key)
                if state is not None:
                    until = state.locked_until or state.next_allowed_at
                    if until is not None and until > timestamp:
                        self.events.append(("auth.login.locked.denied", subject_key))
                        raise _rate_limited(
                            code="AUTH_ACCOUNT_TEMPORARILY_LOCKED",
                            until=until,
                            now=timestamp,
                        )
            for dimension, limit in self._policy.limits_for(attempt.operation):
                key = (attempt.operation, dimension, self._bucket_key(attempt, dimension))
                bucket = self._buckets.get(key)
                window = timedelta(seconds=limit.window_seconds)
                if bucket is None or timestamp >= bucket.window_started_at + window:
                    self._buckets[key] = _Bucket(timestamp, 1, None)
                    continue
                if bucket.blocked_until is not None and bucket.blocked_until > timestamp:
                    self.events.append(("auth.rate_limit.denied", key[2]))
                    raise _rate_limited(
                        code="AUTH_RATE_LIMITED", until=bucket.blocked_until, now=timestamp
                    )
                if bucket.attempt_count >= limit.limit:
                    bucket.blocked_until = bucket.window_started_at + window
                    self.events.append(("auth.rate_limit.denied", key[2]))
                    raise _rate_limited(
                        code="AUTH_RATE_LIMITED", until=bucket.blocked_until, now=timestamp
                    )
                bucket.attempt_count += 1
            if attempt.operation != "LOGIN":
                return False
            subject_bucket = self._buckets.get(
                ("LOGIN", "SUBJECT", self._bucket_key(attempt, "SUBJECT"))
            )
            return subject_bucket is not None and subject_bucket.challenge_required_at is not None

    def check_authenticated(self, *, operation: str, subject_hint: str | None) -> None:
        # The historical extension point covered access-request writes.  Their durable
        # admission policy remains separate; this component intentionally owns only public
        # authentication boundaries so a username/network limiter cannot change approvals.
        del operation, subject_hint

    def record_login_failure(
        self,
        attempt: PublicAuthAttempt,
        *,
        principal_id: str | None,
        request_id: str,
    ) -> None:
        del request_id
        if attempt.operation != "LOGIN":
            raise ValueError("only login failures may update login state")
        with self._lock:
            timestamp = _utc_now(self._clock)
            subject_key = self._subject_key(attempt)
            state = self._states.get(subject_key)
            window = timedelta(seconds=self._policy.failure_window_seconds)
            if (
                state is None
                or state.last_failed_at is None
                or timestamp >= state.last_failed_at + window
            ):
                state = _LoginState(principal_id, 1, timestamp, timestamp, None, None, None)
            else:
                state.consecutive_failures += 1
                state.principal_id = principal_id or state.principal_id
                state.last_failed_at = timestamp
                state.next_allowed_at = None
                state.locked_at = None
                state.locked_until = None
            self._apply_failure_penalty(state, timestamp)
            self._states[subject_key] = state
            if state.locked_until is not None:
                self.events.append(("auth.login.locked", subject_key))
            elif state.next_allowed_at is not None:
                self.events.append(("auth.login.delay.applied", subject_key))
            if state.consecutive_failures >= self._policy.challenge_after_failures:
                self._mark_challenge_required(attempt, timestamp)

    def record_login_success(self, attempt: PublicAuthAttempt, *, request_id: str) -> None:
        del request_id
        if attempt.operation != "LOGIN":
            return
        with self._lock:
            subject_key = self._subject_key(attempt)
            self._states.pop(subject_key, None)
            key = ("LOGIN", "SUBJECT", self._bucket_key(attempt, "SUBJECT"))
            bucket = self._buckets.get(key)
            if bucket is not None:
                bucket.challenge_required_at = None

    def record_challenge_denied(
        self,
        attempt: PublicAuthAttempt,
        *,
        reason: str,
        request_id: str,
    ) -> None:
        del request_id
        with self._lock:
            self.events.append(("auth.challenge.denied", self._subject_key(attempt)))
            if reason not in {"AUTH_CHALLENGE_REQUIRED", "AUTH_CHALLENGE_INVALID"}:
                self.events.append(("auth.challenge.unavailable", self._subject_key(attempt)))

    def unlock_account(
        self,
        *,
        principal_id: str,
        actor_id: str,
        request_id: str,
    ) -> bool:
        del actor_id, request_id
        with self._lock:
            timestamp = _utc_now(self._clock)
            for subject_key, state in tuple(self._states.items()):
                if state.principal_id != principal_id:
                    continue
                if state.locked_until is None or state.locked_until <= timestamp:
                    return False
                del self._states[subject_key]
                self.events.append(("auth.login.unlocked", subject_key))
                return True
            return False

    def _apply_failure_penalty(self, state: _LoginState, timestamp: datetime) -> None:
        failures = state.consecutive_failures
        if failures >= self._policy.lock_after_failures:
            state.locked_at = timestamp
            state.locked_until = timestamp + timedelta(seconds=self._policy.lock_seconds)
            state.next_allowed_at = state.locked_until
            return
        if failures >= self._policy.delay_after_failures:
            exponent = failures - self._policy.delay_after_failures
            delay = min(
                self._policy.delay_initial_seconds * (2**exponent),
                self._policy.delay_max_seconds,
            )
            state.next_allowed_at = timestamp + timedelta(seconds=delay)

    def _mark_challenge_required(self, attempt: PublicAuthAttempt, timestamp: datetime) -> None:
        key = ("LOGIN", "SUBJECT", self._bucket_key(attempt, "SUBJECT"))
        bucket = self._buckets.get(key)
        if bucket is not None and bucket.challenge_required_at is None:
            bucket.challenge_required_at = timestamp

    def _subject_key(self, attempt: PublicAuthAttempt) -> str:
        return _key(self._secret, "subject", attempt.subject_hint)

    def _bucket_key(self, attempt: PublicAuthAttempt, dimension: RateLimitDimension) -> str:
        value = {
            "GLOBAL": "global",
            "SOURCE": attempt.source_network,
            "SUBJECT": attempt.subject_hint,
        }[dimension]
        return _key(self._secret, f"{attempt.operation.lower()}:{dimension.lower()}", value)
