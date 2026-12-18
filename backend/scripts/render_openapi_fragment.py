"""Unified OpenAPI fragment renderer for platform domain contracts."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from typing import Any

import yaml

from hc_data_platform.core.openapi import aggregate_fragments, render, runtime_document

_AUDIT_OPERATIONS = frozenset(
    {
        "getAuditBootstrap",
        "verifyAuditIntegrity",
        "getAuditFacets",
        "listAuditEvents",
        "getAuditEvent",
        "getAuditRetentionPolicy",
        "updateAuditRetentionPolicy",
        "listAuditLegalHolds",
        "createAuditLegalHold",
        "releaseAuditLegalHold",
        "createAuditExport",
        "getAuditExport",
        "cancelAuditExport",
        "retryAuditExport",
        "authorizeAuditExportDownload",
    }
)

_DATA_SOURCE_SCHEMAS = (
    "BasicCredentialInput",
    "ConnectionTestJobEnvelope",
    "CreateDataSourceCommand",
    "CredentialSummary",
    "DataSourceBlockedReason",
    "DataSourceComponentError",
    "DataSourceConnectionTestJob",
    "DataSourceDetail",
    "DataSourceEdgeAgentBinding",
    "DataSourceEdgeAgentConfiguration",
    "DataSourceEnvelope",
    "DataSourceFacet",
    "DataSourceFacets",
    "DataSourceJobError",
    "DataSourceJobProgress",
    "DataSourceMetrics",
    "DataSourceObservedVersions",
    "DataSourceOssImportBinding",
    "DataSourceOssImportConfiguration",
    "DataSourcePage",
    "DataSourceResourceReference",
    "DataSourceRobotBinding",
    "DataSourceRobotConfiguration",
    "DataSourceRobotFacet",
    "DataSourceSafeError",
    "DataSourceScope",
    "DataSourceSummary",
    "DataSourceUnknownBinding",
    "DataSourceUnknownConfiguration",
    "DeviceCertificateCredentialInput",
    "HeartbeatSummary",
    "LastUploadSummary",
    "RotateCredentialCommand",
    "SourceStateCommand",
    "TestConnectionCommand",
    "TokenCredentialInput",
    "UpdateDataSourceCommand",
    "UploadPolicySummary",
    "WritableEdgeAgentBinding",
    "WritableEdgeAgentConfiguration",
    "WritableOssImportBinding",
    "WritableOssImportConfiguration",
    "WritableRobotBinding",
    "WritableRobotConfiguration",
)

_EPISODE_STORE_SCHEMAS = (
    "DataVersionRef",
    "LegacyEpisodeRef",
    "EpisodeIdentity",
    "PackageStepWindow",
    "DepthPixelValue",
    "EpisodeAction",
    "EpisodeFile",
    "EpisodeFilePage",
    "EpisodeFileGrant",
    "UploadDayRecord",
    "CollectionRecord",
    "UploadExportFilter",
    "ExportUploadBatch",
    "UploadCandidatePage",
    "TraceOrigin",
    "TraceMember",
    "TracePage",
    "UploadCandidate",
    "RawOssExport",
    "BundleOssExport",
    "JobOssExport",
    "DownloadEpisodeBundle",
    "PrepareEpisodePart",
    "PrepareEpisodeParts",
    "PreparedEpisodePart",
    "RequestEpisodeDelivery",
    "EpisodeDeliveryMember",
    "EpisodeDeliveryPlan",
    "EpisodeDeliveryJob",
    "EpisodeDeliveryGeneration",
    "EpisodeDeliveryDownload",
    "CollectionAnnotationSelection",
    "CollectionEpisodeSelection",
    "RequestAnnotationOptions",
    "ExportTagOption",
    "ExportAnnotationTask",
    "EpisodeAnnotationOptions",
    "RequestCollectionDelivery",
    "CollectionDeliveryMember",
    "CollectionDeliveryPlan",
    "EpisodeDeliveryCandidates",
    "EpisodeRevisionIdentity",
    "EpisodeAnnotationMigration",
    "EpisodeAnnotationState",
    "EpisodeCameraDetail",
    "EpisodeDetail",
    "EpisodePreviewGrant",
    "RequestTagEpisode",
    "TagDerivationGeneration",
    "TagDerivationSelection",
    "TagDerivationView",
    "JsonValue",
    "PublishCollectionRelease",
    "CollectionReleaseExclusion",
    "CollectionReleasePreflight",
    "CollectionRelease",
    "DataReviewTagReference",
    "DataReviewLocation",
    "SubmitEpisodeDataReview",
    "EpisodeDataReview",
    "EpisodeDataReviewPage",
    "EpisodeDataReviewAction",
    "RuleExecution",
    "QcRuleEvidence",
    "EpisodeQualityView",
)

_LOGICAL_DATA_SCHEMAS = (
    "SnapshotSelection",
    "LogicalStream",
    "LogicalSnapshot",
    "LogicalSnapshotView",
    "AnnotationLogicalSnapshot",
    "FrozenRobotScene",
    "LogicalRobotScene",
    "LogicalRobotAssetGrant",
    "LogicalRobotPreviewGrant",
    "LogicalSample",
    "LogicalSampleBatch",
    "LogicalMediaGrant",
)

_ROBOT_CONNECTIONS_SCHEMAS = (
    "ConnectionTicket",
    "LocalRobot",
    "RedeemConnection",
    "RedeemedConnection",
    "RobotConnectionInfo",
    "RobotTaskPage",
    "SelectableTask",
    "TaskOwnership",
    "TaskProject",
    "TaskSelection",
)

_ROBOTICS_SCHEMAS = (
    "Connectivity",
    "EffectiveModelBinding",
    "BindOrganizationRobotModelRequest",
    "CreateRobotRequest",
    "OrganizationRobotBootstrapEnvelope",
    "OrganizationRobotModelBinding",
    "OrganizationRobotModelBindingPage",
    "OrganizationRobotPage",
    "OrganizationRobotScope",
    "RobotBootstrap",
    "RobotRecord",
)


def _schema_references(value: object) -> set[str]:
    references: set[str] = set()
    if isinstance(value, dict):
        reference = value.get("$ref")
        if isinstance(reference, str) and reference.startswith("#/components/schemas/"):
            references.add(reference.removeprefix("#/components/schemas/"))
        for child in value.values():
            references.update(_schema_references(child))
    elif isinstance(value, list):
        for child in value:
            references.update(_schema_references(child))
    return references


def _sorted_schema_closure(
    runtime: dict[str, Any],
    paths: dict[str, Any],
    shared_schemas: frozenset[str],
) -> dict[str, Any]:
    schemas = runtime["components"]["schemas"]
    pending = list(_schema_references(paths))
    selected: set[str] = set()
    while pending:
        name = pending.pop()
        if name in selected or name in shared_schemas or name not in schemas:
            continue
        selected.add(name)
        pending.extend(_schema_references(schemas[name]) - selected)
    return {name: schemas[name] for name in sorted(selected)}


def _aggregate_other_fragments(target: Path) -> dict[str, Any]:
    with TemporaryDirectory() as directory:
        for fragment in target.parent.glob("*.yaml"):
            if fragment.resolve() != target.resolve():
                copyfile(fragment, Path(directory) / fragment.name)
        return aggregate_fragments(Path(directory))


def _unowned_schema_closure(
    runtime: dict[str, Any],
    paths: dict[str, Any],
    owned_elsewhere: dict[str, Any],
    extra_seed_schemas: tuple[str, ...] = (),
) -> dict[str, Any]:
    schemas: dict[str, Any] = {}
    pending: list[Any] = [paths] + [
        {"$ref": f"#/components/schemas/{name}"} for name in extra_seed_schemas
    ]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            reference = value.get("$ref", "")
            if isinstance(reference, str) and reference.startswith("#/components/schemas/"):
                name = reference.rsplit("/", 1)[-1]
                if name not in schemas and name not in owned_elsewhere:
                    schemas[name] = runtime["components"]["schemas"][name]
                    pending.append(schemas[name])
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    return schemas


def _has_tag(item: Any, tag: str) -> bool:
    return isinstance(item, dict) and any(
        isinstance(op, dict) and tag in op.get("tags", []) for op in item.values()
    )


def _annotation_document(*, target: Path, runtime: dict[str, Any]) -> dict[str, Any]:
    del runtime
    from fastapi import FastAPI

    from hc_data_platform.annotation.router import router

    app = FastAPI(title="Annotation API Fragment", version="2.0.0")
    app.include_router(router)
    generated = app.openapi()
    generated["security"] = [{"bearerAuth": []}]
    generated.setdefault("components", {}).setdefault("securitySchemes", {})["bearerAuth"] = {
        "type": "http",
        "scheme": "bearer",
        "bearerFormat": "JWT",
    }
    externally_owned: set[str] = set()
    for fragment_path in target.parent.glob("*.yaml"):
        if fragment_path.resolve() == target.resolve():
            continue
        fragment = yaml.safe_load(fragment_path.read_text(encoding="utf-8")) or {}
        for path in fragment.get("paths", {}):
            generated["paths"].pop(path, None)
        externally_owned.update((fragment.get("components", {}).get("schemas", {}) or {}).keys())
    schemas = generated.get("components", {}).get("schemas", {})
    for name in externally_owned:
        schemas.pop(name, None)
    return generated


def _audit_projection_paths(runtime: dict[str, Any], _existing: dict[str, Any]) -> dict[str, Any]:
    prefix = "/api/v1/projects/{project_id}/audit"
    paths: dict[str, Any] = {}
    for path, item in runtime["paths"].items():
        if path != prefix and not path.startswith(f"{prefix}/"):
            continue
        selected = {
            key: value
            for key, value in item.items()
            if not isinstance(value, dict) or value.get("operationId") in _AUDIT_OPERATIONS
        }
        if any(
            isinstance(value, dict) and value.get("operationId") in _AUDIT_OPERATIONS
            for value in selected.values()
        ):
            paths[path] = selected
    return paths


def _dataset_registry_paths(runtime: dict[str, Any], _existing: dict[str, Any]) -> dict[str, Any]:
    prefix = "/api/v1/projects/{project_id}/datasets"
    return {
        path: item
        for path, item in runtime["paths"].items()
        if (path == prefix or path.startswith(f"{prefix}:") or path.startswith(f"{prefix}/"))
        and _has_tag(item, "datasets")
    }


def _platform_ops_paths(runtime: dict[str, Any], _existing: dict[str, Any]) -> dict[str, Any]:
    prefix = "/api/v1/platform"
    delegated_paths = frozenset({"/api/v1/platform/version"})
    delegated_prefixes = ("/api/v1/platform/accounts", "/api/v1/platform/releases")
    return {
        path: item
        for path, item in runtime["paths"].items()
        if (path == prefix or path.startswith(f"{prefix}/"))
        and path not in delegated_paths
        and not any(path.startswith(p) for p in delegated_prefixes)
    }


@dataclass(frozen=True)
class FragmentSpec:
    title: str
    version: str
    default_output: Path
    path_filter: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None
    explicit_schemas: tuple[str, ...] | None = None
    shared_schemas: frozenset[str] | None = None
    exclude_other_fragments: bool = False
    extra_seed_schemas: tuple[str, ...] = ()
    preserve_security_schemes: bool = False
    custom_builder: Callable[..., dict[str, Any]] | None = None

    def build_document(self, *, target: Path, runtime: dict[str, Any]) -> dict[str, Any]:
        if self.custom_builder is not None:
            return self.custom_builder(target=target, runtime=runtime)
        existing: dict[str, Any] = {}
        if self.exclude_other_fragments:
            existing = _aggregate_other_fragments(target)
        assert self.path_filter is not None
        paths = self.path_filter(runtime, existing)
        if self.explicit_schemas is not None:
            all_schemas = runtime["components"]["schemas"]
            schemas = {name: all_schemas[name] for name in self.explicit_schemas}
        elif self.shared_schemas is not None:
            schemas = _sorted_schema_closure(runtime, paths, self.shared_schemas)
        else:
            owned_elsewhere = existing.get("components", {}).get("schemas", {})
            schemas = _unowned_schema_closure(
                runtime, paths, owned_elsewhere, extra_seed_schemas=self.extra_seed_schemas
            )
        components: dict[str, Any] = {"schemas": schemas}
        if self.preserve_security_schemes and target.exists():
            original = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
            components["securitySchemes"] = original.get("components", {}).get(
                "securitySchemes", {}
            )
        return {
            "openapi": "3.1.0",
            "info": {"title": self.title, "version": self.version},
            "paths": paths,
            "components": components,
        }


FRAGMENTS: dict[str, FragmentSpec] = {
    "annotation": FragmentSpec(
        title="Annotation API Fragment",
        version="2.0.0",
        default_output=Path("openapi/annotation.yaml"),
        custom_builder=_annotation_document,
    ),
    "audit_projection": FragmentSpec(
        title="HC P19 audit governance contract",
        version="2026-08-21",
        default_output=Path("openapi/audit_projection.yaml"),
        path_filter=_audit_projection_paths,
        shared_schemas=frozenset({"ProblemDetails", "HTTPValidationError", "ValidationError"}),
    ),
    "capture_schemes": FragmentSpec(
        title="Shared capture schemes",
        version="2026-10-21",
        default_output=Path("openapi/capture_schemes.yaml"),
        path_filter=lambda rt, _ex: {
            p: item for p, item in rt["paths"].items() if _has_tag(item, "capture-schemes")
        },
        exclude_other_fragments=True,
        extra_seed_schemas=("CaptureReference", "PrepareRecording", "CaptureRecordingSnapshot"),
    ),
    "data_sources": FragmentSpec(
        title="HC P02 data-source contract",
        version="2026-08-19",
        default_output=Path("openapi/data_sources.yaml"),
        path_filter=lambda rt, _ex: {
            p: item
            for p, item in rt["paths"].items()
            if p == "/api/v1/projects/{project_id}/regions/{region_code}/data-sources"
            or p.startswith("/api/v1/projects/{project_id}/regions/{region_code}/data-sources/")
        },
        explicit_schemas=_DATA_SOURCE_SCHEMAS,
    ),
    "dataset_registry": FragmentSpec(
        title="HC P05 dataset-page contract",
        version="2026-08-19",
        default_output=Path("openapi/dataset_registry.yaml"),
        path_filter=_dataset_registry_paths,
        shared_schemas=frozenset(
            {
                "ProblemDetails",
                "HTTPValidationError",
                "ValidationError",
                "DataVersionRef",
                "EpisodeIdentity",
            }
        ),
    ),
    "episode_store": FragmentSpec(
        title="HC Episode package contract",
        version="2026-09-29",
        default_output=Path("openapi/episode_store.yaml"),
        path_filter=lambda rt, _ex: {
            p: item for p, item in rt["paths"].items() if _has_tag(item, "episode_data")
        },
        explicit_schemas=_EPISODE_STORE_SCHEMAS,
    ),
    "lerobot_imports": FragmentSpec(
        title="Native uploads",
        version="2026-10-21",
        default_output=Path("openapi/lerobot_imports.yaml"),
        path_filter=lambda rt, ex: {
            p: item
            for p, item in rt["paths"].items()
            if p not in ex["paths"] and _has_tag(item, "lerobot-imports")
        },
        exclude_other_fragments=True,
    ),
    "logical_data": FragmentSpec(
        title="HC logical frozen data contract",
        version="2026-10-08",
        default_output=Path("openapi/logical_data.yaml"),
        path_filter=lambda rt, _ex: {
            p: item for p, item in rt["paths"].items() if _has_tag(item, "logical_data")
        },
        explicit_schemas=_LOGICAL_DATA_SCHEMAS,
    ),
    "manual_cleaning": FragmentSpec(
        title="HC P09 ManualIssue contract",
        version="2026-08-19",
        default_output=Path("openapi/manual_cleaning.yaml"),
        path_filter=lambda rt, _ex: {
            p: item
            for p, item in rt["paths"].items()
            if p == "/api/v1/projects/{project_id}/regions/{region_code}/manual-issues"
            or p.startswith("/api/v1/projects/{project_id}/regions/{region_code}/manual-issues/")
            or p.startswith("/api/v1/projects/{project_id}/regions/{region_code}/manual-issues:")
        },
        shared_schemas=frozenset({"ProblemDetails", "HTTPValidationError", "ValidationError"}),
    ),
    "platform_ops": FragmentSpec(
        title="HC platform operations contract",
        version="2026-08-29",
        default_output=Path("openapi/platform_ops.yaml"),
        path_filter=_platform_ops_paths,
        shared_schemas=frozenset(
            {
                "ProblemDetails",
                "HTTPValidationError",
                "PlatformReleaseIdentityV1",
                "ValidationError",
            }
        ),
    ),
    "registry": FragmentSpec(
        title="HC registry contract",
        version="2026-08-19",
        default_output=Path("openapi/registry.yaml"),
        path_filter=lambda rt, _ex: {
            p: item
            for p, item in rt["paths"].items()
            if p.startswith("/api/v1/organizations/{organization_id}/robot-model")
        },
        shared_schemas=frozenset(
            {"ProblemDetails", "HTTPValidationError", "ValidationError", "PageInfo"}
        ),
    ),
    "robot_connections": FragmentSpec(
        title="Robot connections and task selection",
        version="2026-10-19",
        default_output=Path("openapi/robot_connections.yaml"),
        path_filter=lambda rt, _ex: {
            p: item for p, item in rt["paths"].items() if _has_tag(item, "robot-connections")
        },
        explicit_schemas=_ROBOT_CONNECTIONS_SCHEMAS,
    ),
    "robot_ingest": FragmentSpec(
        title="Robot upload contracts",
        version="2026-10-21",
        default_output=Path("openapi/robot_ingest.yaml"),
        path_filter=lambda rt, ex: {
            p: item
            for p, item in rt["paths"].items()
            if p not in ex["paths"] and _has_tag(item, "robot-ingest")
        },
        exclude_other_fragments=True,
        preserve_security_schemes=True,
    ),
    "robot_processing": FragmentSpec(
        title="Robot processing configurations",
        version="2026-10-20",
        default_output=Path("openapi/robot_processing.yaml"),
        path_filter=lambda rt, _ex: {
            p: item
            for p, item in rt["paths"].items()
            if "processing-config" in p
            or "robot-processing-templates" in p
            or "data-requirements" in p
            or p.endswith(("/mcap-versions", "/mcap-channels"))
        },
        exclude_other_fragments=True,
    ),
    "robotics": FragmentSpec(
        title="HC robotics contract",
        version="2026-08-19",
        default_output=Path("openapi/robotics.yaml"),
        path_filter=lambda rt, _ex: {
            p: item
            for p, item in rt["paths"].items()
            if p.startswith("/api/v1/organizations/{organization_id}/robots")
        },
        explicit_schemas=_ROBOTICS_SCHEMAS,
    ),
}


def render_fragment(
    name: str, *, output: Path | None = None, runtime: dict[str, Any] | None = None
) -> tuple[Path, str]:
    spec = FRAGMENTS[name]
    target = output or spec.default_output
    rt = runtime if runtime is not None else runtime_document()
    return target, render(spec.build_document(target=target, runtime=rt))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fragment", choices=sorted(FRAGMENTS))
    parser.add_argument("--output", type=Path)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--list", action="store_true")
    args = parser.parse_args()

    if args.list:
        for name in sorted(FRAGMENTS):
            print(name)
        return 0
    if not args.fragment:
        parser.error("--fragment is required unless --list is passed")

    target, content = render_fragment(args.fragment, output=args.output)
    if args.check:
        if not target.exists() or target.read_text(encoding="utf-8") != content:
            raise SystemExit(f"{args.fragment} OpenAPI fragment is stale; regenerate it.")
        return 0
    target.write_text(content, encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
