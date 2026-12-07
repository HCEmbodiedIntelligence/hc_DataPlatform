import hashlib
import json
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock
from zipfile import ZipFile

import pyarrow.parquet as pq

from hc_data_platform.data_formats.lerobot_layout import DATA_PATH
from hc_data_platform.episode_store.collection_delivery import CollectionDelivery
from hc_data_platform.episode_store.collection_delivery_models import (
    CollectionDeliveryPlan,
    CollectionEpisodeSelection,
    RequestCollectionDelivery,
)
from hc_data_platform.episode_store.collection_export import CollectionSource
from hc_data_platform.episode_store.delivery_models import PrepareEpisodePart
from hc_data_platform.episode_store.episode_bundle import freeze as freeze_part
from hc_data_platform.episode_store.export_formats import formats, from_archive, get_format
from hc_data_platform.episode_store.models import CommitReceipt, DataVersionRef
from hc_data_platform.episode_store.writer import write_episode
from hc_data_platform.lance_catalog.models import StepRecord
from tests.episode_store.test_collection_metadata import source_factory  # noqa: F401
from tests.episode_store.test_commit_services import scoped
from tests.episode_store.test_writer import build_rgbd_package


def export(root, packages):
    with scoped(packages[0].manifest.input):
        return get_format("lerobot").writer(
            root,
            [CollectionSource(p) for p in packages],
            storage=None,
            modalities="rgbd",
            checkpoint=lambda: None,
        )


def reader(root, source, manifest):
    data = DataVersionRef(
        identity=source.identity,
        data_version_id=source.data_version_id,
        version=1,
        content_hash=manifest.content_hash,
        schema_snapshot_id=source.schema_snapshot_id,
        package_prefix=source.package_prefix,
        frame_count=manifest.frame_count,
    )
    return SimpleNamespace(
        root=root,
        manifest=manifest,
        file=lambda name: nullcontext(root / name),
        document=lambda name: json.loads((root / name).read_bytes()),
        receipt=CommitReceipt(
            data=data, idempotency_key=source.idempotency_key, manifest_sha256=manifest.content_hash
        ),
    )


def test_single_and_mixed_archives_retain_exact_committed_media_and_depth(tmp_path, monkeypatch):
    root, source, manifest, assets = build_rgbd_package(tmp_path)
    rgbd = reader(root, source, manifest)
    data = rgbd.receipt.data
    rgb = "observation.images.head_rgb"
    identity = source.identity.model_copy(
        update={"episode_id": "color-only", "rollout_id": "color-only"}
    )
    color_input = source.model_copy(
        update={
            "identity": identity,
            "required_features": ("observation.state", "action", rgb),
            "required_depth_features": (),
        }
    )
    color_assets = replace(assets, identity=identity, videos={rgb: assets.videos[rgb]})
    rows = [
        StepRecord(
            rollout_id=identity.rollout_id,
            step_index=i,
            timestamp_ns=i * 33_333_333,
            modalities={
                "/observation/state": [float(i)],
                "action": [float(i)],
                rgb: {"frame_index": i},
            },
            valid={"/observation/state": True, "action": True, rgb: True},
        )
        for i in range(4)
    ]
    color_root = tmp_path / "color-source"
    with scoped(color_input):
        color_manifest = write_episode(
            color_root,
            color_input,
            rows,
            color_assets,
            fps=30,
            metadata={"task": "distinct task without depth"},
        )
    rgb_only = reader(color_root, color_input, color_manifest)
    for package in [rgb_only, rgbd]:
        target = tmp_path / package.receipt.data.identity.episode_id
        export(target, [package])
        for entry in package.manifest.files:
            assert (target / entry.path).read_bytes() == (package.root / entry.path).read_bytes()
    mixed = tmp_path / "mixed"
    export(mixed, [rgb_only, rgbd])
    roots = json.loads((mixed / "episodes.json").read_bytes())
    for parent, item in zip((rgb_only, rgbd), roots, strict=True):
        assert item["data"] == parent.receipt.data.model_dump(mode="json")
        delivery = mixed / item["root"]
        assert (delivery / DATA_PATH).read_bytes() == (parent.root / DATA_PATH).read_bytes()
        depth = json.loads((delivery / "hc/modalities.json").read_bytes())["depth"]
        assert bool(depth) == (parent is rgbd)
        for entry in parent.manifest.files:
            assert (delivery / entry.path).read_bytes() == (parent.root / entry.path).read_bytes()

    # Use the actual request freezer, persisted plan, collection builder and ZIP reader.
    packages = {p.receipt.data.data_version_id: p for p in (rgb_only, rgbd)}
    owner = Mock()
    owner.packages.files.open.side_effect = lambda _identity, version: packages[version]
    owner.collection = CollectionDelivery(owner)
    monkeypatch.setattr(
        "hc_data_platform.episode_store.collection_delivery.episode_records", lambda *a: {}
    )
    monkeypatch.setattr(
        "hc_data_platform.episode_store.camera_calibration.load_camera_calibration", lambda *a: None
    )
    with scoped(source):
        qc = freeze_part(
            owner,
            PrepareEpisodePart(
                data=data, mode="lerobot", export_filter={"stage": "qc_passed", "all_batches": True}
            ),
            auth=None,
        )
        assert qc.archive_format == "lerobot_collection_zip/2"
        assert set(qc.members[0].selected_depth_profiles) == {"observation.images.head_depth"}
        request = RequestCollectionDelivery(
            members=[{"data": p.receipt.data} for p in (rgb_only, rgbd)]
        )
        plan, _, _ = owner.collection.freeze(request, auth=None)
        restored = CollectionDeliveryPlan.model_validate_json(plan.model_dump_json())
        archive = tmp_path / "mixed.zip"
        checksum, size = owner.collection.build(restored, tmp_path, archive, {}, lambda: None)
    assert (
        size == archive.stat().st_size
        and checksum == hashlib.sha256(archive.read_bytes()).hexdigest()
    )
    with ZipFile(archive) as bundle:
        for item in json.loads(bundle.read("episodes.json")):
            parent = packages[item["data"]["data_version_id"]]
            for entry in parent.manifest.files:
                assert (
                    bundle.read(f"{item['root']}/{entry.path}")
                    == (parent.root / entry.path).read_bytes()
                )


