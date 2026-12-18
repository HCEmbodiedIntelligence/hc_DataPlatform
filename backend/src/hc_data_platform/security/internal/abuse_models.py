"""Shared auth-abuse models, policy thresholds, protocols, and key helpers."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from math import ceil
from typing import Any, Literal, Protocol

from hc_data_platform.core.errors import ProblemException, problem

PublicAuthOperation = Literal["LOGIN", "REGISTER", "PASSWORD_RECOVERY"]
RateLimitDimension = Literal["GLOBAL", "SOURCE", "SUBJECT"]

_MAX_RETRY_AFTER_SECONDS = 86_400
_AUTH_BUCKET_RETENTION = timedelta(days=1)


@dataclass(frozen=True, slots=True)
class PublicAuthAttempt:
    """Unpersisted public-request facts supplied by the HTTP boundary."""

    operation: PublicAuthOperation
    source_network: str
    subject_hint: str

    def __post_init__(self) -> None:
        if not self.source_network or not self.subject_hint:
            raise ValueError("public authentication attempt fields must be non-empty")


@dataclass(frozen=True, slots=True)
class RateLimit:
    limit: int
    window_seconds: int

    def __post_init__(self) -> None:
        if self.limit < 1:
            raise ValueError("rate-limit count must be positive")
        if self.window_seconds < 1:
            raise ValueError("rate-limit window must be positive")


@dataclass(frozen=True, slots=True)
class AuthAbusePolicy:
    """All numeric admission and lockout thresholds, supplied only from Settings."""

    login_source: RateLimit = RateLimit(limit=30, window_seconds=60)
    login_subject: RateLimit = RateLimit(limit=20, window_seconds=900)
    register_source: RateLimit = RateLimit(limit=5, window_seconds=600)
    register_subject: RateLimit = RateLimit(limit=3, window_seconds=3600)
    global_limit: RateLimit = RateLimit(limit=1000, window_seconds=60)
    failure_window_seconds: int = 900
    challenge_after_failures: int = 3
    delay_after_failures: int = 5
    delay_initial_seconds: int = 30
    delay_max_seconds: int = 600
    lock_after_failures: int = 10
    lock_seconds: int = 3600

    def __post_init__(self) -> None:
        if self.failure_window_seconds < 1:
            raise ValueError("failure window must be positive")
        if not 1 <= self.challenge_after_failures <= self.delay_after_failures:
            raise ValueError("challenge threshold must not exceed delay threshold")
        if self.delay_after_failures > self.lock_after_failures:
            raise ValueError("delay threshold must not exceed lock threshold")
        if self.delay_initial_seconds < 1 or self.delay_max_seconds < self.delay_initial_seconds:
            raise ValueError("progressive delay bounds are invalid")
        if self.lock_seconds < 1:
            raise ValueError("temporary lock duration must be positive")

    def limits_for(
        self, operation: PublicAuthOperation
    ) -> tuple[tuple[RateLimitDimension, RateLimit], ...]:
        if operation == "LOGIN":
            return (
                ("GLOBAL", self.global_limit),
                ("SOURCE", self.login_source),
                ("SUBJECT", self.login_subject),
            )
        return (
            ("GLOBAL", self.global_limit),
            ("SOURCE", self.register_source),
            ("SUBJECT", self.register_subject),
        )


def policy_from_settings(settings: Any) -> AuthAbusePolicy:
    """Project Settings into the dependency-free policy used by memory and PostgreSQL."""

    return AuthAbusePolicy(
        login_source=RateLimit(
            limit=settings.auth_login_source_rate_limit,
            window_seconds=settings.auth_login_source_rate_window_seconds,
        ),
        login_subject=RateLimit(
            limit=settings.auth_login_subject_rate_limit,
            window_seconds=settings.auth_login_subject_rate_window_seconds,
        ),
        register_source=RateLimit(
            limit=settings.auth_registration_source_rate_limit,
            window_seconds=settings.auth_registration_source_rate_window_seconds,
        ),
        register_subject=RateLimit(
            limit=settings.auth_registration_subject_rate_limit,
            window_seconds=settings.auth_registration_subject_rate_window_seconds,
        ),
        global_limit=RateLimit(
            limit=settings.auth_global_rate_limit,
            window_seconds=settings.auth_global_rate_window_seconds,
        ),
        failure_window_seconds=settings.auth_login_failure_window_seconds,
        challenge_after_failures=settings.auth_login_challenge_after_failures,
        delay_after_failures=settings.auth_login_delay_after_failures,
        delay_initial_seconds=settings.auth_login_delay_initial_seconds,
        delay_max_seconds=settings.auth_login_delay_max_seconds,
        lock_after_failures=settings.auth_login_lock_after_failures,
        lock_seconds=settings.auth_login_lock_seconds,
    )


class AbuseProtection(Protocol):
    def check(self, attempt: PublicAuthAttempt, *, request_id: str) -> bool: ...

    def check_authenticated(self, *, operation: str, subject_hint: str | None) -> None: ...

    def record_login_failure(
        self,
        attempt: PublicAuthAttempt,
        *,
        principal_id: str | None,
        request_id: str,
    ) -> None: ...

    def record_login_success(self, attempt: PublicAuthAttempt, *, request_id: str) -> None: ...

    def record_challenge_denied(
        self,
        attempt: PublicAuthAttempt,
        *,
        reason: str,
        request_id: str,
    ) -> None: ...

    def unlock_account(
        self,
        *,
        principal_id: str,
        actor_id: str,
        request_id: str,
    ) -> bool: ...


class UnconfiguredAbuseProtection:
    """Local/test fallback; Settings rejects it in staging and production."""

    def check(self, attempt: PublicAuthAttempt, *, request_id: str) -> bool:
        del attempt, request_id
        return False

    def check_authenticated(self, *, operation: str, subject_hint: str | None) -> None:
        del operation, subject_hint

    def record_login_failure(
        self,
        attempt: PublicAuthAttempt,
        *,
        principal_id: str | None,
        request_id: str,
    ) -> None:
        del attempt, principal_id, request_id

    def record_login_success(self, attempt: PublicAuthAttempt, *, request_id: str) -> None:
        del attempt, request_id

    def record_challenge_denied(
        self,
        attempt: PublicAuthAttempt,
        *,
        reason: str,
        request_id: str,
    ) -> None:
        del attempt, reason, request_id

    def unlock_account(
        self,
        *,
        principal_id: str,
        actor_id: str,
        request_id: str,
    ) -> bool:
        del principal_id, actor_id, request_id
        return False


def client_network_from_request(
    *,
    peer_host: str | None,
    forwarded_for: str | None,
    mode: Literal["peer", "trusted_proxy"],
    trusted_proxy_cidrs: tuple[str, ...],
) -> str:
    """Return an address-prefix string only after an explicit proxy trust decision."""

    peer = _parse_ip(peer_host)
    trusted_networks = tuple(
        ipaddress.ip_network(value, strict=False) for value in trusted_proxy_cidrs
    )
    if mode == "peer":
        return _network_prefix(peer)

    if not trusted_networks or not any(peer in network for network in trusted_networks):
        raise _client_network_invalid()
    if forwarded_for is None or not forwarded_for.strip():
        raise _client_network_invalid()
    raw_chain = tuple(piece.strip() for piece in forwarded_for.split(","))
    if not raw_chain or any(not piece for piece in raw_chain):
        raise _client_network_invalid()
    try:
        chain = tuple(ipaddress.ip_address(piece) for piece in raw_chain) + (peer,)
    except ValueError as exc:
        raise _client_network_invalid() from exc
    for candidate in reversed(chain):
        if not any(candidate in network for network in trusted_networks):
            return _network_prefix(candidate)
    raise _client_network_invalid()


def _parse_ip(value: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    try:
        return ipaddress.ip_address(value or "")
    except ValueError as exc:
        raise _client_network_invalid() from exc


def _network_prefix(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str:
    prefix = 24 if address.version == 4 else 56
    return str(ipaddress.ip_network(f"{address}/{prefix}", strict=False))


def _client_network_invalid() -> ProblemException:
    return problem(
        status=400,
        code="CLIENT_NETWORK_INVALID",
        title="Invalid client network",
        detail="The request client network could not be verified.",
    )


def _retry_after(*, until: datetime, now: datetime) -> int:
    return min(max(ceil((until - now).total_seconds()), 1), _MAX_RETRY_AFTER_SECONDS)


def _rate_limited(*, code: str, until: datetime, now: datetime) -> ProblemException:
    return problem(
        status=429,
        code=code,
        title="Authentication temporarily limited",
        detail="Wait before attempting authentication again.",
        retryable=True,
        retry_after_seconds=_retry_after(until=until, now=now),
    )


def _utc_now(clock: Callable[[], datetime]) -> datetime:
    timestamp = clock()
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise ValueError("auth-abuse clock must return a timezone-aware timestamp")
    return timestamp.astimezone(timezone.utc)


def _key(secret: bytes, kind: str, value: str) -> str:
    return hmac.new(secret, f"{kind}\0{value}".encode(), hashlib.sha256).hexdigest()
