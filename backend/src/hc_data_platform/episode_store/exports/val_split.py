"""Deterministic Episode-level stratified train/val split grouped by SKU."""

from __future__ import annotations

import hashlib
import math
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class SplitMemberSpec:
    index: int
    data_version_id: str
    episode_id: str
    sku: str


@dataclass(frozen=True, slots=True)
class SplitAssignment:
    train_indices: tuple[int, ...]
    val_indices: tuple[int, ...]
    ordered_indices: tuple[int, ...]
    splits: dict[str, str]
    per_sku: tuple[dict[str, Any], ...]
    episode_splits: dict[str, str]


def _order_key(seed: str, sku: str, episode_id: str, data_version_id: str) -> str:
    payload = f"{seed}\x1f{sku}\x1f{episode_id}\x1f{data_version_id}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def assign_stratified_val_split(
    members: Sequence[SplitMemberSpec],
    *,
    val_split_ratio: float | None,
    seed: str = "hc-sku-episode-split/v1",
) -> SplitAssignment:
    """Assign episodes deterministically to train/val preserving SKU ratios.

    Guarantees:
    - Strictly Episode-level (never splits frames inside an Episode).
    - Deterministic across reruns for the same episode/SKU identities.
    - Every SKU group with >= 2 episodes retains at least 1 episode in train.
    """
    n_total = len(members)
    if n_total == 0:
        return SplitAssignment((), (), (), {"train": "0:0"}, (), {})

    ratio = 0.0 if val_split_ratio is None else float(val_split_ratio)
    if ratio <= 0.0 or n_total < 2:
        groups: dict[str, int] = defaultdict(int)
        ep_splits: dict[str, str] = {}
        for m in members:
            sku = (m.sku or "default").strip() or "default"
            groups[sku] += 1
            ep_splits[m.data_version_id] = "train"
        per_sku = tuple(
            {"sku": sku, "total": cnt, "train": cnt, "val": 0}
            for sku, cnt in sorted(groups.items())
        )
        all_idx = tuple(m.index for m in members)
        return SplitAssignment(
            train_indices=all_idx,
            val_indices=(),
            ordered_indices=all_idx,
            splits={"train": f"0:{n_total}"},
            per_sku=per_sku,
            episode_splits=ep_splits,
        )

    target_val = max(1, min(n_total - 1, round(n_total * ratio)))

    grouped: dict[str, list[SplitMemberSpec]] = defaultdict(list)
    for m in members:
        sku = (m.sku or "default").strip() or "default"
        grouped[sku].append(m)

    ordered_groups: dict[str, list[SplitMemberSpec]] = {
        sku: sorted(
            items,
            key=lambda m: _order_key(seed, sku, m.episode_id, m.data_version_id),
        )
        for sku, items in sorted(grouped.items())
    }

    # Largest-remainder allocation capped at len(items) - 1 so multi-episode SKUs stay in train.
    val_quota: dict[str, int] = {}
    remainders: list[tuple[float, str]] = []
    allocated = 0
    for sku, items in ordered_groups.items():
        if len(items) < 2:
            val_quota[sku] = 0
            continue
        exact = len(items) * ratio
        base = min(len(items) - 1, math.floor(exact))
        val_quota[sku] = base
        allocated += base
        remainders.append((exact - base, sku))

    # Top up remaining slots from multi-episode SKUs with largest remainder first.
    remainders.sort(key=lambda pair: (-pair[0], pair[1]))
    while allocated < target_val:
        progressed = False
        for _, sku in remainders:
            if allocated >= target_val:
                break
            cap = len(ordered_groups[sku]) - 1
            if val_quota[sku] < cap:
                val_quota[sku] += 1
                allocated += 1
                progressed = True
        if not progressed:
            break

    # If all SKUs are singletons (so multi-episode cap left target_val unmet), pick deterministically.
    if allocated < target_val:
        singletons = [
            (sku, items[0])
            for sku, items in ordered_groups.items()
            if len(items) == 1 and val_quota[sku] == 0
        ]
        singletons.sort(
            key=lambda pair: _order_key(
                seed, pair[0], pair[1].episode_id, pair[1].data_version_id
            )
        )
        for sku, _ in singletons:
            if allocated >= target_val or allocated >= n_total - 1:
                break
            val_quota[sku] = 1
            allocated += 1

    train_idx: list[int] = []
    val_idx: list[int] = []
    ep_splits: dict[str, str] = {}
    per_sku: list[dict[str, Any]] = []
    for sku, items in ordered_groups.items():
        v_count = val_quota[sku]
        v_items = items[:v_count]
        t_items = items[v_count:]
        for item in t_items:
            train_idx.append(item.index)
            ep_splits[item.data_version_id] = "train"
        for item in v_items:
            val_idx.append(item.index)
            ep_splits[item.data_version_id] = "val"
        per_sku.append(
            {
                "sku": sku,
                "total": len(items),
                "train": len(t_items),
                "val": len(v_items),
            }
        )

    # Preserve original relative order within each split for readability.
    train_idx.sort()
    val_idx.sort()
    n_train = len(train_idx)
    splits: dict[str, str] = {"train": f"0:{n_train}"}
    if val_idx:
        splits["val"] = f"{n_train}:{n_train + len(val_idx)}"

    return SplitAssignment(
        train_indices=tuple(train_idx),
        val_indices=tuple(val_idx),
        ordered_indices=tuple(train_idx + val_idx),
        splits=splits,
        per_sku=tuple(per_sku),
        episode_splits=ep_splits,
    )