def test_auto_and_historical_requests_and_homogeneous_frames(source_factory, tmp_path):  # noqa: F811
    first, second = source_factory(), source_factory()
    members = tuple(CollectionEpisodeSelection(data=p.receipt.data) for p in (first, second))
    assert RequestCollectionDelivery(members=members).adapter.archive == "lerobot_collection_zip/2"
    for mode in ("rgb", "rgbd"):
        assert (
            RequestCollectionDelivery(members=members, modalities=mode).adapter.archive
            == "lerobot_collection_zip/1"
        )
    assert from_archive("hc_lerobot_collection_zip/3").originals
    assert "hc_lerobot" not in {row["id"] for row in formats()}
    merged = tmp_path / "merged"
    manifest, _ = export(merged, [first, second])
    parents = {p.receipt.data.data_version_id: p for p in (first, second)}
    for member in manifest["members"]:
        parent = parents[member["data"]["data_version_id"]]
        old, new = (
            pq.read_table(parent.root / DATA_PATH),
            pq.read_table(merged / member["data_path"]),
        )
        assert old.column_names == new.column_names
        for name in set(old.column_names) - {"index", "episode_index", "task_index"}:
            assert old[name].equals(new[name]), name


def test_committed_export_strip_hc_columns_produces_clean_lerobot_v3_and_keeps_internal_intact(
    source_factory, tmp_path  # noqa: F811
):
    from hc_data_platform.episode_store.committed_lerobot_export import write_committed_collection

    first = source_factory()
    internal_cols = pq.read_table(first.root / DATA_PATH).column_names
    assert any(col.startswith("hc.") for col in internal_cols)

    clean_root = tmp_path / "clean_lerobot_v3"
    with scoped(first.manifest.input):
        manifest, _ = write_committed_collection(
            clean_root,
            [CollectionSource(first)],
            checkpoint=lambda: None,
            strip_hc_columns=True,
        )
    assert len(manifest["members"]) == 1
    info = json.loads((clean_root / "meta/info.json").read_bytes())
    assert info["total_episodes"] == 1
    assert not any(k.startswith("hc.") for k in info)
    assert not any(k.startswith("hc.") for k in info["features"])
    clean_cols = pq.read_table(clean_root / DATA_PATH).column_names
    assert not any(c.startswith("hc.") for c in clean_cols)
    assert {"observation.state", "timestamp", "frame_index", "episode_index", "index", "task_index"} <= set(clean_cols)
    # Internal committed package remains untouched with all hc.* columns intact.
    assert pq.read_table(first.root / DATA_PATH).column_names == internal_cols


def test_committed_export_removes_100_episode_ceiling(source_factory, tmp_path):  # noqa: F811
    from hc_data_platform.episode_store.committed_lerobot_export import write_committed_collection

    packages = [source_factory(capture=False) for _ in range(101)]
    merged = tmp_path / "merged_101"
    with scoped(packages[0].manifest.input):
        manifest, _ = write_committed_collection(
            merged,
            [CollectionSource(p) for p in packages],
            checkpoint=lambda: None,
            strip_hc_columns=True,
        )
    assert len(manifest["members"]) == 101
    info = json.loads((merged / "meta/info.json").read_bytes())
    assert info["total_episodes"] == 101
    assert info["total_frames"] == 303
