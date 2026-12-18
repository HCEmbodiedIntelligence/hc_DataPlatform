"""Joint-mapping, URDF parsing, and preflight/publish methods for RegistryService."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace as dataclass_replace
from datetime import timedelta
from typing import Any
from uuid import uuid4
from xml.etree import ElementTree

from hc_data_platform.core.errors import problem
from hc_data_platform.security.auth import AuthContext
from hc_data_platform.security.idempotency import idempotency_conflict, request_fingerprint

from ..asset_manifest import asset_manifest
from ..models import (
    BlockedReason,
    PublishRobotModelVersionRequest,
    RegistryScope,
    ReplaceRobotModelJointMappingsRequest,
    RobotModelJointMapping,
    RobotModelJointMappingPage,
    RobotModelPublishCheck,
    RobotModelPublishPreflight,
    RobotModelPublishPreflightEnvelope,
    RobotModelVersionEnvelope,
)
from ..repository import (
    RobotModelPublishPreflightRecord,
)

_ASSET_PART_SIZE_BYTES = 16 * 1024**2
_ASSET_INITIAL_PART_LIMIT = 32
_ASSET_AUTHORIZATION_TTL = timedelta(minutes=15)
_PUBLISH_PREFLIGHT_TTL = timedelta(minutes=10)
_MAX_URDF_BYTES = 32 * 1024 * 1024
_IN_MEMORY_PREFLIGHT_SECRET = "registry-in-memory-preflight-secret"
_DATABASE_DOWNLOAD_TOKEN_KIND = "robot-model-asset-database-download/v1"


class _RegistryPublishServiceMixin:
    def list_robot_model_joint_mappings(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        version_id: str,
        request_id: str,
    ) -> RobotModelJointMappingPage:
        scope = self._authorize_read(
            auth=auth, organization_id=organization_id, project_id=project_id
        )
        self._require_version(
            organization_id=organization_id, project_id=project_id, version_id=version_id
        )
        items = self._repository.list_robot_model_joint_mappings(
            organization_id=organization_id,
            project_id=project_id,
            version_id=version_id,
        )
        self._audit(
            auth=auth,
            scope=scope,
            action="registry.robot_model_joint_mappings.listed",
            resource_id=version_id,
            request_id=request_id,
            outcome="SUCCEEDED",
        )
        return RobotModelJointMappingPage(
            items=items,
            mapping_hash=self._joint_mapping_hash(items),
            scope=scope,
            request_id=request_id,
        )

    def replace_robot_model_joint_mappings(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        version_id: str,
        expected_etag: str,
        idempotency_key: str,
        request_id: str,
        command: ReplaceRobotModelJointMappingsRequest,
    ) -> RobotModelVersionEnvelope:
        scope = self._authorize_manage(
            auth=auth, organization_id=organization_id, project_id=project_id
        )
        self._require_draft_version(
            organization_id=organization_id, project_id=project_id, version_id=version_id
        )
        try:
            updated = self._repository.replace_robot_model_joint_mappings(
                organization_id=organization_id,
                project_id=project_id,
                version_id=version_id,
                expected_etag=expected_etag,
                idempotency_key=idempotency_key,
                request_fingerprint=request_fingerprint(command.model_dump(mode="json")),
                mappings=command.mappings,
                mapping_hash=self._joint_mapping_hash(command.mappings),
                updated_at=self._clock(),
            )
        except KeyError as exc:
            raise problem(
                status=404,
                code="ROBOT_MODEL_VERSION_NOT_FOUND",
                title="Robot model version not found",
                detail="The requested robot model version does not exist in this organization.",
            ) from exc
        except ValueError as exc:
            message = str(exc)
            if "idempotency" in message:
                raise idempotency_conflict() from exc
            if "etag" in message:
                raise problem(
                    status=412,
                    code="ROBOT_MODEL_VERSION_ETAG_MISMATCH",
                    title="Robot model version changed",
                    detail="Reload the fixed version before replacing its joint mappings.",
                ) from exc
            raise problem(
                status=409,
                code="ROBOT_MODEL_VERSION_NOT_DRAFT",
                title="Robot model version is immutable",
                detail=(
                    "Joint mappings can only be changed while the robot model version is a draft."
                ),
            ) from exc
        self._audit(
            auth=auth,
            scope=scope,
            action="registry.robot_model_joint_mappings.replaced",
            resource_id=version_id,
            request_id=request_id,
            outcome="SUCCEEDED",
        )
        return RobotModelVersionEnvelope(data=updated, scope=scope, request_id=request_id)

    def preflight_robot_model_publish(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        version_id: str,
        expected_etag: str,
        idempotency_key: str,
        request_id: str,
    ) -> RobotModelPublishPreflightEnvelope:
        """Validate immutable draft inputs and issue a short-lived publish proof.

        A preflight is deliberately persisted before its opaque proof is returned:
        publishing can therefore reject stale assets/mappings atomically rather
        than trusting a browser-supplied validation result.
        """

        scope = self._authorize_manage(
            auth=auth, organization_id=organization_id, project_id=project_id
        )
        fingerprint = request_fingerprint(
            {"operation": "registry.robot_model_version.preflight_publish", "etag": expected_etag}
        )
        existing = self._repository.find_publish_preflight_by_idempotency(
            organization_id=organization_id,
            project_id=project_id,
            version_id=version_id,
            idempotency_key=idempotency_key,
        )
        if existing is not None:
            if existing.request_fingerprint != fingerprint:
                raise idempotency_conflict()
            return self._preflight_envelope(existing, scope=scope, request_id=request_id)

        version = self._require_version(
            organization_id=organization_id, project_id=project_id, version_id=version_id
        )
        if version.etag != expected_etag:
            raise problem(
                status=412,
                code="ROBOT_MODEL_VERSION_ETAG_MISMATCH",
                title="Robot model version changed",
                detail="Reload the draft before starting a publish preflight.",
            )

        checks, manifest_hash, mapping_hash = self._evaluate_publish_preflight(
            organization_id=organization_id,
            project_id=project_id,
            version_id=version_id,
            version=version,
        )
        now = self._clock()
        record_without_token = RobotModelPublishPreflightRecord(
            organization_id=organization_id,
            project_id=project_id,
            preflight_id=str(uuid4()),
            version_id=version_id,
            idempotency_key=idempotency_key,
            request_fingerprint=fingerprint,
            expected_etag=expected_etag,
            asset_manifest_hash=manifest_hash,
            mapping_hash=mapping_hash,
            allowed=all(item.passed for item in checks),
            status="ISSUED",
            token_hash="",
            checks=checks,
            expires_at=now + _PUBLISH_PREFLIGHT_TTL,
            created_at=now,
            consumed_at=None,
        )
        token = self._preflight_token(record_without_token)
        record = dataclass_replace(
            record_without_token,
            token_hash=hashlib.sha256(token.encode()).hexdigest(),
        )
        try:
            self._repository.create_publish_preflight(record)
        except Exception:
            concurrent = self._repository.find_publish_preflight_by_idempotency(
                organization_id=organization_id,
                project_id=project_id,
                version_id=version_id,
                idempotency_key=idempotency_key,
            )
            if concurrent is None or concurrent.request_fingerprint != fingerprint:
                raise
            record = concurrent
        self._audit(
            auth=auth,
            scope=scope,
            action="registry.robot_model_version.preflight_publish",
            resource_id=version_id,
            request_id=request_id,
            outcome="SUCCEEDED",
        )
        return self._preflight_envelope(record, scope=scope, request_id=request_id)

    def publish_robot_model_version(
        self,
        *,
        auth: AuthContext,
        organization_id: str,
        project_id: str,
        version_id: str,
        expected_etag: str,
        idempotency_key: str,
        request_id: str,
        command: PublishRobotModelVersionRequest,
    ) -> RobotModelVersionEnvelope:
        scope = self._authorize_manage(
            auth=auth, organization_id=organization_id, project_id=project_id
        )
        preflight_id = self._decode_preflight_token(
            token=command.preflight_token,
            organization_id=organization_id,
            project_id=project_id,
            version_id=version_id,
        )
        try:
            updated = self._repository.publish_robot_model_version(
                organization_id=organization_id,
                project_id=project_id,
                version_id=version_id,
                preflight_id=preflight_id,
                token_hash=hashlib.sha256(command.preflight_token.encode()).hexdigest(),
                idempotency_key=idempotency_key,
                expected_etag=expected_etag,
                occurred_at=self._clock(),
            )
        except KeyError as exc:
            raise problem(
                status=404,
                code="ROBOT_MODEL_PUBLISH_PREFLIGHT_NOT_FOUND",
                title="Publish preflight not found",
                detail="Start a new publish preflight for this robot model version.",
            ) from exc
        except PermissionError as exc:
            raise problem(
                status=422,
                code="ROBOT_MODEL_PUBLISH_PREFLIGHT_TOKEN_INVALID",
                title="Publish preflight token is invalid",
                detail="Start a new publish preflight for this robot model version.",
            ) from exc
        except TimeoutError as exc:
            raise problem(
                status=409,
                code="ROBOT_MODEL_PUBLISH_PREFLIGHT_EXPIRED",
                title="Publish preflight expired",
                detail="Run the publish preflight again before publishing the draft.",
            ) from exc
        except ValueError as exc:
            message = str(exc)
            if "idempotency" in message:
                raise idempotency_conflict() from exc
            if "etag" in message:
                raise problem(
                    status=412,
                    code="ROBOT_MODEL_VERSION_ETAG_MISMATCH",
                    title="Robot model version changed",
                    detail="Reload the draft and run a new publish preflight.",
                ) from exc
            raise problem(
                status=409,
                code="ROBOT_MODEL_PUBLISH_PREFLIGHT_STALE",
                title="Publish preflight is no longer valid",
                detail="The asset manifest, joint mappings, or version state changed.",
            ) from exc
        self._audit(
            auth=auth,
            scope=scope,
            action="registry.robot_model_version.published",
            resource_id=version_id,
            request_id=request_id,
            outcome="SUCCEEDED",
        )
        return RobotModelVersionEnvelope(data=updated, scope=scope, request_id=request_id)

    def _evaluate_publish_preflight(
        self,
        *,
        organization_id: str,
        project_id: str,
        version_id: str,
        version: Any,
    ) -> tuple[tuple[RobotModelPublishCheck, ...], str | None, str | None]:
        """Return deterministic checks, never a client-claimed validation result."""

        assets = self._repository.list_robot_model_assets(
            organization_id=organization_id, project_id=project_id, version_id=version_id
        )
        manifest_hash = (
            asset_manifest(assets, recorded_hash=version.asset_manifest_hash)[1] if assets else None
        )
        mappings = self._repository.list_robot_model_joint_mappings(
            organization_id=organization_id, project_id=project_id, version_id=version_id
        )
        mapping_hash = self._joint_mapping_hash(mappings)
        checks: list[RobotModelPublishCheck] = [
            RobotModelPublishCheck(
                code="DRAFT_VERSION",
                passed=version.lifecycle == "DRAFT",
                message=(
                    "The version is a mutable draft."
                    if version.lifecycle == "DRAFT"
                    else "Only a draft version can be published."
                ),
            ),
            RobotModelPublishCheck(
                code="ASSET_MANIFEST_CURRENT",
                passed=(
                    bool(assets)
                    and version.asset_availability == "AVAILABLE"
                    and version.asset_manifest_hash == manifest_hash
                ),
                message=(
                    "The immutable asset manifest is available."
                    if bool(assets)
                    and version.asset_availability == "AVAILABLE"
                    and version.asset_manifest_hash == manifest_hash
                    else "Complete the declared asset manifest before publishing."
                ),
            ),
            RobotModelPublishCheck(
                code="MAPPING_REVISION_CURRENT",
                passed=version.validation_input_hash == mapping_hash,
                message=(
                    "The saved joint mappings match the draft revision."
                    if version.validation_input_hash == mapping_hash
                    else "Save joint mappings for the current draft revision before publishing."
                ),
            ),
        ]
        urdfs = tuple(asset for asset in assets if asset.role.value == "URDF")
        checks.append(
            RobotModelPublishCheck(
                code="SINGLE_URDF",
                passed=len(urdfs) == 1,
                message=(
                    "Exactly one URDF asset is present."
                    if len(urdfs) == 1
                    else "A robot model version must contain exactly one URDF asset."
                ),
            )
        )
        if len(urdfs) != 1:
            checks.extend(
                (
                    RobotModelPublishCheck(
                        code="URDF_WELL_FORMED",
                        passed=False,
                        message="A single valid URDF is required before joint validation.",
                    ),
                    RobotModelPublishCheck(
                        code="JOINT_MAPPINGS_COMPLETE",
                        passed=False,
                        message="Joint mappings cannot be checked until the URDF is valid.",
                    ),
                )
            )
            return tuple(checks), manifest_hash, mapping_hash

        try:
            object_key, stored_asset, content = self._repository.get_robot_model_asset(
                organization_id=organization_id,
                project_id=project_id,
                asset_id=urdfs[0].asset_id,
            ) or (None, None, None)
            if object_key is None or stored_asset is None:
                raise KeyError(urdfs[0].asset_id)
            body = self._persisted_asset_content(
                organization_id=organization_id,
                project_id=project_id,
                object_key=object_key,
                asset=stored_asset,
                content=content,
            )
            joints = self._parse_urdf_joint_names((body,))
        except (KeyError, ValueError, ElementTree.ParseError, UnicodeDecodeError):
            checks.extend(
                (
                    RobotModelPublishCheck(
                        code="URDF_WELL_FORMED",
                        passed=False,
                        message=(
                            "The published URDF must be well-formed and within validation limits."
                        ),
                    ),
                    RobotModelPublishCheck(
                        code="JOINT_MAPPINGS_COMPLETE",
                        passed=False,
                        message="Joint mappings cannot be checked until the URDF is valid.",
                    ),
                )
            )
            return tuple(checks), manifest_hash, mapping_hash

        checks.append(
            RobotModelPublishCheck(
                code="URDF_WELL_FORMED",
                passed=True,
                message="The URDF structure and joint declarations are valid.",
            )
        )
        # Runtime samples use source names and the viewer maps them onto URDF joint
        # names, so publish validation must cover the URDF with mapping targets.
        mapped_targets = {item.target_joint_name for item in mappings}
        complete = mapped_targets == joints
        checks.append(
            RobotModelPublishCheck(
                code="JOINT_MAPPINGS_COMPLETE",
                passed=complete,
                message=(
                    "Joint mappings exactly cover every actuated URDF joint."
                    if complete
                    else "Joint mappings must exactly cover every actuated URDF joint."
                ),
            )
        )
        return tuple(checks), manifest_hash, mapping_hash

    @staticmethod
    def _parse_urdf_joint_names(chunks: Any) -> set[str]:
        body = bytearray()
        for chunk in chunks:
            body.extend(chunk)
            if len(body) > _MAX_URDF_BYTES:
                raise ValueError("URDF exceeds the validation size limit")
        lower = bytes(body).lower()
        if b"<!doctype" in lower or b"<!entity" in lower:
            raise ValueError("URDF must not declare external entities")
        root = ElementTree.fromstring(bytes(body))
        if root.tag.rsplit("}", 1)[-1] != "robot":
            raise ValueError("URDF root must be robot")
        known_types = {"revolute", "continuous", "prismatic", "fixed", "floating", "planar"}
        declared_names: set[str] = set()
        actuated_names: set[str] = set()
        mimic_targets: dict[str, str] = {}
        for element in root.iter():
            if element.tag.rsplit("}", 1)[-1] != "joint":
                continue
            name = element.attrib.get("name", "").strip()
            joint_type = element.attrib.get("type", "").strip()
            if not name or name in declared_names or joint_type not in known_types:
                raise ValueError("URDF joint declarations are invalid")
            declared_names.add(name)
            mimics = [child for child in element if child.tag.rsplit("}", 1)[-1] == "mimic"]
            if len(mimics) > 1:
                raise ValueError("URDF joint declares multiple mimic targets")
            if mimics:
                mimic_targets[name] = mimics[0].attrib.get("joint", "").strip()
            elif joint_type != "fixed":
                actuated_names.add(name)
        # A coupled gripper finger follows its driver joint in the URDF viewer;
        # it has no independent channel in the recorded state/action arrays.
        for name in mimic_targets:
            visited = {name}
            target = mimic_targets[name]
            while True:
                if target not in declared_names or target in visited:
                    raise ValueError("URDF mimic target is missing or cyclic")
                visited.add(target)
                if target not in mimic_targets:
                    break
                target = mimic_targets[target]
        return actuated_names

    def _preflight_token(self, record: RobotModelPublishPreflightRecord) -> str:
        return self._preflight_codec.encode(
            {
                "kind": "registry.robot_model.publish_preflight.v1",
                "organization_id": record.organization_id,
                "project_id": record.project_id,
                "version_id": record.version_id,
                "preflight_id": record.preflight_id,
                "expected_etag": record.expected_etag,
                "expires_at": record.expires_at.isoformat(),
            }
        )

    def _preflight_envelope(
        self,
        record: RobotModelPublishPreflightRecord,
        *,
        scope: RegistryScope,
        request_id: str,
    ) -> RobotModelPublishPreflightEnvelope:
        expired = record.expires_at <= self._clock() or record.status != "ISSUED"
        blockers = tuple(
            BlockedReason(code=item.code, message=item.message)
            for item in record.checks
            if not item.passed
        )
        if expired:
            blockers = (
                *blockers,
                BlockedReason(
                    code="PUBLISH_PREFLIGHT_EXPIRED",
                    message="Run the publish preflight again to obtain a current validation proof.",
                ),
            )
        return RobotModelPublishPreflightEnvelope(
            data=RobotModelPublishPreflight(
                allowed=record.allowed and not expired,
                preflight_token=(
                    self._preflight_token(record) if record.allowed and not expired else None
                ),
                expires_at=record.expires_at,
                expected_etag=record.expected_etag,
                asset_manifest_hash=record.asset_manifest_hash,
                mapping_hash=record.mapping_hash,
                checks=record.checks,
                blockers=blockers,
            ),
            scope=scope,
            request_id=request_id,
        )

    def _decode_preflight_token(
        self,
        *,
        token: str,
        organization_id: str,
        project_id: str,
        version_id: str,
    ) -> str:
        try:
            payload = self._preflight_codec.decode(token)
        except Exception as exc:
            raise problem(
                status=422,
                code="ROBOT_MODEL_PUBLISH_PREFLIGHT_TOKEN_INVALID",
                title="Publish preflight token is invalid",
                detail="Start a new publish preflight for this robot model version.",
            ) from exc
        if (
            payload.get("kind") != "registry.robot_model.publish_preflight.v1"
            or payload.get("organization_id") != organization_id
            or payload.get("project_id") != project_id
            or payload.get("version_id") != version_id
            or not isinstance(payload.get("preflight_id"), str)
            or not isinstance(payload.get("expected_etag"), str)
            or not isinstance(payload.get("expires_at"), str)
        ):
            raise problem(
                status=422,
                code="ROBOT_MODEL_PUBLISH_PREFLIGHT_TOKEN_INVALID",
                title="Publish preflight token is invalid",
                detail="Start a new publish preflight for this robot model version.",
            )
        return str(payload["preflight_id"])

    @staticmethod
    def _joint_mapping_hash(mappings: tuple[RobotModelJointMapping, ...]) -> str:
        payload = [
            item.model_dump(mode="json")
            for item in sorted(mappings, key=lambda candidate: candidate.source_joint_name)
        ]
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(encoded).hexdigest()
