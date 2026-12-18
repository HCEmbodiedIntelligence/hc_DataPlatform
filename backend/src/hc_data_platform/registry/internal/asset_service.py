"""Asset upload, download, and preview grant methods for RegistryService."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable
from datetime import timedelta
from pathlib import PurePosixPath
from typing import cast
from urllib.parse import quote, unquote
from uuid import uuid4

from hc_data_platform.core.context import select_request_scope
from hc_data_platform.core.errors import problem
from hc_data_platform.object_storage.models import CompletedPart, MultipartPart
from hc_data_platform.object_storage.ports import ObjectStoragePort
from hc_data_platform.security.auth import AuthContext
from hc_data_platform.security.idempotency import idempotency_conflict, request_fingerprint
from hc_data_platform.security.scope import ScopeGuard

from ..asset_manifest import asset_manifest
from ..models import (
    AuthorizeRobotModelAssetPartsRequest,
    CompleteRobotModelAssetFileRequest,
    CreateRobotModelAssetUploadRequest,
    RegistryScope,
    RobotAssetPartAuthorization,
    RobotAssetPartAuthorizationPage,
    RobotAssetUploadStatus,
    RobotModelAsset,
    RobotModelAssetDownloadAuthorization,
    RobotModelAssetPage,
    RobotModelAssetUploadEnvelope,
    RobotModelPreviewGrant,
    RobotModelViewerAssetGrant,
    RobotModelViewerAssetPage,
)
from ..repository import (
    RobotModelAssetUploadFileRecord,
    RobotModelAssetUploadRecord,
)

_ASSET_PART_SIZE_BYTES = 16 * 1024**2
_ASSET_INITIAL_PART_LIMIT = 32
_ASSET_AUTHORIZATION_TTL = timedelta(minutes=15)
_PUBLISH_PREFLIGHT_TTL = timedelta(minutes=10)
_MAX_URDF_BYTES = 32 * 1024 * 1024
_IN_MEMORY_PREFLIGHT_SECRET = "registry-in-memory-preflight-secret"
_DATABASE_DOWNLOAD_TOKEN_KIND = "robot-model-asset-database-download/v1"


class _RegistryAssetServiceMixin:
    def create_asset_upload(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        version_id: str,
        request_id: str,
        idempotency_key: str,
        command: CreateRobotModelAssetUploadRequest,
    ) -> RobotModelAssetUploadEnvelope:
        scope = self._authorize_manage(
            auth=auth, organization_id=organization_id, project_id=project_id
        )
        self._require_draft_version(
            organization_id=organization_id, project_id=project_id, version_id=version_id
        )
        fingerprint = request_fingerprint(command.model_dump(mode="json"))
        existing = self._repository.find_asset_upload_by_idempotency(
            organization_id=organization_id,
            project_id=project_id,
            version_id=version_id,
            idempotency_key=idempotency_key,
        )
        if existing is not None:
            if existing.request_fingerprint != fingerprint:
                raise idempotency_conflict()
            return self._upload_envelope(existing, scope=scope, request_id=request_id)

        storage = self._storage_or_problem()
        now = self._clock()
        upload_id = str(uuid4())
        files: list[RobotModelAssetUploadFileRecord] = []
        try:
            for requested_file in command.files:
                object_key = self._asset_object_key(
                    organization_id=organization_id,
                    project_id=project_id,
                    version_id=version_id,
                    upload_id=upload_id,
                    relative_path=requested_file.relative_path,
                )
                files.append(
                    RobotModelAssetUploadFileRecord(
                        relative_path=requested_file.relative_path,
                        role=requested_file.role,
                        media_type=requested_file.media_type,
                        size_bytes=requested_file.size_bytes,
                        sha256=requested_file.sha256,
                        object_key=object_key,
                        multipart_upload_id=storage.create_multipart(object_key),
                        status=RobotAssetUploadStatus.UPLOADING,
                        completed_etag=None,
                        completed_at=None,
                    )
                )
            record = RobotModelAssetUploadRecord(
                organization_id=organization_id,
                project_id=project_id,
                upload_id=upload_id,
                version_id=version_id,
                idempotency_key=idempotency_key,
                request_fingerprint=fingerprint,
                status=RobotAssetUploadStatus.UPLOADING,
                files=tuple(files),
                created_at=now,
                updated_at=now,
                completed_at=None,
            )
            self._repository.create_asset_upload(record)
        except Exception:
            for upload_file in files:
                storage.abort_multipart(upload_file.object_key, upload_file.multipart_upload_id)
            concurrent = self._repository.find_asset_upload_by_idempotency(
                organization_id=organization_id,
                project_id=project_id,
                version_id=version_id,
                idempotency_key=idempotency_key,
            )
            if concurrent is not None and concurrent.request_fingerprint == fingerprint:
                return self._upload_envelope(concurrent, scope=scope, request_id=request_id)
            raise
        self._audit(
            auth=auth,
            scope=scope,
            action="registry.robot_model_asset_upload.created",
            resource_id=version_id,
            request_id=request_id,
            outcome="SUCCEEDED",
        )
        return self._upload_envelope(record, scope=scope, request_id=request_id)

    def feature_unavailable(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        version_id: str,
        request_id: str,
        action: str,
    ) -> None:
        """Temporary guarded transition used until the durable publish preflight lands.

        It intentionally is a state conflict rather than a product 501, and does
        not report success or mutate the version.
        """

        scope = self._authorize_manage(
            auth=auth, organization_id=organization_id, project_id=project_id
        )
        self._require_version(
            organization_id=organization_id, project_id=project_id, version_id=version_id
        )
        self._audit(
            auth=auth,
            scope=scope,
            action=action,
            resource_id=version_id,
            request_id=request_id,
            outcome="FAILED",
        )
        raise problem(
            status=409,
            code="ROBOT_MODEL_PUBLISH_PREPARATION_REQUIRED",
            title="Robot model publish preparation is required",
            detail="Complete the asset manifest and mapping validation before publishing.",
        )

    def authorize_asset_parts(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        upload_id: str,
        request_id: str,
        command: AuthorizeRobotModelAssetPartsRequest,
    ) -> RobotAssetPartAuthorizationPage:
        scope = self._authorize_manage(
            auth=auth, organization_id=organization_id, project_id=project_id
        )
        record = self._require_upload(
            organization_id=organization_id, project_id=project_id, upload_id=upload_id
        )
        item = self._require_uploading_file(record, command.relative_path)
        total = self._total_parts(item.size_bytes)
        if command.part_numbers[-1] > total:
            raise problem(
                status=422,
                code="ROBOT_MODEL_ASSET_PART_OUT_OF_RANGE",
                title="Asset part number is out of range",
                detail="Requested part numbers exceed the declared asset size.",
            )
        authorizations = self._part_authorizations(item, command.part_numbers)
        self._audit(
            auth=auth,
            scope=scope,
            action="registry.robot_model_asset_upload.parts_authorized",
            resource_id=upload_id,
            request_id=request_id,
            outcome="SUCCEEDED",
        )
        return RobotAssetPartAuthorizationPage(items=authorizations)

    def complete_asset_upload_file(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        upload_id: str,
        request_id: str,
        command: CompleteRobotModelAssetFileRequest,
    ) -> RobotModelAssetUploadEnvelope:
        scope = self._authorize_manage(
            auth=auth, organization_id=organization_id, project_id=project_id
        )
        record = self._require_upload(
            organization_id=organization_id, project_id=project_id, upload_id=upload_id
        )
        self._require_draft_version(
            organization_id=organization_id,
            project_id=project_id,
            version_id=record.version_id,
        )
        item = self._require_uploading_file(record, command.relative_path, allow_completed=True)
        storage = self._storage_or_problem()
        if item.status is RobotAssetUploadStatus.COMPLETED:
            delete_object = getattr(storage, "delete_object", None)
            if callable(delete_object):
                delete_object(item.object_key)
            return self._upload_envelope(record, scope=scope, request_id=request_id)
        metadata = storage.head(item.object_key)
        if metadata is None:
            metadata = storage.complete_multipart(
                item.object_key,
                item.multipart_upload_id,
                tuple(
                    CompletedPart(part_number=part.part_number, etag=part.etag)
                    for part in command.parts
                ),
            )
        if metadata.size != item.size_bytes:
            raise problem(
                status=409,
                code="ROBOT_MODEL_ASSET_SIZE_MISMATCH",
                title="Asset size does not match upload declaration",
                detail="The completed object size differs from the immutable upload request.",
            )
        digest = hashlib.sha256()
        content = bytearray()
        for chunk in storage.read_chunks(item.object_key):
            digest.update(chunk)
            content.extend(chunk)
        if len(content) != item.size_bytes or digest.hexdigest() != item.sha256:
            raise problem(
                status=409,
                code="ROBOT_MODEL_ASSET_HASH_MISMATCH",
                title="Asset integrity check failed",
                detail="The completed object does not match the declared SHA-256 digest.",
            )
        now = self._clock()
        updated = self._repository.complete_asset_upload_file(
            organization_id=organization_id,
            project_id=project_id,
            upload_id=upload_id,
            relative_path=command.relative_path,
            completed_etag=metadata.etag,
            completed_at=now,
            asset=RobotModelAsset(
                asset_id=str(uuid4()),
                relative_path=item.relative_path,
                role=item.role,
                media_type=item.media_type,
                size_bytes=item.size_bytes,
                sha256=item.sha256,
                created_at=now,
            ),
            content=bytes(content),
        )
        delete_object = getattr(storage, "delete_object", None)
        if callable(delete_object):
            delete_object(item.object_key)
        if updated.status is not RobotAssetUploadStatus.COMPLETED and all(
            file.status is RobotAssetUploadStatus.COMPLETED for file in updated.files
        ):
            assets = self._repository.list_robot_model_assets(
                organization_id=organization_id,
                project_id=project_id,
                version_id=updated.version_id,
            )
            updated = self._repository.finalize_asset_upload(
                organization_id=organization_id,
                project_id=project_id,
                upload_id=upload_id,
                asset_manifest_hash=asset_manifest(assets)[1],
                updated_at=now,
            )
        self._audit(
            auth=auth,
            scope=scope,
            action="registry.robot_model_asset_upload.file_completed",
            resource_id=upload_id,
            request_id=request_id,
            outcome="SUCCEEDED",
        )
        return self._upload_envelope(updated, scope=scope, request_id=request_id)

    def list_robot_model_assets(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        version_id: str,
        request_id: str,
    ) -> RobotModelAssetPage:
        scope = self._authorize_read(
            auth=auth, organization_id=organization_id, project_id=project_id
        )
        self._require_version(
            organization_id=organization_id, project_id=project_id, version_id=version_id
        )
        items = self._repository.list_robot_model_assets(
            organization_id=organization_id, project_id=project_id, version_id=version_id
        )
        self._audit(
            auth=auth,
            scope=scope,
            action="registry.robot_model_asset.listed",
            resource_id=version_id,
            request_id=request_id,
            outcome="SUCCEEDED",
        )
        return RobotModelAssetPage(items=items, scope=scope, request_id=request_id)

    def authorize_viewer_assets(
        self, *, auth: AuthContext, organization_id: str, project_id: str,
        version_id: str, request_id: str,
    ) -> RobotModelViewerAssetPage:
        """One metadata read for all viewers; full content stays at the download boundary."""
        scope = self._authorize_read(
            auth=auth, organization_id=organization_id, project_id=project_id
        )
        self._require_version(
            organization_id=organization_id, project_id=project_id, version_id=version_id
        )
        assets = self._repository.list_robot_model_assets(
            organization_id=organization_id, project_id=project_id, version_id=version_id
        )
        items = []
        for asset in assets:
            if asset.role not in {"URDF", "MESH", "TEXTURE"}:
                continue
            grant = self._signed_asset_authorization(organization_id, project_id, asset)
            items.append(RobotModelViewerAssetGrant(
                asset=asset, authorization=grant, preview=self.preview_authorization(asset, grant, "glb")
            ))
        self._audit(
            auth=auth, scope=scope, action="registry.robot_model_assets.download_authorized",
            resource_id=version_id, request_id=request_id, outcome="SUCCEEDED",
        )
        return RobotModelViewerAssetPage(
            version_id=version_id, items=tuple(items), scope=scope, request_id=request_id
        )

    def preview_authorization(self, asset, grant, preview_format="glb"):
        metadata = self.previews.describe(asset.sha256, preview_format) if asset.role == "MESH" else None
        if metadata is None and asset.role == "MESH" and preview_format == "glb":
            metadata = self.previews.describe(asset.sha256, "stl")
        if metadata is None:
            return None
        return RobotModelPreviewGrant(
            asset_id=asset.asset_id, source_sha256=asset.sha256,
            sha256=metadata["sha256"], size_bytes=metadata["size_bytes"],
            media_type=metadata["media_type"], policy=metadata["policy"],
            expires_at=grant.expires_at,
            download_url=grant.download_url + "&preview_sha256=" + metadata["sha256"],
        )

    def authorize_asset_download(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        version_id: str,
        asset_id: str,
        request_id: str,
    ) -> RobotModelAssetDownloadAuthorization:
        scope = self._authorize_read(
            auth=auth, organization_id=organization_id, project_id=project_id
        )
        assets = self._repository.list_robot_model_assets(
            organization_id=organization_id, project_id=project_id, version_id=version_id
        )
        if not any(asset.asset_id == asset_id for asset in assets):
            raise problem(
                status=404,
                code="ROBOT_MODEL_ASSET_NOT_FOUND",
                title="Robot model asset not found",
                detail="The requested asset does not exist in this model version.",
            )
        found = self._repository.get_robot_model_asset(
            organization_id=organization_id, project_id=project_id, asset_id=asset_id
        )
        if found is None:
            raise problem(
                status=404,
                code="ROBOT_MODEL_ASSET_NOT_FOUND",
                title="Robot model asset not found",
                detail="The requested asset does not exist in this model version.",
            )
        return self._authorize_asset_result(
            auth=auth,
            scope=scope,
            organization_id=organization_id,
            project_id=project_id,
            request_id=request_id,
            found=found,
        )

    def authorize_published_asset_download(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        version_id: str,
        asset_id: str,
        request_id: str,
    ) -> RobotModelAssetDownloadAuthorization:
        ScopeGuard.require(auth, project_id, organization_id=organization_id)
        auth.require_organization_capability(organization_id, "robot_model.read")
        if self._published_assets is None:
            raise problem(
                status=503,
                code="PUBLISHED_MODEL_ASSETS_UNAVAILABLE",
                title="Published model assets unavailable",
                detail="The application has no published model content reader.",
            )
        found = self._published_assets.find(organization_id, version_id, asset_id)
        if found is None:
            raise problem(
                status=404,
                code="ROBOT_MODEL_ASSET_NOT_FOUND",
                title="Published model asset not found",
                detail="The asset does not belong to the selected published model.",
            )
        content_project, object_key, asset, content = found
        return self._authorize_asset_result(
            auth=auth,
            scope=RegistryScope(organization_id=organization_id, project_id=project_id),
            organization_id=organization_id,
            project_id=content_project,
            request_id=request_id,
            found=(object_key, asset, content),
        )

    def authorize_published_asset_downloads(
        self, *, auth: AuthContext, organization_id: str, project_id: str,
        version_id: str, asset_ids: tuple[str, ...], request_id: str,
    ) -> tuple[RobotModelAssetDownloadAuthorization, ...]:
        ScopeGuard.require(auth, project_id, organization_id=organization_id)
        auth.require_organization_capability(organization_id, "robot_model.read")
        return self._published_asset_grants(auth, organization_id, project_id, version_id, asset_ids, request_id)

    def authorize_episode_viewer_assets(
        self, *, auth: AuthContext, organization_id: str, project_id: str, region_code: str,
        version_id: str, assets: tuple[RobotModelAsset, ...], request_id: str,
    ) -> tuple[RobotModelAssetDownloadAuthorization, ...]:
        """The logical reader supplies only assets from the authorized immutable revision."""
        ScopeGuard.require(auth, project_id, region_code, organization_id)
        for capability in ("dataset_version.read", "episode.read"):
            auth.require_capability(capability, project_id, organization_id)
        if any(asset.role not in {"URDF", "MESH", "TEXTURE"} for asset in assets):
            raise ValueError("Asset is not part of the playback geometry")
        return self._published_asset_grants(
            auth, organization_id, project_id, version_id, tuple(a.asset_id for a in assets),
            request_id, expected_assets=assets,
        )

    def _published_asset_grants(self, auth, organization_id, project_id, version_id, asset_ids,
                                request_id, *, expected_assets=()):
        if self._published_assets is None:
            raise problem(status=503, code="PUBLISHED_MODEL_ASSETS_UNAVAILABLE",
                          title="Published model assets unavailable", detail="No published model reader.")
        found = self._published_assets.find_many(organization_id, version_id, asset_ids)
        if set(found) != set(asset_ids):
            raise problem(status=404, code="ROBOT_MODEL_ASSET_NOT_FOUND",
                          title="Published model asset not found", detail="Asset not in selected published model.")
        if any(found[asset.asset_id][1] != asset for asset in expected_assets):
            raise problem(status=409, code="FROZEN_MODEL_ASSET_MISMATCH", title="Frozen asset differs",
                          detail="Published asset metadata differs from the Episode snapshot.")
        grants = tuple(self._signed_asset_authorization(
            organization_id, found[asset_id][0], found[asset_id][1]
        ) for asset_id in asset_ids)
        if grants:
            self._audit(auth=auth, scope=RegistryScope(organization_id=organization_id, project_id=project_id),
                        action="registry.robot_model_assets.download_authorized", resource_id=version_id,
                        request_id=request_id, outcome="SUCCEEDED")
        return grants

    def _authorize_asset_result(
        self,
        *,
        auth: AuthContext,
        scope: RegistryScope,
        organization_id: str,
        project_id: str,
        request_id: str,
        found: tuple[str, RobotModelAsset, bytes | None],
    ) -> RobotModelAssetDownloadAuthorization:
        object_key, asset, content = found
        self._persisted_asset_content(
            organization_id=organization_id,
            project_id=project_id,
            object_key=object_key,
            asset=asset,
            content=content,
        )
        grant = self._signed_asset_authorization(organization_id, project_id, asset)
        self._audit(
            auth=auth, scope=scope, action="registry.robot_model_asset.download_authorized",
            resource_id=asset.asset_id, request_id=request_id, outcome="SUCCEEDED",
        )
        return grant

    def _signed_asset_authorization(self, organization_id, project_id, asset):
        # Bytes were validated at upload/publication and remain verified at the
        # download boundary. Issuing a grant must not re-read the entire model.
        expires_at = self._clock() + _ASSET_AUTHORIZATION_TTL
        token = self._preflight_codec.encode(
            {
                "kind": _DATABASE_DOWNLOAD_TOKEN_KIND,
                "organization_id": organization_id,
                "project_id": project_id,
                "asset_id": asset.asset_id,
                "expires_at": int(expires_at.timestamp()),
            }
        )
        url = (
            f"/api/v1/organizations/{quote(organization_id, safe='')}"
            f"/robot-model-assets/content?token={quote(token, safe='')}"
        )
        return RobotModelAssetDownloadAuthorization(
            asset_id=asset.asset_id,
            download_url=url,
            expires_at=expires_at,
            sha256=asset.sha256,
            media_type=asset.media_type,
        )

    def receive_authorized_asset_part(
        self,
        *,
        organization_id: str,
        token: str,
        body: bytes,
    ) -> MultipartPart:
        """Accept one short-lived, token-authorized part into server storage."""

        storage = self._storage_or_problem()
        receiver = getattr(storage, "put_authorized_part", None)
        if not callable(receiver):
            raise problem(
                status=503,
                code="ROBOT_MODEL_SERVER_STORAGE_UNAVAILABLE",
                title="Robot model server storage is unavailable",
                detail="The server-local robot model storage adapter is not active.",
            )
        typed_receiver = cast(Callable[..., MultipartPart], receiver)
        return typed_receiver(organization_id=organization_id, token=token, data=body)

    def open_authorized_asset_download(
        self,
        *,
        organization_id: str,
        token: str,
        preview_sha256: str | None = None,
    ) -> tuple[str, Iterable[bytes]]:
        """Resolve a signed PostgreSQL asset download without exposing storage internals."""

        try:
            payload = self._preflight_codec.decode(token)
        except Exception as exc:
            raise self._invalid_asset_download() from exc
        project_id = payload.get("project_id")
        asset_id = payload.get("asset_id")
        expires_at = payload.get("expires_at")
        if (
            payload.get("kind") != _DATABASE_DOWNLOAD_TOKEN_KIND
            or payload.get("organization_id") != organization_id
            or not isinstance(project_id, str)
            or not project_id
            or not isinstance(asset_id, str)
            or not asset_id
            or not isinstance(expires_at, int)
        ):
            raise self._invalid_asset_download()
        if expires_at < int(self._clock().timestamp()):
            raise problem(
                status=403,
                code="ROBOT_MODEL_ASSET_TRANSFER_EXPIRED",
                title="Robot model asset transfer expired",
                detail="Request a fresh robot-model asset transfer URL and retry.",
            )
        select_request_scope(project_id, organization_id=organization_id)
        found = self._repository.get_robot_model_asset(
            organization_id=organization_id,
            project_id=project_id,
            asset_id=asset_id,
            **({"include_content": False} if preview_sha256 is not None else {}),
        )
        if found is None:
            raise problem(
                status=404,
                code="ROBOT_MODEL_ASSET_NOT_FOUND",
                title="Robot model asset not found",
                detail="The authorized model asset no longer exists.",
            )
        object_key, asset, content = found
        if preview_sha256 is not None:
            try:
                body = self.previews.read(asset.sha256, preview_sha256)
            except (KeyError, FileNotFoundError) as exc:
                raise problem(status=404, code="ROBOT_PREVIEW_NOT_FOUND", title="Model preview unavailable", detail="No preview matches this authorized source asset.") from exc
            except ValueError as exc:
                raise problem(status=409, code="ROBOT_PREVIEW_INVALID", title="Model preview differs", detail="The visual preview failed its content digest check.") from exc
            return "preview.glb" if body[:4] == b"glTF" else "preview.stl", (body,)
        body = self._persisted_asset_content(
            organization_id=organization_id,
            project_id=project_id,
            object_key=object_key,
            asset=asset,
            content=content,
        )
        filename = unquote(PurePosixPath(asset.relative_path).name) or "robot-model-asset"
        return filename, tuple(
            body[offset : offset + 8 * 1024 * 1024]
            for offset in range(0, len(body), 8 * 1024 * 1024)
        )

    def _persisted_asset_content(
        self,
        *,
        organization_id: str,
        project_id: str,
        object_key: str,
        asset: RobotModelAsset,
        content: bytes | None,
    ) -> bytes:
        body = content
        if body is None:
            storage = self._storage_or_problem()
            try:
                body = b"".join(storage.read_chunks(object_key))
            except (FileNotFoundError, KeyError) as exc:
                raise problem(
                    status=409,
                    code="ROBOT_MODEL_ASSET_CONTENT_MISSING",
                    title="Robot model asset content is missing",
                    detail=(
                        "The legacy server file is unavailable and has not been migrated into "
                        "PostgreSQL. Re-import this model version."
                    ),
                ) from exc
            if len(body) != asset.size_bytes or hashlib.sha256(body).hexdigest() != asset.sha256:
                raise problem(
                    status=409,
                    code="ROBOT_MODEL_ASSET_CONTENT_INVALID",
                    title="Robot model asset content is invalid",
                    detail="The legacy server file differs from its registered checksum.",
                )
            self._repository.store_robot_model_asset_content(
                organization_id=organization_id,
                project_id=project_id,
                asset_id=asset.asset_id,
                content=body,
            )
        if len(body) != asset.size_bytes or hashlib.sha256(body).hexdigest() != asset.sha256:
            raise problem(
                status=409,
                code="ROBOT_MODEL_ASSET_CONTENT_INVALID",
                title="Robot model asset content is invalid",
                detail="The PostgreSQL asset content differs from its registered checksum.",
            )
        return body

    @staticmethod
    def _invalid_asset_download() -> Exception:
        return problem(
            status=403,
            code="ROBOT_MODEL_ASSET_TRANSFER_INVALID",
            title="Robot model asset transfer is invalid",
            detail="Request a fresh robot-model asset transfer URL and retry.",
        )

    def _require_upload(
        self, *, organization_id: str, project_id: str, upload_id: str
    ) -> RobotModelAssetUploadRecord:
        record = self._repository.get_asset_upload(
            organization_id=organization_id, project_id=project_id, upload_id=upload_id
        )
        if record is None:
            raise problem(
                status=404,
                code="ROBOT_MODEL_ASSET_UPLOAD_NOT_FOUND",
                title="Robot model asset upload not found",
                detail="The requested asset upload does not exist in this project.",
            )
        return record

    @staticmethod
    def _require_uploading_file(
        record: RobotModelAssetUploadRecord,
        relative_path: str,
        *,
        allow_completed: bool = False,
    ) -> RobotModelAssetUploadFileRecord:
        if record.status is not RobotAssetUploadStatus.UPLOADING and not allow_completed:
            raise problem(
                status=409,
                code="ROBOT_MODEL_ASSET_UPLOAD_NOT_ACTIVE",
                title="Robot model asset upload is not active",
                detail="Part authorizations are available only while the upload is active.",
            )
        item = next((file for file in record.files if file.relative_path == relative_path), None)
        if item is None:
            raise problem(
                status=404,
                code="ROBOT_MODEL_ASSET_UPLOAD_FILE_NOT_FOUND",
                title="Robot model asset upload file not found",
                detail="The requested file is not part of this upload session.",
            )
        return item

    def _upload_envelope(
        self,
        record: RobotModelAssetUploadRecord,
        *,
        scope: RegistryScope,
        request_id: str,
    ) -> RobotModelAssetUploadEnvelope:
        public = record.public(part_size_bytes=_ASSET_PART_SIZE_BYTES)
        files = tuple(
            item.model_copy(
                update={
                    "part_authorizations": (
                        ()
                        if item.status is not RobotAssetUploadStatus.UPLOADING
                        else self._part_authorizations(
                            file,
                            tuple(
                                range(
                                    1,
                                    min(
                                        self._total_parts(file.size_bytes),
                                        _ASSET_INITIAL_PART_LIMIT,
                                    )
                                    + 1,
                                )
                            ),
                        )
                    )
                }
            )
            for item, file in zip(public.files, record.files, strict=True)
        )
        return RobotModelAssetUploadEnvelope(
            data=public.model_copy(update={"files": files}), scope=scope, request_id=request_id
        )

    def _part_authorizations(
        self,
        item: RobotModelAssetUploadFileRecord,
        part_numbers: tuple[int, ...],
    ) -> tuple[RobotAssetPartAuthorization, ...]:
        storage = self._storage_or_problem()
        expires_at = self._clock() + _ASSET_AUTHORIZATION_TTL
        return tuple(
            RobotAssetPartAuthorization(
                part_number=number,
                url=storage.presign_part(
                    item.object_key,
                    item.multipart_upload_id,
                    number,
                    int(_ASSET_AUTHORIZATION_TTL.total_seconds()),
                ),
                expires_at=expires_at,
            )
            for number in part_numbers
        )

    @staticmethod
    def _total_parts(size_bytes: int) -> int:
        return (size_bytes + _ASSET_PART_SIZE_BYTES - 1) // _ASSET_PART_SIZE_BYTES

    @staticmethod
    def _asset_object_key(
        *,
        organization_id: str,
        project_id: str,
        version_id: str,
        upload_id: str,
        relative_path: str,
    ) -> str:
        return "/".join(
            (
                "registry-assets",
                quote(organization_id, safe=""),
                quote(project_id, safe=""),
                quote(version_id, safe=""),
                quote(upload_id, safe=""),
                quote(relative_path, safe=""),
            )
        )

    def _storage_or_problem(self) -> ObjectStoragePort:
        if self._storage is None:
            raise problem(
                status=503,
                code="ROBOT_MODEL_ASSET_STORAGE_UNAVAILABLE",
                title="Robot model asset storage is unavailable",
                detail=(
                    "The asset object-storage adapter is not configured. "
                    "Retry after it is restored."
                ),
            )
        return self._storage
