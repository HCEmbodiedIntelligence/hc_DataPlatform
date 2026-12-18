"""Apply capture-scheme postprocessing rules to LeRobot v3 episode rows."""

from __future__ import annotations

import math
from typing import Any

from hc_data_platform.continuous_recordings.mcap_contracts import (
    ActionPostprocessingRules,
    JointEditRules,
)


def _is_finite(value: Any) -> bool:
    return value is not None and isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _parse_rules(raw: Any):
    if not raw:
        return None
    if isinstance(raw, (ActionPostprocessingRules, JointEditRules)):
        return raw
    if isinstance(raw, dict):
        version = raw.get("version")
        if version == 2:
            return JointEditRules.model_validate(raw)
        if version == 1:
            return ActionPostprocessingRules.model_validate(raw)
    return None


def nonfinite_allowed_columns(rules_raw: Any, hand_columns: tuple[str, ...] = ()) -> set[str]:
    """Columns whose raw NaN/null values may be repaired by active postprocessing rules."""
    rules = _parse_rules(rules_raw)
    if rules is None:
        return set()
    if isinstance(rules, ActionPostprocessingRules):
        return {"action"} if (rules.missing_position_axes or rules.nan_position_axes) else set()
    active = rules.active
    if not active:
        return set()
    cols: set[str] = set()
    if {"action_from_state", "fill_position", "fill_initial_action", "fill_action_from_next_frame", "generate_action"} & active.keys():
        cols.add("action")
    if "zero_joints" in active:
        cols.update({"observation.state", "action"})
    if "interpolate_short_gaps" in active:
        cols.update({"observation.state", "action"})
    if "forward_fill_hands" in active:
        cols.update(hand_columns)
    return cols


def has_generate_action(rules_raw: Any) -> bool:
    rules = _parse_rules(rules_raw)
    return isinstance(rules, JointEditRules) and "generate_action" in rules.active


def _copy_state_vector(state_vec: list[Any], state_index: dict[str, int], action_names: tuple[str, ...]) -> list[float]:
    return [float(state_vec[state_index[name]]) if name in state_index and _is_finite(state_vec[state_index[name]]) else math.nan for name in action_names]


