"""Verified, recoverable recording caches; source and Episode bytes are retained."""

import json
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from hc_data_platform.data_formats.feature_names import feature_names
from hc_data_platform.data_formats.lerobot_layout import VIDEO_PATH
from hc_data_platform.episode_store.errors import PackageConflict
from hc_data_platform.episode_store.models import DataVersionRef
from hc_data_platform.episode_store.native_reference import ready as reference_ready
from hc_data_platform.object_storage.immutable import verify_object
from hc_data_platform.object_storage.providers import _not_found
from hc_data_platform.storage.local_cache import local_cache_for

from .asset_models import RecordingAsset, RecordingUpload
from .derived_cache import DerivedCache, evictable
from .previews import read_preview


def _is_missing_episode_manifest(exc: Exception) -> bool:
    if isinstance(exc, (KeyError, FileNotFoundError)):
        return True
    if isinstance(exc, PackageConflict) and "manifest missing" in str(exc):
        return True
    if _not_found(exc):
        return True
    return getattr(exc, "code", None) in {"404", "NoSuchKey", "NotFound"}


def retirement_plan(
    connections, storage, packages, scope, recording_id, *, verify_rebuild: bool = False
):
    from hc_data_platform.core.context import current_request_context

    context = current_request_context()
    if tuple(scope) != (context.organization_id, context.project_id, context.region_code):
        raise PermissionError("cache retirement requires the exact request scope")
    with connections() as db:
        row = db.execute(
            """SELECT m.processing_id,m.source_document,r.recording_upload_id
            FROM ingest.mcap_processing_files m JOIN ingest.continuous_recordings r
            USING(organization_id,project_id,region_code,recording_id)
            WHERE m.organization_id=%s AND m.project_id=%s AND m.region_code=%s
            AND m.recording_id=%s AND m.status='READY' AND r.status='SLICED'
            AND r.current_revision=r.finalized_revision""",
            (*scope, recording_id),
        ).fetchone()
        if row is None:
            return []
        ident, original, upload_id = row
        episodes = db.execute(
            """SELECT status,data_ref FROM ingest.recording_episode_processing
            WHERE organization_id=%s AND project_id=%s AND region_code=%s AND recording_id=%s""",
            (*scope, recording_id),
        ).fetchall()
        if not episodes or any(status != "READY" or not data for status, data in episodes):
            return []
        active_packages = []
        for _, value in episodes:
            data = DataVersionRef.model_validate(value)
            try:
                package = packages.files.open(data.identity, data.data_version_id)
            except Exception as exc:
                if not _is_missing_episode_manifest(exc):
                    raise
                retired = db.execute(
                    """SELECT 1 FROM episode_store.qc_retired_versions
                    WHERE organization_id=%s AND project_id=%s AND region_code=%s
                      AND data_version_id=%s""",
                    (*scope, data.data_version_id),
                ).fetchone()
                if retired is not None:
                    continue
                raise
            if not reference_ready(package, storage):
                raise ValueError("Episode Raw references require exact reconstruction verification")
            entries = getattr(package, "entries", None)
            if entries:
                for entry in entries.values():
                    ep_head = storage.head(f"{data.package_prefix}/{entry.path}")
                    if ep_head is None or ep_head.size != entry.size:
                        raise ValueError("Episode committed file missing or size mismatch")
            active_packages.append(package)
        upload_row = db.execute(
            """SELECT upload_document FROM ingest.recording_uploads
            WHERE organization_id=%s AND project_id=%s AND region_code=%s AND upload_id=%s""",
            (*scope, upload_id),
        ).fetchone()
        assets = [
            RecordingAsset.model_validate(r[0])
            for r in db.execute(
                """SELECT asset_document
            FROM ingest.recording_upload_assets WHERE organization_id=%s AND project_id=%s
            AND region_code=%s AND upload_id=%s AND status='COMMITTED' """,
                (*scope, upload_id),
            ).fetchall()
        ]
    upload = RecordingUpload.model_validate(upload_row[0])
    prefix = "/".join(("derived-mcap", *scope, ident)) + "/"
    candidates = [
        a
        for a in assets
        if a.object_key.startswith(prefix)
        and evictable(a.manifest.path)
        and storage.head(a.object_key) is not None
    ]
    cameras = {camera.camera_id: camera for camera in upload.command.recording_config.cameras}
    by_path = {item.manifest.path: item for item in assets}
    from .previews import is_depth

    has_local_cache = local_cache_for(storage) is not None
    mapping = feature_names([cam.modality_key for cam in upload.command.recording_config.cameras])
    whole_episode_pkg = (
        active_packages[0] if len(episodes) == 1 and len(active_packages) == 1 else None
    )

    safe = []
    for asset in candidates:
        if asset.manifest.role == "RAW_VIDEO":
            camera = cameras.get(asset.manifest.camera_id)
            if camera is None:
                continue
            preview = read_preview(storage, upload, asset, assets)
            if preview is None and is_depth(camera):
                preview = read_preview(storage, upload, asset, assets, selected=False)
            if preview is None:
                if is_depth(camera):
                    stem = PurePosixPath(asset.manifest.path).stem.removesuffix("_depth")
                    profile_asset = by_path.get(f"hc/depth/{stem}/profile.json")
                    masks_asset = by_path.get(f"hc/depth/{stem}/validity/flags.parquet")
                    if (
                        profile_asset is None
                        or masks_asset is None
                        or storage.head(profile_asset.object_key) is None
                        or storage.head(masks_asset.object_key) is None
                    ):
                        continue
                elif not has_local_cache:
                    # Pure OSS without a local cache cannot transparently rehydrate an evicted RGB
                    # video; allow retirement only when one Episode holds the whole-recording file.
                    feature = mapping.get(camera.modality_key)
                    if whole_episode_pkg is None or not feature:
                        continue
                    rel_video = VIDEO_PATH.format(video_key=feature, chunk_index=0, file_index=0)
                    video_key = f"{whole_episode_pkg.receipt.data.package_prefix}/{rel_video}"
                    info = whole_episode_pkg.document("meta/info.json")
                    if (
                        info.get("hc.media_frame_count") != info.get("total_frames")
                        or storage.head(video_key) is None
                    ):
                        continue
        safe.append(asset)
    candidates = safe
    if not candidates:
        return []
    orig_key = original.get("object_key") if isinstance(original, dict) else None
    orig_size = original.get("size") if isinstance(original, dict) else None
    if not orig_key or orig_size is None:
        raise ValueError("original raw source unavailable or size mismatch")
    orig_head = storage.head(orig_key)
    if orig_head is None or orig_head.size != orig_size:
        raise ValueError("original raw source unavailable or size mismatch")
    if verify_rebuild:
        if original.get("sha256"):
            verify_object(storage, orig_key, orig_size, original["sha256"])
        with TemporaryDirectory(prefix="retention-rebuild-") as temporary:
            recovery = DerivedCache(storage, connections, scope, Path(temporary))
            for asset in candidates:
                recovered = recovery.recover(
                    asset.object_key,
                    asset.manifest.path,
                    asset.manifest.size,
                    asset.manifest.sha256,
                    force=True,
                )
                if recovered is None:
                    raise ValueError("cache candidate is not reconstructible")
    return [
        {
            "key": a.object_key,
            "size": a.manifest.size,
            "sha256": a.manifest.sha256,
            "recording_id": recording_id,
            "processing_id": ident,
            # PG ingest.recording_cache_retirements enforces receipt->>'rebuild_verified' = 'true'.
            "rebuild_verified": True,
            "verification_mode": "full_rebuild" if verify_rebuild else "metadata_verified",
            "raw_source": original,
            "data_versions": [value["data_version_id"] for _, value in episodes],
        }
        for a in candidates
    ]


