"""Runtime OpenAPI contract normalization helpers."""

from __future__ import annotations

import re
from typing import Any

from ..errors import ProblemDetails
from .app_problems import _PUBLIC_API_OPERATIONS, _ROBOT_INGEST_UPLOAD_PREFIX

_OPERATION_ID_OVERRIDES = {
    ("/health/live", "get"): "getLiveness",
    ("/health/ready", "get"): "getReadiness",
    (
        "/api/v1/projects/{project_id}/regions/{region_code}/upload-sessions/{session_id}/manifest",
        "get",
    ): "getUploadManifestDiscovery",
    (
        "/api/v1/projects/{project_id}/regions/{region_code}/upload-sessions/{session_id}/parts",
        "get",
    ): "listUploadParts",
    (
        "/api/v1/projects/{project_id}/regions/{region_code}/upload-sessions/{session_id}:commit-manifest",
        "post",
    ): "commitRolloutManifest",
    (
        "/api/v1/projects/{project_id}/regions/{region_code}/upload-sessions/{session_id}:renew",
        "post",
    ): "renewUploadPartAuthorizations",
    (
        "/api/v1/projects/{project_id}/datasets/{dataset_id}/lance-versions/{version}",
        "get",
    ): "getLanceCatalogVersionSnapshot",
    ("/api/v1/datasets/publication-preflight", "post"): "preflightDatasetPublication",
    ("/api/v1/datasets/publications", "post"): "publishDatasetVersion",
    (
        "/api/v1/datasets/{dataset_id}/versions/{dataset_version}",
        "get",
    ): "getPublishedDatasetVersion",
    (
        "/api/v1/datasets/{dataset_id}/versions/{dataset_version}/exports",
        "post",
    ): "exportPublishedDatasetVersion",
    (
        "/api/v1/datasets/{dataset_id}/versions/{dataset_version}/exports/{job_id}",
        "get",
    ): "getPublishedDatasetExportJob",
    (
        "/api/v1/datasets/{dataset_id}/versions/{dataset_version}/exports/{job_id}:cancel",
        "post",
    ): "cancelPublishedDatasetExportJob",
    (
        "/api/v1/datasets/{dataset_id}/versions/{dataset_version}/exports/{job_id}:retry",
        "post",
    ): "retryPublishedDatasetExportJob",
    (
        "/api/v1/datasets/{dataset_id}/versions/{dataset_version}/exports/{job_id}/download",
        "get",
    ): "authorizePublishedDatasetExportDownload",
    (
        "/api/v1/projects/{project_id}/quality-profiles",
        "post",
    ): "createQualityProfileVersion",
    (
        "/api/v1/projects/{project_id}/quality-profiles/{profile_id}/versions/{profile_version}",
        "get",
    ): "getQualityProfileVersion",
}


def _promote_inline_openapi_definitions(
    value: object,
    schemas: dict[str, Any],
) -> None:
    """Promote Pydantic inline $defs so every runtime-local $ref is resolvable."""

    if isinstance(value, list):
        for item in value:
            _promote_inline_openapi_definitions(item, schemas)
        return
    if not isinstance(value, dict):
        return

    definitions = value.pop("$defs", {})
    if isinstance(definitions, dict):
        for name, definition in definitions.items():
            if not isinstance(name, str) or not isinstance(definition, dict):
                continue
            _promote_inline_openapi_definitions(definition, schemas)
            schemas.setdefault(name, definition)

    reference = value.get("$ref")
    if isinstance(reference, str) and reference.startswith("#/$defs/"):
        value["$ref"] = f"#/components/schemas/{reference.removeprefix('#/$defs/')}"
    for child in tuple(value.values()):
        _promote_inline_openapi_definitions(child, schemas)


def _normalize_runtime_openapi(document: dict[str, Any]) -> dict[str, Any]:
    components = document.setdefault("components", {})
    schemas = components.setdefault("schemas", {})
    if not isinstance(schemas, dict):
        raise RuntimeError("runtime OpenAPI components.schemas must be an object")

    problem_schema = ProblemDetails.model_json_schema(ref_template="#/components/schemas/{model}")
    _promote_inline_openapi_definitions(problem_schema, schemas)
    schemas.setdefault("ProblemDetails", problem_schema)
    _promote_inline_openapi_definitions(document, schemas)
    _promote_titled_operation_schemas(document, schemas)
    _normalize_operation_contracts(document)
    return document


