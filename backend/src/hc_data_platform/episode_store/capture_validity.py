"""Per-axis validity remains distinct from numerical zero throughout publication."""

from collections.abc import Iterable, Iterator
from typing import Any

from hc_data_platform.data_formats.feature_names import feature_names
from hc_data_platform.data_formats.catalog_models import StepRecord


def feature_mask(
    name: str, contract: dict[str, Any], values: dict[str, Any], *, default: bool = True
) -> tuple[bool, ...]:
    declaration = contract["features"][name]
    width = 1 if declaration["role"] in {"rgb", "depth"} else declaration["shape"][0]
    mask = (default,) * width
    value = values.get(name)
    explicit_mask = isinstance(value, dict) and value.get("validity") is not None
    if explicit_mask:
        mask = tuple(value["validity"])
    explicit = declaration.get("validity_feature")
    for key, feature in contract["features"].items():
        if feature["role"] != "validity":
            continue
        names = feature.get("names")
        grouped = isinstance(names, list) and name in names
        if key != explicit and not grouped:
            continue
        explicit_mask = True
        raw = values.get(key)
        if isinstance(raw, dict):
            raw = raw.get("values", raw.get("positions"))
        raw = list(raw) if isinstance(raw, (list, tuple)) else [raw]
        if grouped:
            if len(raw) != len(names):
                raise ValueError(f"CAPTURE_VALIDITY_INVALID: {key}")
            raw = [raw[names.index(name)]]
        if len(raw) not in {1, width} or any(v not in (0, 1, False, True) for v in raw):
            raise ValueError(f"CAPTURE_VALIDITY_INVALID: {name}")
        if len(raw) == 1:
            raw *= width
        if len(mask) != width or any(type(v) is not bool for v in mask):
            raise ValueError(f"CAPTURE_VALIDITY_INVALID: {name}")
        mask = tuple(a and bool(b) for a, b in zip(mask, raw, strict=True))
    # A matched message can contain null axes (e.g. a stale MCAP hand command).
    # Only infer presence when the source did not supply its own validity evidence.
    if not explicit_mask and declaration["role"] in {"numeric", "state", "action", "timestamp"}:
        raw = value.get("values", value.get("positions", value)) if isinstance(value, dict) else value
        axes = raw if isinstance(raw, (list, tuple)) else (raw,)
        if len(axes) == width:
            mask = tuple(default and axis is not None for axis in axes)
    if len(mask) != width or any(type(v) is not bool for v in mask):
        raise ValueError(f"CAPTURE_VALIDITY_INVALID: {name}")
    return mask


def axis_masks(
    step: StepRecord, contract: dict[str, Any], mapping: dict[str, str]
) -> dict[str, tuple[bool, ...]]:
    inverse = {target: name for name, target in mapping.items()}
    result: dict[str, tuple[bool, ...]] = {}
    values = {target: step.modalities[logical] for logical, target in mapping.items()}
    for target in contract.get("features", {}):
        name = inverse.get(target)
        if name is None:
            continue
        result[name] = feature_mask(target, contract, values, default=step.valid.get(name, False))
    return result


def apply_validity(steps: Iterable[StepRecord], metadata: dict[str, Any]) -> Iterator[StepRecord]:
    contract = (metadata.get("capture") or {}).get("output", {})
    if not contract:
        yield from steps
        return
    provenance = metadata.get("source", {}).get("mcap", {})
    if provenance.get("training_joint_values") == "recorded_positions_by_name/v1":
        # Extra measured JointState arrays can have individually missing axes. Their
        # masks belong to the physical input and never invalidate a training frame.
        auxiliary = {
            name: {**feature, "role": "numeric", "required": False}
            for name, feature in provenance["output_features"].items()
            if name.startswith("recorded.")
        }
        contract = {**contract, "features": {**auxiliary, **contract["features"]}}
    for step in steps:
        masks = axis_masks(step, contract, feature_names(sorted(step.modalities)))
        valid = {**step.valid, **{name: all(mask) for name, mask in masks.items()}}
        # Optional unavailable axes do not invalidate unrelated required signals.
        required = {k for k, v in contract["features"].items() if v["required"]}
        mapping = feature_names(sorted(step.modalities))
        def required_validity(name, target):
            declaration = contract["features"][target]
            axes = declaration.get("required_axes")
            if axes is None:
                return valid.get(name, False)
            return all(mask for axis, mask in zip(declaration["names"], masks[name], strict=True) if axis in axes)

        required_valid = all(required_validity(name, target) for name, target in mapping.items() if target in required)
        yield step.model_copy(
            update={
                "axis_validity": masks,
                "valid": valid,
                "sample_valid": step.sample_valid and required_valid,
            }
        )
