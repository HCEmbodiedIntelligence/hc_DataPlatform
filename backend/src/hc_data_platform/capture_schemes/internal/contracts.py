"""Semantic comparison shared by publication, instance checks and actual ingestion."""

from __future__ import annotations

import copy
from typing import Any

from ..axes import source_axis_order
from ..common import Document, digest, reject
from ..models import DeviceMapping, OutputContract, SchemeDraft


def structure_summary(info: Document) -> Document:
    # Dataset length and capture time are batch properties, never schema identity.
    return {
        "algorithm": "lerobot-input-structure/v1",
        "codebase_version": info.get("codebase_version"),
        "fps": info.get("fps"),
        "features": info.get("features", {}),
    }


_FORMAT_PRIORITY = ("MCAP", "CAPTURE_BUNDLE", "LEROBOT_V3")
_JOINT_EDIT_KINDS = frozenset({
    "zero_joints",
    "action_from_state",
    "fill_position",
    "fill_initial_action",
    "fill_action_from_next_frame",
    "generate_action",
})


def _v2_requires_semantic_output(rules_doc: Document) -> bool:
    return any(
        isinstance(op, dict) and op.get("enabled", True) and op.get("kind") in _JOINT_EDIT_KINDS
        for op in rules_doc.get("rules", ())
    )


def scheme_postprocessing_rules(document: Document) -> Document | None:
    """Return canonical scheme-level v2 postprocessing rules, independent of upload format."""
    top = document.get("postprocessing_rules")
    if isinstance(top, dict) and top.get("version") == 2:
        return copy.deepcopy(top)
    by_format = {
        item.get("source_format"): item
        for item in document.get("adapters", ())
        if isinstance(item, dict)
    }
    for fmt in _FORMAT_PRIORITY:
        item = by_format.get(fmt)
        if item is None:
            continue
        rules = (
            item.get("postprocessing_rules")
            if fmt == "LEROBOT_V3"
            else (item.get("configuration") or {}).get("postprocessing_rules")
        )
        if isinstance(rules, dict) and rules.get("version") == 2:
            return copy.deepcopy(rules)
    return None


def apply_scheme_postprocessing_rules(document: Document, adapter: Document) -> Document:
    """Ensure an adapter inherits scheme-level v2 postprocessing rules across all upload formats."""
    fmt = adapter.get("source_format")
    if fmt == "LEROBOT_V3":
        if adapter.get("postprocessing_rules") is None:
            unified = scheme_postprocessing_rules(document)
            if unified is not None:
                adapter["postprocessing_rules"] = unified
    elif fmt in {"MCAP", "CAPTURE_BUNDLE"}:
        cfg = adapter.get("configuration")
        if isinstance(cfg, dict) and cfg.get("postprocessing_rules") is None:
            unified = scheme_postprocessing_rules(document)
            if unified is not None and (
                cfg.get("semantic_output") is not None or not _v2_requires_semantic_output(unified)
            ):
                cfg["postprocessing_rules"] = unified
    return adapter


def adapter_for(document: Document, source_format: str) -> Document:
    adapter = next(
        (item for item in document["adapters"] if item["source_format"] == source_format), None
    )
    if adapter is None:
        reject("CAPTURE_FORMAT_UNSUPPORTED", "方案不支持当前输入格式", source_format=source_format)
    return copy.deepcopy(adapter)


