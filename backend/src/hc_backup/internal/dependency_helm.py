"""Helm rendered manifest parsing and configuration artifact extraction."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from typing import Any

import yaml

from hc_backup.contracts import find_plaintext_secret_material

from .dependency_contracts import (
    _KUBERNETES_NAME_ADAPTER,
    _MAX_RENDERED_HELM_BYTES,
    _PUBLIC_KEY_SUFFIXES,
    _REQUIRED_SECRET_ENVIRONMENT,
    _SECRET_NAME_SUFFIXES,
    ConfigurationBackupError,
    DeploymentPublicConfigDocument,
    HelmSecretReference,
    PublicConfigEntry,
    PublicConfigMapRecord,
    RuntimeFieldDependency,
    WorkloadPublicEnvironment,
    _mapping,
)


class _UniqueSafeLoader(yaml.SafeLoader):
    pass


def _construct_unique_mapping(
    loader: _UniqueSafeLoader, node: yaml.nodes.MappingNode, deep: bool = False
) -> dict[object, object]:
    result: dict[object, object] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if not isinstance(key, str) or key in result:
            raise ConfigurationBackupError(
                "BACKUP_CONFIGURATION_HELM_INVALID",
                "the rendered Helm manifest contains a duplicate or non-string mapping key",
            )
        result[key] = loader.construct_object(value_node, deep=deep)
    return result


_UniqueSafeLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_unique_mapping,
)




def _sequence(value: object, *, code: str, message: str) -> Sequence[Any]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise ConfigurationBackupError(code, message)
    return value


def _is_secret_environment(name: str) -> bool:
    if name in _REQUIRED_SECRET_ENVIRONMENT:
        return True
    if name.endswith(_PUBLIC_KEY_SUFFIXES):
        return False
    return name.endswith(_SECRET_NAME_SUFFIXES)


def _metadata_identity(document: Mapping[str, Any]) -> tuple[str, str]:
    metadata = _mapping(
        document.get("metadata", {}),
        code="BACKUP_CONFIGURATION_HELM_INVALID",
        message="a rendered Helm object has malformed metadata",
    )
    name = metadata.get("name")
    namespace = metadata.get("namespace", "default")
    if not isinstance(name, str) or not isinstance(namespace, str):
        raise ConfigurationBackupError(
            "BACKUP_CONFIGURATION_HELM_INVALID",
            "a rendered Helm object has no stable name/namespace",
        )
    try:
        return (
            _KUBERNETES_NAME_ADAPTER.validate_python(namespace),
            _KUBERNETES_NAME_ADAPTER.validate_python(name),
        )
    except ValueError as exc:
        raise ConfigurationBackupError(
            "BACKUP_CONFIGURATION_HELM_INVALID", "a rendered Helm identity is invalid"
        ) from exc


def _pod_spec(document: Mapping[str, Any], kind: str) -> Mapping[str, Any]:
    spec = _mapping(
        document.get("spec"),
        code="BACKUP_CONFIGURATION_HELM_INVALID",
        message="a rendered workload has no spec",
    )
    if kind == "CronJob":
        job_template = _mapping(
            spec.get("jobTemplate"),
            code="BACKUP_CONFIGURATION_HELM_INVALID",
            message="a rendered CronJob has no job template",
        )
        spec = _mapping(
            job_template.get("spec"),
            code="BACKUP_CONFIGURATION_HELM_INVALID",
            message="a rendered CronJob job template has no spec",
        )
    template = _mapping(
        spec.get("template"),
        code="BACKUP_CONFIGURATION_HELM_INVALID",
        message="a rendered workload has no pod template",
    )
    return _mapping(
        template.get("spec"),
        code="BACKUP_CONFIGURATION_HELM_INVALID",
        message="a rendered workload has no pod spec",
    )


class HelmRenderedDependencyAdapter:
    """Extract exact public configuration and Secret references from Helm YAML."""

    def inspect(
        self, rendered: bytes
    ) -> tuple[DeploymentPublicConfigDocument, tuple[HelmSecretReference, ...]]:
        try:
            return self._inspect(rendered)
        except ConfigurationBackupError:
            raise
        except Exception as exc:
            raise ConfigurationBackupError(
                "BACKUP_CONFIGURATION_HELM_INVALID",
                "the rendered Helm manifest violates the deployment dependency contract",
            ) from exc

    def _inspect(
        self, rendered: bytes
    ) -> tuple[DeploymentPublicConfigDocument, tuple[HelmSecretReference, ...]]:
        if not rendered or len(rendered) > _MAX_RENDERED_HELM_BYTES:
            raise ConfigurationBackupError(
                "BACKUP_CONFIGURATION_HELM_INVALID",
                "the rendered Helm manifest is absent or exceeds its bounded size",
            )
        try:
            text = rendered.decode("utf-8")
            raw_documents = tuple(yaml.load_all(text, Loader=_UniqueSafeLoader))
        except ConfigurationBackupError:
            raise
        except (UnicodeDecodeError, yaml.YAMLError) as exc:
            raise ConfigurationBackupError(
                "BACKUP_CONFIGURATION_HELM_INVALID",
                "the rendered Helm manifest is not strict UTF-8 YAML",
            ) from exc
        documents = tuple(
            _mapping(
                value,
                code="BACKUP_CONFIGURATION_HELM_INVALID",
                message="a rendered Helm document is not an object",
            )
            for value in raw_documents
            if value is not None
        )
        config_maps: dict[tuple[str, str], Mapping[str, Any]] = {}
        workloads: list[tuple[Mapping[str, Any], str, str, str]] = []
        workload_kinds = {"Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob"}
        for document in documents:
            kind = document.get("kind")
            if not isinstance(kind, str):
                raise ConfigurationBackupError(
                    "BACKUP_CONFIGURATION_HELM_INVALID",
                    "a rendered Helm document has no kind",
                )
            namespace, name = _metadata_identity(document)
            if kind == "ConfigMap":
                identity = (namespace, name)
                if identity in config_maps:
                    raise ConfigurationBackupError(
                        "BACKUP_CONFIGURATION_HELM_INVALID",
                        "the rendered Helm manifest contains duplicate ConfigMap identity",
                    )
                config_maps[identity] = document
            elif kind in workload_kinds:
                workloads.append((document, kind, namespace, name))

        referenced_config_maps: set[tuple[str, str]] = set()
        literal_environment: list[WorkloadPublicEnvironment] = []
        runtime_fields: list[RuntimeFieldDependency] = []
        secret_bindings: dict[str, tuple[str, str, set[str]]] = {}
        for document, kind, namespace, workload_name in workloads:
            pod_spec = _pod_spec(document, kind)
            workload = f"{kind}/{namespace}/{workload_name}"
            for group_name in ("initContainers", "containers"):
                containers = _sequence(
                    pod_spec.get(group_name, ()),
                    code="BACKUP_CONFIGURATION_HELM_INVALID",
                    message="a rendered workload container list is malformed",
                )
                for raw_container in containers:
                    container = _mapping(
                        raw_container,
                        code="BACKUP_CONFIGURATION_HELM_INVALID",
                        message="a rendered workload container is malformed",
                    )
                    container_name = container.get("name")
                    if not isinstance(container_name, str):
                        raise ConfigurationBackupError(
                            "BACKUP_CONFIGURATION_HELM_INVALID",
                            "a rendered workload container has no name",
                        )
                    env_from = _sequence(
                        container.get("envFrom", ()),
                        code="BACKUP_CONFIGURATION_HELM_INVALID",
                        message="a rendered workload envFrom list is malformed",
                    )
                    for raw_source in env_from:
                        source = _mapping(
                            raw_source,
                            code="BACKUP_CONFIGURATION_HELM_INVALID",
                            message="a rendered workload envFrom source is malformed",
                        )
                        reference = source.get("configMapRef")
                        if reference is None or len(source) != 1:
                            raise ConfigurationBackupError(
                                "BACKUP_CONFIGURATION_HELM_UNSUPPORTED",
                                "only exact ConfigMap envFrom sources are supported",
                            )
                        config_ref = _mapping(
                            reference,
                            code="BACKUP_CONFIGURATION_HELM_INVALID",
                            message="a rendered ConfigMap reference is malformed",
                        )
                        ref_name = config_ref.get("name")
                        if (
                            not isinstance(ref_name, str)
                            or config_ref.get("optional", False) is not False
                            or not set(config_ref).issubset({"name", "optional"})
                        ):
                            raise ConfigurationBackupError(
                                "BACKUP_CONFIGURATION_HELM_INVALID",
                                "a rendered ConfigMap reference is absent or optional",
                            )
                        referenced_config_maps.add((namespace, ref_name))

                    environment = _sequence(
                        container.get("env", ()),
                        code="BACKUP_CONFIGURATION_HELM_INVALID",
                        message="a rendered workload environment list is malformed",
                    )
                    seen_environment: set[str] = set()
                    for raw_environment in environment:
                        item = _mapping(
                            raw_environment,
                            code="BACKUP_CONFIGURATION_HELM_INVALID",
                            message="a rendered workload environment entry is malformed",
                        )
                        env_name = item.get("name")
                        if (
                            not isinstance(env_name, str)
                            or re.fullmatch(r"^[A-Z][A-Z0-9_]{0,127}$", env_name) is None
                            or env_name in seen_environment
                        ):
                            raise ConfigurationBackupError(
                                "BACKUP_CONFIGURATION_HELM_INVALID",
                                "a rendered workload environment name is invalid",
                            )
                        seen_environment.add(env_name)
                        if "value" in item:
                            value = item.get("value")
                            if not isinstance(value, str) or "valueFrom" in item:
                                raise ConfigurationBackupError(
                                    "BACKUP_CONFIGURATION_HELM_INVALID",
                                    "a rendered literal environment entry is malformed",
                                )
                            if _is_secret_environment(env_name):
                                raise ConfigurationBackupError(
                                    "BACKUP_CONFIGURATION_PLAINTEXT_SECRET",
                                    "a Secret-shaped environment variable is rendered as plaintext",
                                )
                            literal_environment.append(
                                WorkloadPublicEnvironment(
                                    workload=workload,
                                    container=container_name,
                                    name=env_name,
                                    value=value,
                                )
                            )
                            continue
                        value_from = _mapping(
                            item.get("valueFrom"),
                            code="BACKUP_CONFIGURATION_HELM_INVALID",
                            message="a rendered environment entry has no value source",
                        )
                        if "secretKeyRef" in value_from and len(value_from) == 1:
                            secret_ref = _mapping(
                                value_from["secretKeyRef"],
                                code="BACKUP_CONFIGURATION_HELM_INVALID",
                                message="a rendered Secret key reference is malformed",
                            )
                            secret_name = secret_ref.get("name")
                            secret_key = secret_ref.get("key")
                            if (
                                not isinstance(secret_name, str)
                                or not isinstance(secret_key, str)
                                or secret_ref.get("optional", False) is not False
                                or not set(secret_ref).issubset({"name", "key", "optional"})
                            ):
                                raise ConfigurationBackupError(
                                    "BACKUP_CONFIGURATION_SECRET_REFERENCE_INVALID",
                                    "a rendered Secret key reference is absent or optional",
                                )
                            existing = secret_bindings.get(env_name)
                            if existing is None:
                                secret_bindings[env_name] = (
                                    secret_name,
                                    secret_key,
                                    {f"{workload}:{container_name}"},
                                )
                            elif existing[:2] != (secret_name, secret_key):
                                raise ConfigurationBackupError(
                                    "BACKUP_CONFIGURATION_SECRET_REFERENCE_CONFLICT",
                                    "one environment variable resolves to multiple Secret keys",
                                )
                            else:
                                existing[2].add(f"{workload}:{container_name}")
                        elif "fieldRef" in value_from and len(value_from) == 1:
                            field_ref = _mapping(
                                value_from["fieldRef"],
                                code="BACKUP_CONFIGURATION_HELM_INVALID",
                                message="a rendered field reference is malformed",
                            )
                            field_path = field_ref.get("fieldPath")
                            if (
                                not isinstance(field_path, str)
                                or not set(field_ref).issubset({"fieldPath", "apiVersion"})
                                or (
                                    "apiVersion" in field_ref
                                    and not isinstance(field_ref["apiVersion"], str)
                                )
                            ):
                                raise ConfigurationBackupError(
                                    "BACKUP_CONFIGURATION_HELM_INVALID",
                                    "a rendered field reference has no field path",
                                )
                            runtime_fields.append(
                                RuntimeFieldDependency(
                                    workload=workload,
                                    container=container_name,
                                    name=env_name,
                                    field_path=field_path,
                                )
                            )
                        else:
                            raise ConfigurationBackupError(
                                "BACKUP_CONFIGURATION_HELM_UNSUPPORTED",
                                "a rendered environment value source is unsupported",
                            )

        missing = sorted(_REQUIRED_SECRET_ENVIRONMENT - set(secret_bindings))
        if missing:
            raise ConfigurationBackupError(
                "BACKUP_CONFIGURATION_REQUIRED_SECRET_MISSING",
                "the rendered release omits one or more required Secret dependencies",
            )

        public_maps: list[PublicConfigMapRecord] = []
        for identity in sorted(referenced_config_maps):
            raw_config_map = config_maps.get(identity)
            if raw_config_map is None:
                raise ConfigurationBackupError(
                    "BACKUP_CONFIGURATION_CONFIGMAP_MISSING",
                    "a workload references an absent rendered ConfigMap",
                )
            raw_data = _mapping(
                raw_config_map.get("data", {}),
                code="BACKUP_CONFIGURATION_HELM_INVALID",
                message="a rendered ConfigMap data field is malformed",
            )
            entries: list[PublicConfigEntry] = []
            for name, value in sorted(raw_data.items()):
                if (
                    not isinstance(value, str)
                    or re.fullmatch(r"^[A-Z][A-Z0-9_]{0,127}$", name) is None
                ):
                    raise ConfigurationBackupError(
                        "BACKUP_CONFIGURATION_HELM_INVALID",
                        "a rendered ConfigMap entry is not a string environment value",
                    )
                if _is_secret_environment(name):
                    raise ConfigurationBackupError(
                        "BACKUP_CONFIGURATION_PLAINTEXT_SECRET",
                        "a Secret-shaped environment variable is present in a ConfigMap",
                    )
                entries.append(PublicConfigEntry(name=name, value=value))
            public_maps.append(
                PublicConfigMapRecord(
                    namespace=identity[0],
                    name=identity[1],
                    entries=tuple(entries),
                )
            )

        references = tuple(
            HelmSecretReference(
                environment_variable=environment_variable,
                kubernetes_secret_name=value[0],
                secret_key_name=value[1],
                workloads=tuple(sorted(value[2])),
            )
            for environment_variable, value in sorted(secret_bindings.items())
        )
        public_document = DeploymentPublicConfigDocument(
            helm_render_sha256=hashlib.sha256(rendered).hexdigest(),
            config_maps=tuple(public_maps),
            workload_environment=tuple(
                sorted(
                    literal_environment,
                    key=lambda item: (item.workload, item.container, item.name),
                )
            ),
            runtime_fields=tuple(
                sorted(
                    runtime_fields,
                    key=lambda item: (item.workload, item.container, item.name),
                )
            ),
        )
        findings = find_plaintext_secret_material(public_document.model_dump(mode="json"))
        if findings:
            raise ConfigurationBackupError(
                "BACKUP_CONFIGURATION_PLAINTEXT_SECRET",
                "the public configuration contains Secret-shaped material",
            )
        return public_document, references