def retire_recording(
    connections,
    storage,
    packages,
    scope,
    recording_id,
    *,
    authorize,
    on_deleted=lambda item: None,
    verify_rebuild: bool = False,
):
    """Revalidate dependencies and safety metadata before eviction."""
    scope = tuple(scope)
    with connections() as lock:
        token = ":".join(("recording-cache-retention", *scope, recording_id))
        lock.execute("SELECT pg_advisory_lock(hashtextextended(%s,0))", (token,))
        try:
            if authorize(scope, recording_id) is None:
                return []
            plan = (
                retirement_plan(
                    connections,
                    storage,
                    packages,
                    scope,
                    recording_id,
                    verify_rebuild=True,
                )
                if verify_rebuild
                else retirement_plan(connections, storage, packages, scope, recording_id)
            )
            deleted = []
            for item in plan:
                # Do not accept a stale external plan or broaden deletion to a prefix.
                if verify_rebuild:
                    verify_object(storage, item["key"], item["size"], item["sha256"])
                else:
                    head = storage.head(item["key"])
                    if head is None or head.size != item["size"]:
                        raise ValueError("cache asset missing or size mismatch before retirement")
                lifecycle = authorize(scope, recording_id)
                if lifecycle is None:
                    break
                item = {**item, "lifecycle": lifecycle}
                receipt = {
                    **item,
                    "policy": "verified-rebuildable-cache/1",
                    "verified_at": datetime.now(timezone.utc).isoformat(),
                }
                with connections() as db:
                    updated = db.execute(
                        """INSERT INTO ingest.recording_cache_retirements
                        (receipt,organization_id,project_id,region_code,object_key)
                        SELECT %s::jsonb,organization_id,project_id,region_code,object_key
                        FROM ingest.recording_upload_assets
                        WHERE organization_id=%s AND project_id=%s AND region_code=%s
                        AND object_key=%s AND expected_size=%s AND expected_sha256=%s
                        AND status='COMMITTED' AND multipart_upload_id='platform-derived'
                        ON CONFLICT (organization_id,project_id,region_code,object_key)
                        DO UPDATE SET receipt=EXCLUDED.receipt, retired_at=now()
                        RETURNING object_key""",
                        (json.dumps(receipt), *scope, item["key"], item["size"], item["sha256"]),
                    ).fetchone()
                    if updated is None:
                        raise ValueError("cache asset changed during verified retirement")
                    db.commit()
                storage.delete_object(item["key"])
                if storage.head(item["key"]) is not None:
                    raise RuntimeError("verified cache deletion was not completed")
                deleted.append(item)
                on_deleted(item)
            return deleted
        finally:
            lock.execute("SELECT pg_advisory_unlock(hashtextextended(%s,0))", (token,))