def effective_adapter(document: Document, source_format: str, mapping: DeviceMapping) -> Document:
    adapter = apply_scheme_postprocessing_rules(document, adapter_for(document, source_format))
    sources_map = mapping.sources.get(source_format, {})
    if source_format == "LEROBOT_V3":
        allowed = set(document["output"]["features"])
        if set(sources_map) - allowed:
            reject("CAPTURE_MAPPING_INVALID", "设备映射只能修改方案已声明字段的来源")
        adapter["feature_sources"] = {
            **adapter.get("feature_sources", {}),
            **sources_map,
        }
        sources = [
            adapter["feature_sources"].get(name, name) for name in document["output"]["features"]
        ]
        if len(set(sources)) != len(sources):
            reject("CAPTURE_MAPPING_INVALID", "不同逻辑字段不能复用同一个输入字段")
    else:
        if document.get("input_mode") == "AUTO":
            mcap_sources = mapping.sources.get("MCAP", {})
            bundle_sources = mapping.sources.get("CAPTURE_BUNDLE", {})
            if any(k in bundle_sources and bundle_sources[k] != v for k, v in mcap_sources.items()):
                reject("CAPTURE_MAPPING_INVALID", "MCAP 与 MCAP＋MP4 共用同一组设备话题")
            sources_map = {**bundle_sources, **mcap_sources}
        cfg = adapter["configuration"]
        allowed = (
            {"state", "action"}
            | {c["camera_id"] for c in cfg["cameras"]}
            | set(cfg.get("numeric_sources", {}))
            | set(cfg.get("metadata_sources", {}))
        )
        if set(sources_map) - allowed:
            reject("CAPTURE_MAPPING_INVALID", "设备映射只能修改状态、动作或已声明相机的话题")
        for role in ("state", "action"):
            cfg[role + "_topic"] = sources_map.get(role, cfg.get(role + "_topic"))
        for camera in cfg["cameras"]:
            original = camera["topic"]
            camera["topic"] = sources_map.get(camera["camera_id"], original)
            if cfg.get("primary_camera") == original:
                cfg["primary_camera"] = camera["topic"]
        for name, signal in cfg.get("numeric_sources", {}).items():
            signal["topic"] = sources_map.get(name, signal["topic"])
        for key in list(cfg.get("metadata_sources", {})):
            cfg["metadata_sources"][key] = sources_map.get(key, cfg["metadata_sources"][key])
    return adapter


def compare_lerobot(output: OutputContract, adapter: Document, info: Document) -> Document:
    differences: list[Document] = []

    def compare(path: str, expected: Any, actual: Any) -> None:
        if expected != actual:
            differences.append({"path": path, "expected": expected, "actual": actual})

    compare("codebase_version", adapter["codebase_version"], info.get("codebase_version"))
    rules_doc = adapter.get("postprocessing_rules") or {}
    generate_action = (
        rules_doc.get("version") == 2
        and any(op.get("kind") == "generate_action" and op.get("enabled", True) for op in rules_doc.get("rules", ()))
    )
    state_source = adapter.get("feature_sources", {}).get("observation.state", "observation.state")
    has_state = info.get("features", {}).get(state_source) is not None
    presence, axis_reorders = {}, {}
    for name, feature in output.features.items():
        source = adapter.get("feature_sources", {}).get(name, name)
        observed = info.get("features", {}).get(source)
        if observed is None and name == "action" and generate_action and has_state:
            presence[name] = True
            continue
        presence[name] = observed is not None
        if observed is None:
            if feature.required:
                differences.append(
                    {
                        "path": f"features.{name}",
                        "expected": "required",
                        "actual": "not_collected",
                        "source": source,
                    }
                )
            continue
        expected = feature.model_dump(mode="json")
        order = source_axis_order(name, expected, observed)
        if order is not None:
            axis_reorders[name] = {
                "source": source,
                "source_names": observed["names"],
                "output_names": expected["names"],
                "indices": order,
            }
        for field in ("dtype", "shape", "names"):
            actual = (
                expected["names"] if field == "names" and order is not None else observed.get(field)
            )
            compare(f"features.{name}.{field}", expected[field], actual)
        # Legacy sources lack units. The published per-axis declaration is then
        # the explicit interpretation; any source unit declaration must agree.
        if "units" in observed:
            units = observed["units"]
            if order is not None and len(units) == len(order):
                units = [units[i] for i in order]
            compare(f"features.{name}.units", expected["units"], units)
        for field, value in feature.media.items():
            if field == "video.fps":
                continue  # A sample's media rate is not a capture requirement.
            compare(f"features.{name}.info.{field}", value, observed.get("info", {}).get(field))
    return {
        "differences": differences,
        "presence": presence,
        "axis_reorders": axis_reorders,
        "input_structure": structure_summary(info),
        "input_structure_sha256": digest(structure_summary(info)),
    }


def validate_document(document: Document) -> SchemeDraft:
    return SchemeDraft.model_validate({"expected_revision": 0, **document})


def output_hash(document: Document) -> str:
    return digest(document["output"])