def apply_lerobot_postprocessing(
    rows: list[dict[str, Any]],
    *,
    state_names: tuple[str, ...],
    action_names: tuple[str, ...],
    rules: Any,
    hand_columns: tuple[str, ...] = (),
) -> None:
    """Mutate frame rows in-place according to the active postprocessing rules."""
    parsed = _parse_rules(rules)
    if parsed is None or not rows:
        return
    state_idx = {name: i for i, name in enumerate(state_names)}
    action_idx = {name: i for i, name in enumerate(action_names)}

    if isinstance(parsed, ActionPostprocessingRules):
        nan_axes = set(parsed.missing_position_axes) | set(parsed.nan_position_axes)
        for row in rows:
            act = row.get("action")
            st = row.get("observation.state")
            if not isinstance(act, list) or not isinstance(st, list):
                continue
            updated = list(act)
            for axis in nan_axes:
                ai = action_idx.get(axis)
                si = state_idx.get(axis)
                if ai is not None and si is not None and not _is_finite(updated[ai]) and _is_finite(st[si]):
                    updated[ai] = float(st[si])
            row["action"] = updated
        return

    active = parsed.active
    if not active:
        return

    # Ensure mutable lists
    for row in rows:
        if isinstance(row.get("observation.state"), (list, tuple)):
            row["observation.state"] = list(row["observation.state"])
        if isinstance(row.get("action"), (list, tuple)):
            row["action"] = list(row["action"])

    if "generate_action" in active:
        for row in rows:
            act = row.get("action")
            st = row.get("observation.state")
            if (act is None or not isinstance(act, list) or len(act) != len(action_names)) and isinstance(st, list):
                row["action"] = _copy_state_vector(st, state_idx, action_names)

    if "fill_position" in active:
        fill = active["fill_position"]
        fill_axes = set(action_names) if fill.missing_position_axes is None else (set(fill.missing_position_axes) | set(fill.nan_position_axes))
        for row in rows:
            act = row.get("action")
            st = row.get("observation.state")
            if not isinstance(act, list) or not isinstance(st, list):
                continue
            for axis in fill_axes:
                ai = action_idx.get(axis)
                si = state_idx.get(axis)
                if ai is not None and si is not None and not _is_finite(act[ai]) and _is_finite(st[si]):
                    act[ai] = float(st[si])

    if "fill_initial_action" in active:
        for row in rows:
            act = row.get("action")
            if isinstance(act, list) and len(act) == len(action_names) and all(_is_finite(v) for v in act):
                break
            st = row.get("observation.state")
            if isinstance(st, list):
                row["action"] = _copy_state_vector(st, state_idx, action_names)

    if "fill_action_from_next_frame" in active:
        valid_indices = [
            i for i, r in enumerate(rows)
            if isinstance(r.get("action"), list) and len(r["action"]) == len(action_names) and all(_is_finite(v) for v in r["action"])
        ]
        first_valid = valid_indices[0] if valid_indices else len(rows)
        last_valid = valid_indices[-1] if valid_indices else -1
        for i, row in enumerate(rows):
            if first_valid < i < last_valid:
                continue
            act = row.get("action")
            if isinstance(act, list) and len(act) == len(action_names) and all(_is_finite(v) for v in act):
                continue
            ref_idx = min(i + 1, len(rows) - 1) if i >= last_valid else min(i + 1, len(rows) - 1)
            ref_state = rows[ref_idx].get("observation.state")
            if isinstance(ref_state, list):
                row["action"] = _copy_state_vector(ref_state, state_idx, action_names)

    if "action_from_state" in active:
        copy_axes = active["action_from_state"].axes
        for row in rows:
            act = row.get("action")
            st = row.get("observation.state")
            if not isinstance(act, list) or not isinstance(st, list):
                continue
            for axis in copy_axes:
                ai = action_idx.get(axis)
                si = state_idx.get(axis)
                if ai is not None and si is not None:
                    act[ai] = float(st[si]) if _is_finite(st[si]) else st[si]

    if "zero_joints" in active:
        zero_axes = set(active["zero_joints"].axes)
        for row in rows:
            for col, idx_map in (("observation.state", state_idx), ("action", action_idx)):
                vec = row.get(col)
                if not isinstance(vec, list):
                    continue
                for axis in zero_axes:
                    if axis in idx_map:
                        vec[idx_map[axis]] = 0.0

    if "interpolate_short_gaps" in active:
        for col, names in (("observation.state", state_names), ("action", action_names)):
            for ai, _ in enumerate(names):
                last_good: int | None = None
                for i, row in enumerate(rows):
                    vec = row.get(col)
                    if not isinstance(vec, list) or ai >= len(vec) or not _is_finite(vec[ai]):
                        continue
                    if last_good is not None and 1 <= i - last_good - 1 <= 2:
                        left_val = float(rows[last_good][col][ai])
                        right_val = float(vec[ai])
                        span = i - last_good
                        for k in range(last_good + 1, i):
                            if isinstance(rows[k].get(col), list) and ai < len(rows[k][col]):
                                w = (k - last_good) / span
                                rows[k][col][ai] = (1.0 - w) * left_val + w * right_val
                    last_good = i

    if "forward_fill_hands" in active and hand_columns:
        last_hand: dict[str, Any] = {}
        for row in rows:
            for col in hand_columns:
                if col not in row:
                    continue
                val = row[col]
                if isinstance(val, (list, tuple)):
                    ok = len(val) > 0 and all(_is_finite(x) for x in val)
                else:
                    ok = _is_finite(val)
                if ok:
                    last_hand[col] = list(val) if isinstance(val, (list, tuple)) else val
                elif col in last_hand:
                    row[col] = list(last_hand[col]) if isinstance(last_hand[col], list) else last_hand[col]
