"""Test-only in-memory registry repository moved from src/."""

from __future__ import annotations

from dataclasses import replace as dataclass_replace
from datetime import datetime
from threading import RLock
from uuid import uuid4

from hc_data_platform.registry.models import (
    RobotAssetRole,
    RobotAssetUploadStatus,
    RobotModelAsset,
    RobotModelDraftScope,
    RobotModelJointMapping,
    RobotModelSummary,
    RobotModelVersion,
)
from hc_data_platform.registry.repository import (
    RegistryAuditEvent,
    RobotModelAssetUploadFileRecord,
    RobotModelAssetUploadRecord,
    RobotModelImportCleanup,
    RobotModelPublishPreflightRecord,
    _joint_mapping_hash,
)


class InMemoryRegistryRepository:
    """Thread-safe reference repository; production composition uses PostgreSQL."""

    def __init__(
        self,
        *,
        models: tuple[tuple[str, RobotModelSummary], ...] = (),
        versions: tuple[tuple[str, RobotModelVersion], ...] = (),
        organization_projects: tuple[tuple[str, str], ...] = (),
    ) -> None:
        self._models = list(models)
        self._versions = {(organization_id, value.id): value for organization_id, value in versions}
        self._organization_projects = frozenset(organization_projects)
        self._asset_uploads: dict[tuple[str, str, str], RobotModelAssetUploadRecord] = {}
        self._assets: dict[tuple[str, str, str], tuple[str, str, RobotModelAsset]] = {}
        self._asset_contents: dict[tuple[str, str, str], bytes] = {}
        self._joint_mappings: dict[tuple[str, str, str], tuple[RobotModelJointMapping, ...]] = {}
        self._command_receipts: dict[
            tuple[str, str, str, str, str], tuple[str, RobotModelVersion]
        ] = {}
        self._publish_preflights: dict[tuple[str, str, str], RobotModelPublishPreflightRecord] = {}
        self.audit_events: list[RegistryAuditEvent] = []
        self._lock = RLock()

    def list_robot_models(
        self, *, organization_id: str, project_id: str, query: str | None
    ) -> tuple[RobotModelSummary, ...]:
        if (organization_id, project_id) not in self._organization_projects:
            return ()
        needle = query.casefold().strip() if query else ""
        with self._lock:
            values = [
                value
                for candidate_organization, value in self._models
                if candidate_organization == organization_id
                and (
                    not needle
                    or needle in value.display_name.casefold()
                    or needle in value.model_code.casefold()
                    or needle in value.manufacturer.casefold()
                )
            ]
        return tuple(sorted(values, key=lambda value: (value.display_name.casefold(), value.id)))

    def has_organization_project(self, *, organization_id: str, project_id: str) -> bool:
        return (organization_id, project_id) in self._organization_projects

    def get_robot_model_version(
        self, *, organization_id: str, project_id: str, version_id: str
    ) -> RobotModelVersion | None:
        if (organization_id, project_id) not in self._organization_projects:
            return None
        with self._lock:
            candidate = self._versions.get((organization_id, version_id))
            return candidate

    def create_robot_model(
        self,
        *,
        organization_id: str,
        project_id: str,
        model_id: str,
        version_id: str,
        manufacturer: str,
        model_code: str,
        display_name: str,
        version_label: str,
        idempotency_key: str,
        request_fingerprint: str,
        created_at: datetime,
    ) -> RobotModelVersion:
        with self._lock:
            prior = next(
                (
                    receipt
                    for key, receipt in self._command_receipts.items()
                    if key[0] == organization_id
                    and key[1] == project_id
                    and key[3] == "CREATE_MODEL_DRAFT"
                    and key[4] == idempotency_key
                ),
                None,
            )
            if prior is not None:
                if prior[0] != request_fingerprint:
                    raise ValueError("robot model idempotency key was reused")
                return prior[1]
            if any(
                candidate_organization == organization_id
                and candidate.manufacturer.casefold() == manufacturer.casefold()
                and candidate.model_code.casefold() == model_code.casefold()
                for candidate_organization, candidate in self._models
            ):
                raise ValueError("robot model identity already exists")
            model = RobotModelSummary(
                id=model_id,
                manufacturer=manufacturer,
                model_code=model_code,
                display_name=display_name,
                current_published_version_id=None,
            )
            draft = RobotModelVersion(
                id=version_id,
                robot_model_id=model_id,
                version_label=version_label,
                lifecycle="DRAFT",
                asset_availability="MISSING",
                publish_readiness="CONFIGURATION_REQUIRED",
                asset_manifest_hash=None,
                validation_input_hash=None,
                etag=f'"registry:{version_id}:1"',
                allowed_actions=("VIEW", "EDIT_ASSETS", "EDIT_MAPPING", "PREFLIGHT_PUBLISH"),
                blocked_reasons=(),
            )
            self._models.append((organization_id, model))
            self._versions[(organization_id, version_id)] = draft
            self._joint_mappings[(organization_id, project_id, version_id)] = ()
            self._command_receipts[
                (organization_id, project_id, version_id, "CREATE_MODEL_DRAFT", idempotency_key)
            ] = (request_fingerprint, draft)
            return draft

    def create_robot_model_draft(
        self,
        *,
        organization_id: str,
        project_id: str,
        source_version_id: str,
        new_version_id: str,
        version_label: str,
        update_scope: RobotModelDraftScope,
        idempotency_key: str,
        request_fingerprint: str,
        created_at: datetime,
    ) -> RobotModelVersion:
        receipt_key = (
            organization_id,
            project_id,
            source_version_id,
            "CREATE_DRAFT",
            idempotency_key,
        )
        with self._lock:
            prior = self._command_receipts.get(receipt_key)
            if prior is not None:
                if prior[0] != request_fingerprint:
                    raise ValueError("robot model draft idempotency key was reused")
                return prior[1]
            source = self._versions.get((organization_id, source_version_id))
            if source is None:
                raise KeyError(source_version_id)
            if source.lifecycle != "PUBLISHED":
                raise ValueError("robot model draft source is not published")
            if any(
                candidate.robot_model_id == source.robot_model_id
                and candidate.version_label == version_label
                for (candidate_organization, _), candidate in self._versions.items()
                if candidate_organization == organization_id
            ):
                raise ValueError("robot model version label already exists")
            copied_assets = [
                (object_key, asset, self._asset_contents.get(asset_key))
                for asset_key, (
                    object_key,
                    candidate_version_id,
                    asset,
                ) in self._assets.items()
                if asset_key[0] == organization_id
                and asset_key[1] == project_id
                and candidate_version_id == source_version_id
                and not (
                    update_scope is RobotModelDraftScope.ASSETS
                    and asset.role in {RobotAssetRole.URDF, RobotAssetRole.CONFIG}
                )
            ]
            draft = RobotModelVersion(
                id=new_version_id,
                robot_model_id=source.robot_model_id,
                version_label=version_label,
                lifecycle="DRAFT",
                asset_availability=(
                    source.asset_availability
                    if update_scope is RobotModelDraftScope.MAPPINGS
                    else "MISSING"
                ),
                publish_readiness=(
                    "MAPPING_REQUIRED"
                    if update_scope is RobotModelDraftScope.MAPPINGS
                    else "CONFIGURATION_REQUIRED"
                ),
                asset_manifest_hash=(
                    source.asset_manifest_hash
                    if update_scope is RobotModelDraftScope.MAPPINGS
                    else None
                ),
                validation_input_hash=source.validation_input_hash,
                etag=f'"registry:{new_version_id}:1"',
                allowed_actions=("VIEW", "EDIT_ASSETS", "EDIT_MAPPING", "PREFLIGHT_PUBLISH"),
                blocked_reasons=(),
            )
            self._versions[(organization_id, new_version_id)] = draft
            for object_key, asset, content in copied_assets:
                cloned = asset.model_copy(
                    update={"asset_id": str(uuid4()), "created_at": created_at}
                )
                self._assets[(organization_id, project_id, cloned.asset_id)] = (
                    object_key,
                    new_version_id,
                    cloned,
                )
                if content is not None:
                    self._asset_contents[(organization_id, project_id, cloned.asset_id)] = content
            self._joint_mappings[(organization_id, project_id, new_version_id)] = (
                self._joint_mappings.get((organization_id, project_id, source_version_id), ())
            )
            self._command_receipts[receipt_key] = (request_fingerprint, draft)
            return draft

    def find_asset_upload_by_idempotency(
        self,
        *,
        organization_id: str,
        project_id: str,
        version_id: str,
        idempotency_key: str,
    ) -> RobotModelAssetUploadRecord | None:
        with self._lock:
            return next(
                (
                    item
                    for item in self._asset_uploads.values()
                    if item.organization_id == organization_id
                    and item.project_id == project_id
                    and item.version_id == version_id
                    and item.idempotency_key == idempotency_key
                ),
                None,
            )

    def create_asset_upload(self, record: RobotModelAssetUploadRecord) -> None:
        with self._lock:
            existing = self.find_asset_upload_by_idempotency(
                organization_id=record.organization_id,
                project_id=record.project_id,
                version_id=record.version_id,
                idempotency_key=record.idempotency_key,
            )
            if existing is not None:
                raise ValueError("asset upload idempotency key already exists")
            self._asset_uploads[(record.organization_id, record.project_id, record.upload_id)] = (
                record
            )

    def get_asset_upload(
        self, *, organization_id: str, project_id: str, upload_id: str
    ) -> RobotModelAssetUploadRecord | None:
        with self._lock:
            return self._asset_uploads.get((organization_id, project_id, upload_id))

    def complete_asset_upload_file(
        self,
        *,
        organization_id: str,
        project_id: str,
        upload_id: str,
        relative_path: str,
        completed_etag: str,
        completed_at: datetime,
        asset: RobotModelAsset,
        content: bytes,
    ) -> RobotModelAssetUploadRecord:
        key = (organization_id, project_id, upload_id)
        with self._lock:
            record = self._asset_uploads[key]
            files = tuple(
                item
                if item.relative_path != relative_path
                or item.status is RobotAssetUploadStatus.COMPLETED
                else RobotModelAssetUploadFileRecord(
                    relative_path=item.relative_path,
                    role=item.role,
                    media_type=item.media_type,
                    size_bytes=item.size_bytes,
                    sha256=item.sha256,
                    object_key=item.object_key,
                    multipart_upload_id=item.multipart_upload_id,
                    status=RobotAssetUploadStatus.COMPLETED,
                    completed_etag=completed_etag,
                    completed_at=completed_at,
                )
                for item in record.files
            )
            if not any(item.relative_path == relative_path for item in record.files):
                raise KeyError(relative_path)
            updated = RobotModelAssetUploadRecord(
                organization_id=record.organization_id,
                project_id=record.project_id,
                upload_id=record.upload_id,
                version_id=record.version_id,
                idempotency_key=record.idempotency_key,
                request_fingerprint=record.request_fingerprint,
                status=record.status,
                files=files,
                created_at=record.created_at,
                updated_at=completed_at,
                completed_at=record.completed_at,
            )
            self._asset_uploads[key] = updated
            for asset_key, (_, asset_version_id, existing_asset) in tuple(self._assets.items()):
                if (
                    asset_key[0] == organization_id
                    and asset_key[1] == project_id
                    and asset_version_id == record.version_id
                    and existing_asset.relative_path == relative_path
                ):
                    del self._assets[asset_key]
                    self._asset_contents.pop(asset_key, None)
            self._assets[(organization_id, project_id, asset.asset_id)] = (
                files[[item.relative_path for item in files].index(relative_path)].object_key,
                record.version_id,
                asset,
            )
            self._asset_contents[(organization_id, project_id, asset.asset_id)] = content
            return updated

    def list_robot_model_assets(
        self, *, organization_id: str, project_id: str, version_id: str
    ) -> tuple[RobotModelAsset, ...]:
        with self._lock:
            values = [
                asset
                for (organization, project, _), (
                    _key,
                    asset_version_id,
                    asset,
                ) in self._assets.items()
                if organization == organization_id
                and project == project_id
                and asset_version_id == version_id
            ]
        return tuple(sorted(values, key=lambda item: (item.relative_path, item.asset_id)))

    def get_robot_model_asset(
        self, *, organization_id: str, project_id: str, asset_id: str, include_content: bool = True
    ) -> tuple[str, RobotModelAsset, bytes | None] | None:
        with self._lock:
            key = (organization_id, project_id, asset_id)
            found = self._assets.get(key)
            return None if found is None else (found[0], found[2], self._asset_contents.get(key) if include_content else None)

    def store_robot_model_asset_content(
        self,
        *,
        organization_id: str,
        project_id: str,
        asset_id: str,
        content: bytes,
    ) -> None:
        with self._lock:
            key = (organization_id, project_id, asset_id)
            if key not in self._assets:
                raise KeyError(asset_id)
            self._asset_contents[key] = content

    def list_robot_model_joint_mappings(
        self, *, organization_id: str, project_id: str, version_id: str
    ) -> tuple[RobotModelJointMapping, ...]:
        with self._lock:
            return self._joint_mappings.get((organization_id, project_id, version_id), ())

    def replace_robot_model_joint_mappings(
        self,
        *,
        organization_id: str,
        project_id: str,
        version_id: str,
        expected_etag: str,
        idempotency_key: str,
        request_fingerprint: str,
        mappings: tuple[RobotModelJointMapping, ...],
        mapping_hash: str,
        updated_at: datetime,
    ) -> RobotModelVersion:
        with self._lock:
            receipt_key = (
                organization_id,
                project_id,
                version_id,
                "REPLACE_JOINT_MAPPINGS",
                idempotency_key,
            )
            prior = self._command_receipts.get(receipt_key)
            if prior is not None:
                if prior[0] != request_fingerprint:
                    raise ValueError("joint mapping idempotency key was reused")
                return prior[1]
            version_key = (organization_id, version_id)
            version = self._versions.get(version_key)
            if version is None:
                raise KeyError(version_id)
            if version.etag != expected_etag:
                raise ValueError("robot model version etag does not match")
            self._joint_mappings[(organization_id, project_id, version_id)] = tuple(
                sorted(mappings, key=lambda item: item.source_joint_name)
            )
            readiness = (
                "SAMPLE_VALIDATION_REQUIRED"
                if version.asset_availability == "AVAILABLE"
                else "CONFIGURATION_REQUIRED"
            )
            updated = version.model_copy(
                update={
                    "publish_readiness": readiness,
                    "validation_input_hash": mapping_hash,
                    "etag": f'"registry:{version_id}:{updated_at.timestamp():.6f}"',
                }
            )
            self._versions[version_key] = updated
            self._command_receipts[receipt_key] = (request_fingerprint, updated)
            return updated

    def find_publish_preflight_by_idempotency(
        self,
        *,
        organization_id: str,
        project_id: str,
        version_id: str,
        idempotency_key: str,
    ) -> RobotModelPublishPreflightRecord | None:
        with self._lock:
            return next(
                (
                    item
                    for item in self._publish_preflights.values()
                    if item.organization_id == organization_id
                    and item.project_id == project_id
                    and item.version_id == version_id
                    and item.idempotency_key == idempotency_key
                ),
                None,
            )

    def create_publish_preflight(self, record: RobotModelPublishPreflightRecord) -> None:
        with self._lock:
            existing = self.find_publish_preflight_by_idempotency(
                organization_id=record.organization_id,
                project_id=record.project_id,
                version_id=record.version_id,
                idempotency_key=record.idempotency_key,
            )
            if existing is not None:
                raise ValueError("publish preflight idempotency key already exists")
            self._publish_preflights[
                (record.organization_id, record.project_id, record.preflight_id)
            ] = record

    def publish_robot_model_version(
        self,
        *,
        organization_id: str,
        project_id: str,
        version_id: str,
        preflight_id: str,
        token_hash: str,
        idempotency_key: str,
        expected_etag: str,
        occurred_at: datetime,
    ) -> RobotModelVersion:
        key = (organization_id, project_id, preflight_id)
        with self._lock:
            preflight = self._publish_preflights.get(key)
            if preflight is None:
                raise KeyError(preflight_id)
            if preflight.token_hash != token_hash:
                raise PermissionError("publish preflight token does not match")
            if preflight.idempotency_key != idempotency_key:
                raise ValueError("publish idempotency key does not match preflight")
            version = self._versions.get((organization_id, version_id))
            if version is None:
                raise KeyError(version_id)
            if preflight.status == "CONSUMED":
                return version
            if preflight.status != "ISSUED" or preflight.expires_at <= occurred_at:
                raise TimeoutError("publish preflight has expired")
            if version.etag != expected_etag or preflight.expected_etag != expected_etag:
                raise ValueError("robot model version etag does not match")
            if not preflight.allowed or version.lifecycle != "DRAFT":
                raise ValueError("robot model version cannot be published")
            if version.asset_manifest_hash != preflight.asset_manifest_hash:
                raise ValueError("robot model asset manifest changed")
            mappings = self._joint_mappings.get((organization_id, project_id, version_id), ())
            if _joint_mapping_hash(mappings) != preflight.mapping_hash:
                raise ValueError("robot model joint mappings changed")
            updated = version.model_copy(
                update={
                    "lifecycle": "PUBLISHED",
                    "publish_readiness": "READY",
                    "etag": f'"registry:{version_id}:{occurred_at.timestamp():.6f}"',
                }
            )
            self._versions[(organization_id, version_id)] = updated
            self._models = [
                (
                    candidate_organization,
                    model.model_copy(update={"current_published_version_id": version_id}),
                )
                if candidate_organization == organization_id and model.id == version.robot_model_id
                else (candidate_organization, model)
                for candidate_organization, model in self._models
            ]
            self._publish_preflights[key] = dataclass_replace(
                preflight, status="CONSUMED", consumed_at=occurred_at
            )
            return updated

    def delete_robot_model(
        self, *, organization_id: str, project_id: str, model_id: str
    ) -> RobotModelImportCleanup:
        with self._lock:
            versions = [
                version.id
                for (org, _), version in self._versions.items()
                if org == organization_id and version.robot_model_id == model_id
            ]
            files = []
            for version_id in versions:
                cleanup = self._remove_version(organization_id, version_id, None)
                files.extend(cleanup.files)
            self._models = [
                (org, model)
                for org, model in self._models
                if (org, model.id) != (organization_id, model_id)
            ]
            return RobotModelImportCleanup(files=tuple(files))

    def discard_robot_model_import(
        self,
        *,
        organization_id: str,
        project_id: str,
        version_id: str,
        fallback_version_id: str | None,
    ) -> RobotModelImportCleanup | None:
        with self._lock:
            version = self._versions.get((organization_id, version_id))
            if version is None:
                return None
            if version.lifecycle not in {"DRAFT", "PUBLISHED"}:
                raise ValueError("robot model import is in use")

            fallback = (
                None
                if fallback_version_id is None
                else self._versions.get((organization_id, fallback_version_id))
            )
            if fallback_version_id is not None and (
                fallback_version_id == version_id
                or fallback is None
                or fallback.robot_model_id != version.robot_model_id
                or fallback.lifecycle != "PUBLISHED"
            ):
                raise ValueError("robot model fallback version is invalid")

            return self._remove_version(organization_id, version_id, fallback_version_id)

    def _remove_version(
        self, organization_id: str, version_id: str, fallback_version_id: str | None
    ) -> RobotModelImportCleanup:
        version = self._versions[(organization_id, version_id)]
        uploads = tuple(
            upload
            for (
                candidate_organization,
                _candidate_project,
                _,
            ), upload in self._asset_uploads.items()
            if candidate_organization == organization_id and upload.version_id == version_id
        )
        cleanup = RobotModelImportCleanup(
            files=tuple(item for upload in uploads for item in upload.files)
        )
        upload_keys = {
            key
            for key, upload in self._asset_uploads.items()
            if key[0] == organization_id and upload.version_id == version_id
        }
        for key in upload_keys:
            del self._asset_uploads[key]
        for key, (_object_key, candidate_version_id, _asset) in tuple(self._assets.items()):
            if key[0] == organization_id and candidate_version_id == version_id:
                del self._assets[key]
                self._asset_contents.pop(key, None)
        for mapping_key in tuple(self._joint_mappings):
            if mapping_key[0] == organization_id and mapping_key[2] == version_id:
                del self._joint_mappings[mapping_key]
        for preflight_key, item in tuple(self._publish_preflights.items()):
            if preflight_key[0] == organization_id and item.version_id == version_id:
                del self._publish_preflights[preflight_key]
        for receipt_key, (_fingerprint, response) in tuple(self._command_receipts.items()):
            if receipt_key[0] == organization_id and (
                receipt_key[2] == version_id or response.id == version_id
            ):
                del self._command_receipts[receipt_key]

        del self._versions[(organization_id, version_id)]
        remaining_versions = tuple(
            candidate
            for (candidate_organization, _), candidate in self._versions.items()
            if candidate_organization == organization_id
            and candidate.robot_model_id == version.robot_model_id
        )
        if not remaining_versions:
            self._models = [
                (candidate_organization, model)
                for candidate_organization, model in self._models
                if not (
                    candidate_organization == organization_id and model.id == version.robot_model_id
                )
            ]
        else:
            self._models = [
                (
                    candidate_organization,
                    model.model_copy(
                        update={
                            "current_published_version_id": (
                                fallback_version_id
                                if model.current_published_version_id == version_id
                                else model.current_published_version_id
                            )
                        }
                    ),
                )
                if candidate_organization == organization_id and model.id == version.robot_model_id
                else (candidate_organization, model)
                for candidate_organization, model in self._models
            ]
        return cleanup

    def finalize_asset_upload(
        self,
        *,
        organization_id: str,
        project_id: str,
        upload_id: str,
        asset_manifest_hash: str,
        updated_at: datetime,
    ) -> RobotModelAssetUploadRecord:
        key = (organization_id, project_id, upload_id)
        with self._lock:
            record = self._asset_uploads[key]
            if any(item.status is not RobotAssetUploadStatus.COMPLETED for item in record.files):
                raise ValueError("asset upload is not complete")
            updated = RobotModelAssetUploadRecord(
                organization_id=record.organization_id,
                project_id=record.project_id,
                upload_id=record.upload_id,
                version_id=record.version_id,
                idempotency_key=record.idempotency_key,
                request_fingerprint=record.request_fingerprint,
                status=RobotAssetUploadStatus.COMPLETED,
                files=record.files,
                created_at=record.created_at,
                updated_at=updated_at,
                completed_at=updated_at,
            )
            self._asset_uploads[key] = updated
            version_key = (organization_id, record.version_id)
            version = self._versions.get(version_key)
            if version is not None:
                self._versions[version_key] = version.model_copy(
                    update={
                        "asset_availability": "AVAILABLE",
                        "asset_manifest_hash": asset_manifest_hash,
                        "etag": f'"registry:{record.version_id}:{updated_at.timestamp():.6f}"',
                    }
                )
            return updated

    def append_audit(self, event: RegistryAuditEvent) -> None:
        with self._lock:
            self.audit_events.append(event)
