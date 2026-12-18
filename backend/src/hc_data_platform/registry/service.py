"""Application service for P14 robot-model registry reads, uploads, and publication."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from hc_data_platform.core.errors import problem
from hc_data_platform.core.pagination import CursorCodec, PageInfo
from hc_data_platform.object_storage.ports import ObjectStoragePort
from hc_data_platform.security.auth import AuthContext
from hc_data_platform.security.idempotency import idempotency_conflict, request_fingerprint
from hc_data_platform.security.scope import ScopeGuard

from .models import (
    CreateRobotModelDraftRequest,
    CreateRobotModelRequest,
    RegistryScope,
    RobotModelPage,
    RobotModelVersionEnvelope,
)
from .repository import (
    RegistryAuditEvent,
    RegistryRepository,
    RobotModelImportCleanup,
)
from .snapshot_queries import PublishedModelAssetReader

_ASSET_PART_SIZE_BYTES = 16 * 1024**2
_ASSET_INITIAL_PART_LIMIT = 32
_ASSET_AUTHORIZATION_TTL = timedelta(minutes=15)
_PUBLISH_PREFLIGHT_TTL = timedelta(minutes=10)
_MAX_URDF_BYTES = 32 * 1024 * 1024
_IN_MEMORY_PREFLIGHT_SECRET = "registry-in-memory-preflight-secret"
_DATABASE_DOWNLOAD_TOKEN_KIND = "robot-model-asset-database-download/v1"
from .internal.asset_service import _RegistryAssetServiceMixin
from .internal.publish_service import _RegistryPublishServiceMixin


class RobotModelPreviews:
    def __init__(self, root: str | None):
        self.root = Path(root) if root else None

    def describe(self, source_sha256: str, format: str = "stl"):
        if self.root is None or not re.fullmatch(r"[0-9a-f]{64}", source_sha256):
            return None
        try:
            name = "manifest-glb.json" if format == "glb" else "manifest.json"
            value = json.loads((self.root / source_sha256 / name).read_text())
        except FileNotFoundError:
            return None
        if (value.get("source_sha256") != source_sha256
                or value.get("policy") != ("mesh-indexed-glb-v2" if format == "glb" else "mesh-qem-v1")
                or not re.fullmatch(r"[0-9a-f]{64}", value.get("sha256", ""))
                or not 0 < value.get("size_bytes", 0) < value.get("source_size_bytes", 0)
                or not 0 < value.get("faces", 0) <= value.get("source_faces", 0)
                or value.get("media_type") != ("model/gltf-binary" if format == "glb" else "model/stl")):
            raise ValueError("Invalid visual preview metadata")
        return value

    def read(self, source_sha256: str, preview_sha256: str) -> bytes:
        metadata = next((value for format in ("stl", "glb")
                         if (value := self.describe(source_sha256, format))
                         and value["sha256"] == preview_sha256), None)
        if not metadata or metadata["sha256"] != preview_sha256:
            raise KeyError("Preview does not belong to the authorized source asset")
        suffix = ".glb" if metadata["media_type"] == "model/gltf-binary" else ".stl"
        payload = (self.root / source_sha256 / (preview_sha256 + suffix)).read_bytes()
        if len(payload) != metadata["size_bytes"] or hashlib.sha256(payload).hexdigest() != preview_sha256:
            raise ValueError("Visual preview content digest mismatch")
        return payload


class RegistryService(_RegistryAssetServiceMixin, _RegistryPublishServiceMixin):
    def __init__(
        self,
        repository: RegistryRepository,
        *,
        storage: ObjectStoragePort | None = None,
        published_assets: PublishedModelAssetReader | None = None,
        preview_root: str | None = None,
        cursor_secret: str = _IN_MEMORY_PREFLIGHT_SECRET,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self._published_assets = published_assets
        self.previews = RobotModelPreviews(preview_root)
        self._repository = repository
        self._storage = storage
        self._preflight_codec = CursorCodec(cursor_secret)
        self._clock = clock

    def _authorize(
        self,
        capability: str,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
    ) -> RegistryScope:
        if not organization_id or not project_id:
            raise problem(
                status=422,
                code="REGISTRY_SCOPE_REQUIRED",
                title="Registry scope is required",
                detail="An exact organization and project scope are required.",
            )
        ScopeGuard.require(auth, project_id)
        auth.require_capability(capability, project_id)
        return self._registry_scope(organization_id, project_id)

    def _authorize_read(
        self, *, auth: AuthContext, organization_id: str, project_id: str
    ) -> RegistryScope:
        return self._authorize(
            "robot_model.read", auth=auth, organization_id=organization_id, project_id=project_id
        )

    def _authorize_manage(
        self, *, auth: AuthContext, organization_id: str, project_id: str
    ) -> RegistryScope:
        return self._authorize(
            "robot_model.manage", auth=auth, organization_id=organization_id, project_id=project_id
        )

    def _registry_scope(self, organization_id: str, project_id: str) -> RegistryScope:
        if not self._repository.has_organization_project(
            organization_id=organization_id, project_id=project_id
        ):
            raise problem(
                status=403,
                code="ORGANIZATION_SCOPE_DENIED",
                title="Organization access denied",
                detail="The current project is not a member of the requested organization.",
            )
        return RegistryScope(organization_id=organization_id, project_id=project_id)

    def list_robot_models(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        query: str | None,
        request_id: str,
    ) -> RobotModelPage:
        scope = self._authorize_read(
            auth=auth, organization_id=organization_id, project_id=project_id
        )
        items = self._repository.list_robot_models(
            organization_id=organization_id, project_id=project_id, query=query
        )
        self._audit(
            auth=auth,
            scope=scope,
            action="registry.robot_model.listed",
            resource_id=organization_id,
            request_id=request_id,
            outcome="SUCCEEDED",
        )
        return RobotModelPage(
            items=items,
            page_info=PageInfo(
                has_next_page=False,
                has_previous_page=False,
                start_cursor=None,
                end_cursor=None,
            ),
            snapshot_at=self._clock(),
            scope=scope,
            request_id=request_id,
        )

    def get_robot_model_version(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        version_id: str,
        request_id: str,
    ) -> RobotModelVersionEnvelope:
        scope = self._authorize_read(
            auth=auth, organization_id=organization_id, project_id=project_id
        )
        item = self._repository.get_robot_model_version(
            organization_id=organization_id, project_id=project_id, version_id=version_id
        )
        if item is None:
            raise problem(
                status=404,
                code="ROBOT_MODEL_VERSION_NOT_FOUND",
                title="Robot model version not found",
                detail="The requested robot model version does not exist in this organization.",
            )
        self._audit(
            auth=auth,
            scope=scope,
            action="registry.robot_model_version.read",
            resource_id=version_id,
            request_id=request_id,
            outcome="SUCCEEDED",
        )
        return RobotModelVersionEnvelope(data=item, scope=scope, request_id=request_id)

    def discard_robot_model_import(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        version_id: str,
        fallback_version_id: str | None,
        request_id: str,
    ) -> None:
        """Rollback an unbound import and remove every upload-owned server file."""

        scope = self._authorize_manage(
            auth=auth, organization_id=organization_id, project_id=project_id
        )
        try:
            cleanup = self._repository.discard_robot_model_import(
                organization_id=organization_id,
                project_id=project_id,
                version_id=version_id,
                fallback_version_id=fallback_version_id,
            )
        except ValueError as exc:
            raise problem(
                status=409,
                code="ROBOT_MODEL_IMPORT_IN_USE",
                title="Robot model import cannot be discarded",
                detail=("Only an unbound draft or an unbound import publication can be discarded."),
            ) from exc

        self._clean_upload_files(cleanup)
        self._audit(
            auth=auth,
            scope=scope,
            action="registry.robot_model_import.discarded",
            resource_id=version_id,
            request_id=request_id,
            outcome="SUCCEEDED",
        )

    def delete_robot_model(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        model_id: str,
        request_id: str,
    ) -> None:
        ScopeGuard.require(auth, project_id)
        auth.require_organization_capability(organization_id, "robot_model.manage")
        scope = self._registry_scope(organization_id, project_id)
        try:
            cleanup = self._repository.delete_robot_model(
                organization_id=organization_id, project_id=project_id, model_id=model_id
            )
        except ValueError as exc:
            raise problem(
                status=409,
                code="ROBOT_MODEL_IN_USE",
                title="Robot model is in use",
                detail="该模型的版本仍被机器人、历史绑定或数据记录引用，无法删除。",
            ) from exc
        self._clean_upload_files(cleanup)
        self._audit(
            auth=auth,
            scope=scope,
            action="registry.robot_model.deleted",
            resource_type="ROBOT_MODEL",
            resource_id=model_id,
            request_id=request_id,
            outcome="SUCCEEDED",
        )

    def _clean_upload_files(self, cleanup: RobotModelImportCleanup | None) -> None:
        if cleanup is not None and cleanup.files:
            storage = self._storage_or_problem()
            delete_object = getattr(storage, "delete_object", None)
            for item in cleanup.files:
                storage.abort_multipart(item.object_key, item.multipart_upload_id)
                if callable(delete_object):
                    delete_object(item.object_key)

    def create_robot_model_draft(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        source_version_id: str,
        idempotency_key: str,
        request_id: str,
        command: CreateRobotModelDraftRequest,
    ) -> RobotModelVersionEnvelope:
        scope = self._authorize_manage(
            auth=auth, organization_id=organization_id, project_id=project_id
        )
        fingerprint = request_fingerprint(command.model_dump(mode="json"))
        new_version_id = f"version-{uuid4()}"
        try:
            draft = self._repository.create_robot_model_draft(
                organization_id=organization_id,
                project_id=project_id,
                source_version_id=source_version_id,
                new_version_id=new_version_id,
                version_label=command.version_label,
                update_scope=command.update_scope,
                idempotency_key=idempotency_key,
                request_fingerprint=fingerprint,
                created_at=self._clock(),
            )
        except KeyError as error:
            raise problem(
                status=404,
                code="ROBOT_MODEL_VERSION_NOT_FOUND",
                title="Robot model version not found",
                detail="The published source version does not exist in this organization.",
            ) from error
        except ValueError as error:
            detail = str(error)
            if "idempotency" in detail:
                raise idempotency_conflict() from error
            raise problem(
                status=409,
                code=(
                    "ROBOT_MODEL_VERSION_LABEL_EXISTS"
                    if "label already exists" in detail
                    else "ROBOT_MODEL_DRAFT_SOURCE_INVALID"
                ),
                title="Robot model draft cannot be created",
                detail=(
                    "Choose a unique version label for this robot model."
                    if "label already exists" in detail
                    else "Only a published fixed version can be used as the draft source."
                ),
            ) from error
        self._audit(
            auth=auth,
            scope=scope,
            action="registry.robot_model_version.draft_created",
            resource_id=draft.id,
            request_id=request_id,
            outcome="SUCCEEDED",
        )
        return RobotModelVersionEnvelope(data=draft, scope=scope, request_id=request_id)

    def create_robot_model(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        idempotency_key: str,
        request_id: str,
        command: CreateRobotModelRequest,
    ) -> RobotModelVersionEnvelope:
        scope = self._authorize_manage(
            auth=auth, organization_id=organization_id, project_id=project_id
        )
        fingerprint = request_fingerprint(command.model_dump(mode="json"))
        model_id = f"model-{uuid4()}"
        version_id = f"version-{uuid4()}"
        try:
            draft = self._repository.create_robot_model(
                organization_id=organization_id,
                project_id=project_id,
                model_id=model_id,
                version_id=version_id,
                manufacturer=command.manufacturer,
                model_code=command.model_code,
                display_name=command.display_name,
                version_label=command.version_label,
                idempotency_key=idempotency_key,
                request_fingerprint=fingerprint,
                created_at=self._clock(),
            )
        except ValueError as error:
            detail = str(error)
            if "idempotency" in detail:
                raise idempotency_conflict() from error
            raise problem(
                status=409,
                code="ROBOT_MODEL_IDENTITY_EXISTS",
                title="Robot model already exists",
                detail="Use a unique manufacturer and model code, or select the existing model.",
            ) from error
        self._audit(
            auth=auth,
            scope=scope,
            action="registry.robot_model.created",
            resource_id=draft.robot_model_id,
            request_id=request_id,
            outcome="SUCCEEDED",
        )
        return RobotModelVersionEnvelope(data=draft, scope=scope, request_id=request_id)

    def _require_version(self, *, organization_id: str, project_id: str, version_id: str) -> Any:
        item = self._repository.get_robot_model_version(
            organization_id=organization_id, project_id=project_id, version_id=version_id
        )
        if item is None:
            raise problem(
                status=404,
                code="ROBOT_MODEL_VERSION_NOT_FOUND",
                title="Robot model version not found",
                detail="The requested robot model version does not exist in this organization.",
            )
        return item

    def _require_draft_version(
        self, *, organization_id: str, project_id: str, version_id: str
    ) -> Any:
        item = self._require_version(
            organization_id=organization_id, project_id=project_id, version_id=version_id
        )
        if item.lifecycle != "DRAFT":
            raise problem(
                status=409,
                code="ROBOT_MODEL_VERSION_NOT_DRAFT",
                title="Robot model version is immutable",
                detail="Assets can only be changed while the robot model version is a draft.",
            )
        return item

    def _audit(
        self,
        *,
        auth: AuthContext,
        scope: RegistryScope,
        action: str,
        resource_type: str = "ROBOT_MODEL_VERSION",
        resource_id: str,
        request_id: str,
        outcome: str,
    ) -> None:
        assert scope.project_id is not None
        self._repository.append_audit(
            RegistryAuditEvent(
                organization_id=scope.organization_id,
                project_id=scope.project_id,
                actor_id=auth.subject_id,
                action=action,
                resource_type=resource_type,
                resource_id=resource_id,
                request_id=request_id,
                outcome=outcome,
                occurred_at=self._clock(),
            )
        )
