"""Pure filter validation and display-name formatting helpers for AuditProjectionService."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from hc_data_platform.core.errors import problem
from hc_data_platform.security.auth import AuthContext

from ..models import (
    AuditLegalHold,
    AuditRetentionPolicy,
    AuditScope,
)
from .repository_contracts import (
    AuditEventRecord,
    AuditQueryFilters,
)
from .sql_helpers import _short_id

Clock = Callable[[], datetime]
RetentionPolicyProvider = Callable[[AuditScope], AuditRetentionPolicy | None]
LegalHoldProvider = Callable[[AuditScope], tuple[AuditLegalHold, ...]]
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,255}$")
_EVENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,159}$")
_RESOURCE_TYPE = re.compile(r"^[A-Z][A-Z0-9_]{0,127}$")
_MAX_WINDOW = timedelta(days=31)
_CURSOR_TTL = timedelta(minutes=15)
_POLICY_VERSION = "audit-read-redaction-v1"
_CATALOG_VERSION = "core-audit-catalog-v1"
_INTEGRITY_VERSION = "core-audit-integrity-chain-v1"
_DASHBOARD_ENDPOINT_LABELS: dict[str, str] = {
    "analytics": "工作台 · 时段统计",
    "coverage": "工作台 · 信号轨道",
    "signal-tracks": "工作台 · 信号轨道",
    "activity": "工作台 · 动态",
    "pending-items": "工作台 · 待办",
    "task-status": "工作台 · 任务状态",
}
_SIMPLE_RESOURCE_LABELS: dict[str, str] = {
    "annotation_submission": "标注提交",
    "annotation_review": "标注审核",
    "annotation_delivery": "标注交付",
    "episode_delivery": "数据导出包",
    "annotation_task": "标注任务",
    "continuous_recording": "连续录制",
    "continuous_recording_episode": "成片数据",
    "episode_data_version": "成片数据",
    "manual_issue": "问题数据",
    "account": "账户",
}


@dataclass(frozen=True, slots=True)
class AuditQuery:
    filters: AuditQueryFilters
    scope: AuditScope


def _has_scope_capability(
    auth: AuthContext,
    capability: str,
    *,
    organization_id: str,
    project_id: str,
) -> bool:
    return auth.has_capability(
        capability,
        project_id,
        organization_id,
    )


def _normalize_filters(value: AuditQueryFilters) -> AuditQueryFilters:
    if value.occurred_from.tzinfo is None or value.occurred_to.tzinfo is None:
        raise problem(
            status=422,
            code="AUDIT_TIMEZONE_REQUIRED",
            title="Timezone-aware audit range required",
            detail="Audit times must include a UTC offset.",
        )
    occurred_from = value.occurred_from.astimezone(timezone.utc)
    occurred_to = value.occurred_to.astimezone(timezone.utc)
    if occurred_from >= occurred_to:
        raise problem(
            status=422,
            code="AUDIT_TIME_RANGE_INVALID",
            title="Invalid audit time range",
            detail="The start time must be earlier than the end time.",
        )
    if occurred_to - occurred_from > _MAX_WINDOW:
        raise problem(
            status=422,
            code="AUDIT_TIME_RANGE_TOO_LARGE",
            title="Audit time range too large",
            detail="Audit queries may cover at most 31 days.",
        )
    return AuditQueryFilters(
        occurred_from=occurred_from,
        occurred_to=occurred_to,
        actor_ids=_normalized_ids(value.actor_ids),
        event_names=_normalized_events(value.event_names),
        resource_types=_normalized_resource_types(value.resource_types),
        resource_id=_normalized_optional_id(value.resource_id),
        outcomes=_normalized_enum(
            value.outcomes, {"SUCCEEDED", "DENIED", "FAILED", "PARTIAL"}, "AUDIT_OUTCOME_INVALID"
        ),
        risk_levels=_normalized_enum(
            value.risk_levels, {"LOW", "MEDIUM", "HIGH", "CRITICAL"}, "AUDIT_RISK_LEVEL_INVALID"
        ),
        request_id=_normalized_optional_id(value.request_id),
    )


def _normalized_ids(values: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(sorted({_validated_id(value) for value in values}))


def _normalized_events(values: tuple[str, ...]) -> tuple[str, ...]:
    normalized = tuple(sorted({value for value in values}))
    if any(not _EVENT.fullmatch(value) for value in normalized):
        raise problem(
            status=422,
            code="AUDIT_EVENT_NAME_INVALID",
            title="Invalid audit event filter",
            detail="Audit event names must be known-safe identifiers.",
        )
    return normalized


def _normalized_resource_types(values: tuple[str, ...]) -> tuple[str, ...]:
    normalized = tuple(sorted({value.upper() for value in values}))
    if any(not _RESOURCE_TYPE.fullmatch(value) for value in normalized):
        raise problem(
            status=422,
            code="AUDIT_RESOURCE_TYPE_INVALID",
            title="Invalid audit resource filter",
            detail="Audit resource types must be uppercase safe identifiers.",
        )
    return normalized


def _normalized_optional_id(value: str | None) -> str | None:
    return None if value is None else _validated_id(value)


def _validated_id(value: str) -> str:
    if not _ID.fullmatch(value):
        raise problem(
            status=422,
            code="AUDIT_IDENTIFIER_INVALID",
            title="Invalid audit filter",
            detail="Audit identifiers must be opaque safe identifiers.",
        )
    return value


def _normalized_enum(values: tuple[str, ...], allowed: set[str], code: str) -> tuple[str, ...]:
    normalized = tuple(sorted(set(values)))
    if any(value not in allowed for value in normalized):
        raise problem(
            status=422,
            code=code,
            title="Invalid audit filter",
            detail="The audit filter includes an unsupported value.",
        )
    return normalized


def _resource_type(value: str) -> str:
    candidate = re.sub(r"[^A-Za-z0-9]+", "_", value).strip("_").upper()
    if not candidate or not _RESOURCE_TYPE.fullmatch(candidate):
        return "AUDIT_RESOURCE"
    return candidate


def _safe_identifier(value: str, *, fallback: str) -> str:
    return value if _ID.fullmatch(value) else fallback


def _event_name(value: str) -> str:
    if not _EVENT.fullmatch(value):
        raise ValueError("audit event name does not match the current contract")
    return value


def _binding(query: AuditQuery, auth: AuthContext) -> str:
    document = {
        "subject_id": auth.subject_id,
        "capability_revision": auth.capability_revision,
        "scope": query.scope.model_dump(mode="json"),
        "filters": {
            "occurred_from": _instant(query.filters.occurred_from),
            "occurred_to": _instant(query.filters.occurred_to),
            "actor_ids": query.filters.actor_ids,
            "event_names": query.filters.event_names,
            "resource_types": query.filters.resource_types,
            "resource_id": query.filters.resource_id,
            "outcomes": query.filters.outcomes,
            "risk_levels": query.filters.risk_levels,
            "request_id": query.filters.request_id,
        },
    }
    return hashlib.sha256(
        json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _instant(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_instant(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError
    return parsed.astimezone(timezone.utc)


def _clamp_display_name(value: str, *, fallback: str) -> str:
    cleaned = " ".join(value.split()).strip()
    if not cleaned:
        return fallback
    return cleaned[:256]


def _format_actor_display_name(
    record: AuditEventRecord,
    *,
    actor_visible: bool,
    actor_names: Mapping[str, str],
) -> str:
    if not actor_visible:
        return "已脱敏主体"
    if record.actor_id.startswith("system"):
        return "系统自动任务"
    resolved = actor_names.get(record.actor_id)
    if resolved:
        return _clamp_display_name(resolved, fallback="已授权主体")
    if record.actor_id.startswith("robot"):
        return _clamp_display_name(f"机器人 · {_short_id(record.actor_id)}", fallback="已授权主体")
    return _clamp_display_name(record.actor_id, fallback="已授权主体")


def _format_resource_display_name(
    record: AuditEventRecord,
    *,
    resource_names: Mapping[tuple[str, str], str],
) -> str:
    rtype = record.resource_type.strip().lower()
    rid = record.resource_id
    hints = dict(record.detail_hints)

    if rtype == "dashboard":
        endpoint = hints.get("endpoint") or rid
        if endpoint in _DASHBOARD_ENDPOINT_LABELS:
            return _DASHBOARD_ENDPOINT_LABELS[endpoint]
        return _clamp_display_name(f"工作台 · {endpoint}", fallback="工作台")

    resolved = resource_names.get((rtype, rid))
    if resolved:
        return _clamp_display_name(resolved, fallback=f"{_resource_type(rtype)} · {_short_id(rid)}")

    short_rid = _short_id(rid)
    if rtype in {"dataset", "datasets"}:
        name = hints.get("dataset_name") or hints.get("name") or hints.get("display_name")
        label = f"数据集 · {name}" if name else f"数据集 · {short_rid}"
    elif rtype == "dataset_version":
        dname = hints.get("dataset_name") or hints.get("name")
        dver = hints.get("display_version") or short_rid
        label = f"数据集版本 · {dname} ({dver})" if dname else f"数据集版本 · {dver}"
    elif rtype == "collection_task":
        tname = hints.get("task_name") or hints.get("name")
        tcode = hints.get("task_code")
        if tname and tcode:
            label = f"采集任务 · {tname} ({tcode})"
        else:
            label = f"采集任务 · {tname or tcode or short_rid}"
    elif rtype == "annotation_revision":
        rev = hints.get("revision")
        label = f"标注修订 · v{rev} ({short_rid})" if rev else f"标注修订 · {short_rid}"
    elif rtype == "annotation_revision_file":
        fname = hints.get("file_name") or hints.get("filename") or hints.get("source_path")
        label = f"标注文件 · {fname}" if fname else f"标注文件 · {short_rid}"
    elif rtype in {"raw_source", "upload_batch"}:
        bnum = hints.get("batch_number")
        fname = hints.get("file_name") or hints.get("filename") or hints.get("source_path")
        if bnum:
            label = f"原始上传 · 批次 #{bnum}"
        elif fname:
            label = f"原始上传 · {fname}"
        else:
            label = f"原始上传 · {short_rid}"
    elif rtype in {"robot", "robot_asset"}:
        rname = hints.get("display_name") or hints.get("name") or hints.get("robot_id") or short_rid
        label = f"机器人 · {rname}"
    elif rtype in {"project", "organization_project"}:
        pname = hints.get("display_name") or hints.get("name") or short_rid
        label = f"项目 · {pname}"
    elif rtype in _SIMPLE_RESOURCE_LABELS:
        prefix = _SIMPLE_RESOURCE_LABELS[rtype]
        hint_suffix = (
            hints.get("issue_type")
            or hints.get("robot_id")
            or hints.get("dataset_name")
            or hints.get("display_name")
        )
        label = (
            f"{prefix} · {hint_suffix} ({short_rid})"
            if hint_suffix
            else f"{prefix} · {short_rid}"
        )
    else:
        label = f"{_resource_type(record.resource_type)} · {short_rid}"

    return _clamp_display_name(label, fallback="已审计资源")