def _promote_titled_operation_schemas(
    document: dict[str, Any],
    schemas: dict[str, Any],
) -> None:
    """Give Pydantic's titled inline bodies stable component references."""

    paths = document.get("paths", {})
    if not isinstance(paths, dict):
        return
    for path_item in paths.values():
        if not isinstance(path_item, dict):
            continue
        for method, operation in path_item.items():
            if method.lower() not in {
                "get",
                "put",
                "post",
                "delete",
                "options",
                "head",
                "patch",
                "trace",
            } or not isinstance(operation, dict):
                continue
            request_body = operation.get("requestBody", {})
            if isinstance(request_body, dict):
                _promote_media_schema(request_body.get("content"), schemas)
            responses = operation.get("responses", {})
            if isinstance(responses, dict):
                for response in responses.values():
                    if isinstance(response, dict):
                        _promote_media_schema(response.get("content"), schemas)


def _promote_media_schema(content: object, schemas: dict[str, Any]) -> None:
    if not isinstance(content, dict):
        return
    for media in content.values():
        if not isinstance(media, dict):
            continue
        schema = media.get("schema")
        if not isinstance(schema, dict) or "$ref" in schema:
            continue
        title = schema.get("title")
        if (
            not isinstance(title, str)
            or re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,127}", title) is None
        ):
            continue
        definition = dict(schema)
        schemas.setdefault(title, definition)
        media["schema"] = {"$ref": f"#/components/schemas/{title}"}


def _normalize_operation_contracts(document: dict[str, Any]) -> None:
    """Stabilize public security and operation IDs across composed routers."""

    components = document.setdefault("components", {})
    if not isinstance(components, dict):
        raise RuntimeError("runtime OpenAPI components must be an object")
    security_schemes = components.setdefault("securitySchemes", {})
    if not isinstance(security_schemes, dict):
        raise RuntimeError("runtime OpenAPI securitySchemes must be an object")
    security_schemes.setdefault(
        "bearerAuth",
        {"type": "http", "scheme": "bearer", "bearerFormat": "JWT or opaque platform session"},
    )
    security_schemes.setdefault(
        "robotBearerAuth",
        {"type": "http", "scheme": "bearer", "bearerFormat": "one-time issued robot token"},
    )

    paths = document.get("paths", {})
    if not isinstance(paths, dict):
        raise RuntimeError("runtime OpenAPI paths must be an object")
    for path, path_item in paths.items():
        if not isinstance(path, str) or not isinstance(path_item, dict):
            continue
        for method, operation in path_item.items():
            normalized_method = method.lower()
            if normalized_method not in {
                "get",
                "put",
                "post",
                "delete",
                "options",
                "head",
                "patch",
                "trace",
            } or not isinstance(operation, dict):
                continue
            operation_key = (path, normalized_method)
            _normalize_error_response_contracts(operation)
            if path.startswith("/api/v1/"):
                if path == "/api/v1/robot-ingest/connections:redeem":
                    operation["security"] = []
                elif path.startswith(_ROBOT_INGEST_UPLOAD_PREFIX):
                    operation["security"] = [{"robotBearerAuth": []}]
                else:
                    operation["security"] = (
                        [] if operation_key in _PUBLIC_API_OPERATIONS else [{"bearerAuth": []}]
                    )
            override = _OPERATION_ID_OVERRIDES.get(operation_key)
            if override is not None:
                operation["operationId"] = override
                continue
            operation_id = operation.get("operationId")
            if not isinstance(operation_id, str):
                continue
            suffix = re.sub(r"\W", "_", path.lstrip("/")) + f"_{normalized_method}"
            if not operation_id.endswith(f"_{suffix}"):
                continue
            endpoint_name = operation_id[: -(len(suffix) + 1)]
            words = endpoint_name.split("_")
            operation["operationId"] = words[0] + "".join(
                word[:1].upper() + word[1:] for word in words[1:]
            )


def _normalize_error_response_contracts(operation: dict[str, Any]) -> None:
    responses = operation.get("responses", {})
    if not isinstance(responses, dict):
        return
    for raw_status, response in responses.items():
        try:
            status = int(str(raw_status))
        except ValueError:
            continue
        if status < 400 or not isinstance(response, dict):
            continue
        content = response.get("content", {})
        if not isinstance(content, dict):
            continue
        schema: object | None = None
        for media in content.values():
            if isinstance(media, dict) and isinstance(media.get("schema"), dict):
                schema = media["schema"]
                break
        if not isinstance(schema, dict):
            continue
        reference = schema.get("$ref")
        if reference not in {
            "#/components/schemas/HTTPValidationError",
            "#/components/schemas/ProblemDetails",
        }:
            continue
        response["content"] = {
            "application/problem+json": {"schema": {"$ref": "#/components/schemas/ProblemDetails"}}
        }

